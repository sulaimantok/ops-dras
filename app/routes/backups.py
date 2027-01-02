from datetime import datetime, timezone
import time

from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy import and_, case, func, or_, select

from app import db
from app.db.schema import tasks as tasks_table
from app.formatting import format_duration
from app.security.auth import get_current_user, login_required, roles_required
from app.services.backup_deletion import (
    clear_pending_manual_delete,
    delete_backup as manual_delete_backup,
)
from app.services.openstack import OpenStackClient, OpenStackError, parse_size_gib

bp = Blueprint("backups", __name__)

VALID_TABS = {"overview", "attention", "in_progress", "finished"}

_BACKUP_STEPS = (
    ("queued", "Queued"),
    ("creating_backup", "Creating backup"),
    ("waiting_backup", "Waiting for backup"),
    ("succeeded", "Done"),
)
_RESTORE_SAME_CLUSTER_STEPS = (
    ("queued", "Queued"),
    ("restoring", "Triggering restore"),
    ("waiting_restore", "Waiting for restore"),
    ("succeeded", "Done"),
)
_RESTORE_CROSS_CLUSTER_STEPS = (
    ("queued", "Queued"),
    ("exporting", "Export record"),
    ("importing", "Import record"),
    ("restoring", "Triggering restore"),
    ("waiting_restore", "Waiting for restore"),
    ("succeeded", "Done"),
)
_PROGRESS_STAGE_LABELS = {
    "queued": "Queued",
    "running": "Starting",
    "creating_backup": "Creating backup",
    "waiting_backup": "Waiting for backup",
    "exporting": "Exporting",
    "importing": "Importing",
    "restoring": "Restoring",
    "waiting_restore": "Restoring",
}


def _restore_return_params(backup_id=None):
    params = {"tab": "restore"}
    if "recovery_q" in request.form:
        recovery_q = (request.form.get("recovery_q") or "").strip()
        if recovery_q:
            params["recovery_q"] = recovery_q
    elif backup_id:
        params["recovery_q"] = backup_id
    recovery_cluster_id = request.form.get("recovery_cluster_id", type=int)
    if recovery_cluster_id:
        params["recovery_cluster_id"] = recovery_cluster_id
    recovery_page = request.form.get("recovery_page", type=int)
    if recovery_page and recovery_page > 1:
        params["recovery_page"] = recovery_page
    month = (request.form.get("month") or "").strip()
    if month:
        params["month"] = month
    day = (request.form.get("day") or "").strip()
    if day:
        params["day"] = day
    return params


def _restore_reject_redirect(task_id=None, backup_id=None):
    params = _restore_return_params(backup_id=backup_id)
    if task_id is not None:
        params["select"] = task_id
    return redirect(url_for("protection.index", **params))


def _safe_tasks_tab(raw):
    tab = (raw or "").strip().lower()
    return tab if tab in VALID_TABS else None


def _build_steps(task):
    if task["task_type"] == "backup":
        spec = _BACKUP_STEPS
    elif task.get("source_cluster_id") is not None and task.get("source_cluster_id") == task.get("dest_cluster_id"):
        spec = _RESTORE_SAME_CLUSTER_STEPS
    else:
        spec = _RESTORE_CROSS_CLUSTER_STEPS

    keys = [k for k, _ in spec]
    status = task.get("status")
    stage = task.get("stage") or status

    if status == "succeeded":
        active_idx = len(keys) - 1
    elif status == "queued" and task.get("restore_requested_at") is not None and "waiting_restore" in keys:
        active_idx = keys.index("waiting_restore")
    elif status == "running" and stage == "running":
        active_idx = 1 if len(keys) > 1 else 0
    elif stage in keys:
        active_idx = keys.index(stage)
    else:
        active_idx = 0

    steps = []
    for idx, (key, label) in enumerate(spec):
        if idx < active_idx:
            state = "done"
        elif idx == active_idx:
            state = "current"
        else:
            state = "pending"
        steps.append({"key": key, "label": label, "state": state})
    return steps


def _enrich_task_view(task):
    enriched = dict(task)
    is_unverified = task["status"] == "failed" and task.get("stage") == "unverified"
    dest_name = (task.get("dest_volume_name") or "").strip()
    dest_id = (task.get("dest_volume_id") or "").strip()
    idem = (task.get("idempotency_key") or "").strip()
    # Overwrite tasks persist dest_volume_name on create (falling back to ID if unnamed).
    # Legacy rows without it count as overwrites only when an intact non-:new key remains.
    is_overwrite = (
        task["task_type"] == "restore"
        and (bool(dest_name) or (bool(dest_id) and bool(idem) and not idem.endswith(":new")))
    )
    enriched["is_unverified"] = is_unverified
    enriched["needs_restore_confirmation"] = task["task_type"] == "restore" and is_unverified and bool(idem)
    enriched["dest_volume_label"] = dest_name or dest_id or None
    enriched["is_overwrite"] = is_overwrite
    enriched["progress_label"] = _PROGRESS_STAGE_LABELS.get(task.get("stage") or task["status"], task["status"].title())
    enriched["show_steps"] = (
        task["status"] == "running"
        or (task["status"] == "queued" and task.get("restore_requested_at") is not None)
    )
    enriched["steps"] = _build_steps(task) if enriched["show_steps"] else []
    enriched["took"] = format_duration(task.get("started_at") or task.get("created_at"), task.get("finished_at"))
    enriched["superseded_failed"] = bool(task.get("superseded_failed"))
    return enriched


def _build_tasks_context():
    raw_tab = request.args.get("tab", "").strip().lower()
    status = request.args.get("status", "").strip().lower()
    task_type = request.args.get("type", "").strip().lower()
    if task_type not in {"backup", "restore"}:
        task_type = ""
    result = request.args.get("result", "").strip().lower()
    if result not in {"succeeded", "cancelled", "failed"}:
        result = ""
    search = request.args.get("q", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    selected_task_id = request.args.get("task", type=int)

    only_unverified = False
    progress_status = ""
    if raw_tab in VALID_TABS:
        active_tab = raw_tab
        if status == "unverified":
            only_unverified = True
        elif status in {"queued", "running"}:
            progress_status = status
    elif status in {"queued", "running"}:
        active_tab = "in_progress"
        progress_status = status
    elif status in {"failed", "unverified"}:
        active_tab = "attention"
        only_unverified = status == "unverified"
    elif status in {"succeeded", "cancelled"}:
        active_tab = "finished"
        result = status
    elif search or task_type or result:
        active_tab = "finished"
    else:
        active_tab = "overview"

    counts = db.task_tab_counts()
    g.attention_count = int(counts.get("attention", 0))
    per_page = 20

    attention_tasks = []
    attention_total = counts["attention"]
    attention_pages = 1
    progress_tasks = []
    progress_total = counts["in_progress"]
    progress_pages = 1
    finished_tasks = []
    finished_total = counts["finished"]
    finished_pages = 1
    missing_selected_task_id = None

    def _locate_task_page(bucket, target_id, task_type_filter=None, search_filter=None,
                          status_filter=None, only_unverified_flag=False):
        if target_id is None:
            return None
        target = db.get_task(target_id)
        if not target:
            return None
        if task_type_filter and target.get("task_type") != task_type_filter:
            return None

        if bucket == "attention":
            if target.get("status") != "failed":
                return None
            if only_unverified_flag and target.get("stage") != "unverified":
                return None
            target_prio = 0 if target.get("stage") == "unverified" else 1
            prio_expr = case((tasks_table.c.stage == "unverified", 0), else_=1)

            def _apply_filters(q):
                return db._apply_attention_filters(
                    q,
                    task_type=task_type_filter,
                    search=search_filter,
                    only_unverified=only_unverified_flag,
                )
        else:
            if target.get("status") not in ("queued", "running"):
                return None
            if status_filter in ("queued", "running") and target.get("status") != status_filter:
                return None
            target_prio = 0 if target.get("status") == "running" else 1
            prio_expr = case((tasks_table.c.status == "running", 0), else_=1)

            def _apply_filters(q):
                return db._apply_progress_filters(
                    q,
                    status=status_filter,
                    task_type=task_type_filter,
                    search=search_filter,
                )

        before_cond = or_(
            prio_expr < target_prio,
            and_(prio_expr == target_prio, tasks_table.c.id > target_id),
        )
        with db.db_cursor() as conn:
            in_bucket = conn.execute(
                _apply_filters(select(tasks_table.c.id).select_from(tasks_table)).where(tasks_table.c.id == target_id)
            ).first()
            if not in_bucket:
                return None
            rank = conn.execute(
                _apply_filters(select(func.count()).select_from(tasks_table)).where(before_cond)
            ).scalar_one()
        return (int(rank) // per_page) + 1

    if active_tab == "overview":
        attention_tasks = [_enrich_task_view(t) for t in db.list_attention_tasks(limit=5)]
        progress_tasks = [_enrich_task_view(t) for t in db.list_in_progress_tasks(limit=5)]
        finished_total = db.count_finished_tasks(
            task_type=task_type or None,
            result=result or None,
            search=search or None,
        )
        finished_tasks = [
            _enrich_task_view(t)
            for t in db.list_finished_tasks(
                limit=10,
                task_type=task_type or None,
                result=result or None,
                search=search or None,
            )
        ]
    elif active_tab == "attention":
        attention_total = db.count_attention_tasks(
            task_type=task_type or None,
            search=search or None,
            only_unverified=only_unverified,
        )
        attention_pages = max(1, (attention_total + per_page - 1) // per_page)
        if selected_task_id is not None:
            resolved_page = _locate_task_page(
                "attention",
                selected_task_id,
                task_type_filter=task_type or None,
                search_filter=search or None,
                only_unverified_flag=only_unverified,
            )
            if resolved_page is not None:
                page = resolved_page
            else:
                missing_selected_task_id = selected_task_id
        page = min(page, attention_pages)
        attention_tasks = [
            _enrich_task_view(t)
            for t in db.list_attention_tasks(
                limit=per_page,
                offset=(page - 1) * per_page,
                task_type=task_type or None,
                search=search or None,
                only_unverified=only_unverified,
            )
        ]
        if selected_task_id is not None and missing_selected_task_id is None:
            if not any(t["id"] == selected_task_id for t in attention_tasks):
                missing_selected_task_id = selected_task_id
    elif active_tab == "in_progress":
        progress_total = db.count_in_progress_tasks(
            status=progress_status or None,
            task_type=task_type or None,
            search=search or None,
        )
        progress_pages = max(1, (progress_total + per_page - 1) // per_page)
        if selected_task_id is not None:
            resolved_page = _locate_task_page(
                "in_progress",
                selected_task_id,
                task_type_filter=task_type or None,
                search_filter=search or None,
                status_filter=progress_status or None,
            )
            if resolved_page is not None:
                page = resolved_page
            else:
                missing_selected_task_id = selected_task_id
        page = min(page, progress_pages)
        progress_tasks = [
            _enrich_task_view(t)
            for t in db.list_in_progress_tasks(
                limit=per_page,
                offset=(page - 1) * per_page,
                status=progress_status or None,
                task_type=task_type or None,
                search=search or None,
            )
        ]
        if selected_task_id is not None and missing_selected_task_id is None:
            if not any(t["id"] == selected_task_id for t in progress_tasks):
                missing_selected_task_id = selected_task_id
    else:
        finished_total = db.count_finished_tasks(
            task_type=task_type or None,
            result=result or None,
            search=search or None,
        )
        finished_pages = max(1, (finished_total + per_page - 1) // per_page)
        page = min(page, finished_pages)
        finished_tasks = [
            _enrich_task_view(t)
            for t in db.list_finished_tasks(
                limit=per_page,
                offset=(page - 1) * per_page,
                task_type=task_type or None,
                result=result or None,
                search=search or None,
            )
        ]

    current_user = get_current_user()
    role = current_user["role"] if current_user else None
    return {
        "active_tab": active_tab,
        "counts": counts,
        "attention_tasks": attention_tasks,
        "attention_total": attention_total,
        "attention_pages": attention_pages,
        "progress_tasks": progress_tasks,
        "progress_total": progress_total,
        "progress_pages": progress_pages,
        "finished_tasks": finished_tasks,
        "finished_total": finished_total,
        "finished_pages": finished_pages,
        "page": page,
        "selected_task_id": selected_task_id,
        "missing_selected_task_id": missing_selected_task_id,
        "filters": {
            "q": search,
            "type": task_type,
            "result": result,
            "status": status,
        },
        "updated_time_utc": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
        "can_act": role in ("admin", "operator"),
        "is_admin": role == "admin",
    }


@bp.route("/tasks")
@login_required
def list_backups():
    return render_template("backups.html", **_build_tasks_context())


@bp.route("/tasks/fragment")
@login_required
def list_backups_fragment():
    html = render_template("partials/tasks_content.html", **_build_tasks_context())
    response = current_app.response_class(html, mimetype="text/html")
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.route("/backups/fragment")
@login_required
def list_backups_fragment_legacy():
    return list_backups_fragment()


@bp.route("/tasks/<int:task_id>/restore", methods=["POST"])
@roles_required("admin", "operator")
def restore_backup(task_id):
    source_task = db.get_task(task_id)
    if not source_task or source_task["task_type"] != "backup":
        flash("Original backup task not found", "error")
        return _restore_reject_redirect()

    if source_task["status"] != "succeeded" or not source_task["source_backup_id"]:
        flash("Backup must complete successfully before it can be restored", "error")
        return _restore_reject_redirect()

    source_backup_id = source_task["source_backup_id"]
    dest_cluster_id = request.form.get("dest_cluster_id", type=int)
    dest_cluster = db.get_cluster(dest_cluster_id) if dest_cluster_id else None
    if not dest_cluster:
        flash("Pick a destination cluster to restore to", "error")
        return _restore_reject_redirect(task_id, source_backup_id)

    target_mode = (request.form.get("target_mode") or "").strip().lower()
    dest_volume_id = (request.form.get("dest_volume_id") or "").strip() or None
    if target_mode and target_mode not in {"new", "existing"}:
        flash("Invalid restore target option. Choose a new volume or an existing volume.", "error")
        return _restore_reject_redirect(task_id, source_backup_id)
    if target_mode == "new" and dest_volume_id:
        flash(
            "Cannot combine 'A new volume' with an existing destination volume. "
            "Clear the volume selection or choose 'An existing volume'.",
            "error",
        )
        return _restore_reject_redirect(task_id, source_backup_id)
    if target_mode == "existing" and not dest_volume_id:
        flash("Select an existing destination volume to overwrite, or choose 'A new volume'.", "error")
        return _restore_reject_redirect(task_id, source_backup_id)

    # Blank/omitted means "create a new volume" (Cinder's default restore
    # behavior); a value here means "restore into this existing volume".
    dest_volume_name = None
    if dest_volume_id:
        confirm_overwrite_volume_id = request.form.get("confirm_overwrite_volume_id") or ""
        if confirm_overwrite_volume_id != dest_volume_id:
            flash("Overwrite confirmation is required and must match the selected destination volume.", "error")
            return _restore_reject_redirect(task_id, source_backup_id)
        try:
            volume = OpenStackClient(dest_cluster, timeout=current_app.config["OPENSTACK_TIMEOUT"]).get_volume(dest_volume_id)
        except OpenStackError as exc:
            flash(f"Unable to validate destination volume: {exc}", "error")
            return _restore_reject_redirect(task_id, source_backup_id)
        if volume.get("status") != "available":
            flash("Destination volume must be in available status", "error")
            return _restore_reject_redirect(task_id, source_backup_id)

        raw_vol_name = (
            volume["name"].strip()
            if isinstance(volume, dict) and isinstance(volume.get("name"), str)
            else ""
        )
        dest_volume_name = raw_vol_name or dest_volume_id

        dest_size = parse_size_gib(volume)
        if dest_size is None:
            flash(
                "Overwrite blocked: destination volume capacity is unknown and could not be verified. "
                "Select a volume with known capacity or restore to a new volume.",
                "error",
            )
            return _restore_reject_redirect(task_id, source_backup_id)

        source_size = None
        if source_task.get("source_cluster_id"):
            source_cluster = db.get_cluster(source_task["source_cluster_id"])
            if source_cluster:
                recovery_timeout = max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5)))
                try:
                    source_client = OpenStackClient(
                        source_cluster,
                        timeout=recovery_timeout,
                        deadline=time.monotonic() + recovery_timeout,
                        retry_on_401=False,
                    )
                    source_backup = source_client.get_backup(source_backup_id)
                    source_size = parse_size_gib(source_backup)
                except OpenStackError as exc:
                    current_app.logger.warning(
                        "Unable to check source backup %s size before overwrite: %s",
                        source_backup_id,
                        exc,
                    )

        if source_size is None:
            flash(
                "Overwrite blocked: source backup capacity is unknown and could not be verified. "
                "Restore to a new volume instead.",
                "error",
            )
            return _restore_reject_redirect(task_id, source_backup_id)

        if dest_size < source_size:
            flash(
                f"Destination volume is too small ({dest_size} GiB) for this {source_size} GiB backup. "
                f"Select a volume of at least {source_size} GiB or restore to a new volume.",
                "error",
            )
            return _restore_reject_redirect(task_id, source_backup_id)

    confirmed_retry_task_id = request.form.get("confirmed_retry_task_id", type=int)
    restore_task_id, created = db.create_task(
        task_type="restore",
        volume_id=source_task["volume_id"],
        volume_name=source_task["volume_name"],
        source_backup_id=source_task["source_backup_id"],
        source_cluster_id=source_task["source_cluster_id"],
        dest_cluster_id=dest_cluster_id,
        created_by=get_current_user()["username"],
        status="queued",
        message="Queued",
        dest_volume_id=dest_volume_id,
        dest_volume_name=dest_volume_name,
        idempotency_key=f"restore:{source_task['source_backup_id']}:{dest_cluster_id}:{dest_volume_id or 'new'}",
        max_attempts=current_app.config["TASK_MAX_ATTEMPTS"],
        confirmed_retry_task_id=confirmed_retry_task_id,
        restore_audit={"ip_address": request.remote_addr},
    )
    if created:
        flash(f"Restore to {dest_cluster['name']} queued (task #{restore_task_id})", "success")
    else:
        existing = db.get_task(restore_task_id)
        if existing and existing["stage"] == "unverified":
            flash(
                f"Restore task #{restore_task_id} has an unknown result. "
                "Check the destination in OpenStack before confirming another restore.",
                "warning",
            )
            return redirect(url_for(
                "protection.index",
                **_restore_return_params(backup_id=source_backup_id),
                select=task_id,
                dest_cluster_id=dest_cluster_id,
                confirm_retry=restore_task_id,
                target="existing" if dest_volume_id else "new",
                dest_volume_id=dest_volume_id,
            ))
        flash(f"An equivalent restore task already exists (task #{restore_task_id})", "info")
    return redirect(url_for("backups.list_backups"))


@bp.route("/backups/<int:task_id>/restore", methods=["POST"])
@roles_required("admin", "operator")
def restore_backup_legacy(task_id):
    return restore_backup(task_id)


def _parse_confirm_backup_id(cluster_id):
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            user = get_current_user()
            db.create_audit_log(
                user["username"] if user else "anonymous",
                "backup.delete.blocked", "backup", f"{cluster_id}/invalid",
                "invalid_json", request.remote_addr,
            )
            return None, (jsonify({"status": "blocked", "reason": "invalid_json"}), 400)
        return payload.get("confirm_backup_id"), None
    return request.form.get("confirm_backup_id"), None


@bp.route("/backups/<int:cluster_id>/<backup_id>/delete", methods=["POST"])
@roles_required("admin")
def delete_backup(cluster_id, backup_id):
    confirm_backup_id, error = _parse_confirm_backup_id(cluster_id)
    if error is not None:
        return error
    result = manual_delete_backup(
        cluster_id,
        str(backup_id),
        confirm_backup_id,
        actor_id=get_current_user()["id"],
        ip_address=request.remote_addr,
    )
    return jsonify({"status": result.status, "reason": result.reason}), result.http_status


@bp.route("/backups/<int:cluster_id>/<backup_id>/delete/clear", methods=["POST"])
@roles_required("admin")
def clear_manual_delete(cluster_id, backup_id):
    confirm_backup_id, error = _parse_confirm_backup_id(cluster_id)
    if error is not None:
        return error
    result = clear_pending_manual_delete(
        cluster_id,
        str(backup_id),
        confirm_backup_id,
        actor_id=get_current_user()["id"],
        ip_address=request.remote_addr,
    )
    return jsonify({"status": result.status, "reason": result.reason}), result.http_status


@bp.route("/tasks/<int:task_id>/delete", methods=["POST"])
@roles_required("admin")
def delete_task(task_id):
    return_tab = _safe_tasks_tab(request.form.get("tab"))
    target = url_for("backups.list_backups", tab=return_tab) if return_tab else url_for("backups.list_backups")

    task = db.get_task(task_id)
    if not task:
        flash("Task not found", "error")
        return redirect(target)

    if task["status"] in ("queued", "running"):
        flash("Can't delete a task while it's still in progress", "error")
        return redirect(target)

    if task["task_type"] == "backup" and task["status"] == "succeeded":
        flash(
            "Cannot delete a succeeded backup task because it is required as a recovery point in Protection.",
            "error",
        )
        return redirect(target)

    if not db.delete_task(task_id):
        current = db.get_task(task_id)
        if current and current["task_type"] == "backup" and current["status"] == "succeeded":
            flash(
                "Cannot delete a succeeded backup task because it is required as a recovery point in Protection.",
                "error",
            )
        elif current and _enrich_task_view(current)["needs_restore_confirmation"]:
            flash("Cannot delete a restore task while it requires confirmation before retrying.", "error")
        elif current and current["status"] in ("queued", "running"):
            flash("Can't delete a task while it's still in progress", "error")
        else:
            flash("Task not found", "error")
        return redirect(target)

    db.create_audit_log(get_current_user()["username"], "task.deleted", "task", task_id, ip_address=request.remote_addr)
    flash(f"Task #{task_id} removed from history", "success")
    return redirect(target)


@bp.route("/backups/<int:task_id>/delete", methods=["POST"])
@roles_required("admin")
def delete_task_legacy(task_id):
    return delete_task(task_id)


@bp.route("/tasks/<int:task_id>/cancel", methods=["POST"])
@roles_required("admin", "operator")
def cancel_task(task_id):
    return_tab = _safe_tasks_tab(request.form.get("tab"))
    target = url_for("backups.list_backups", tab=return_tab) if return_tab else url_for("backups.list_backups")

    if not db.cancel_task(task_id):
        task = db.get_task(task_id)
        if task and task.get("restore_requested_at") is not None:
            flash("Cannot cancel task: OpenStack already accepted the restore request", "error")
        elif task and task.get("restore_submission_started"):
            flash("Cannot cancel task: OpenStack may have received the restore request", "error")
        else:
            flash("Only queued tasks can be cancelled", "error")
    else:
        db.create_audit_log(get_current_user()["username"], "task.cancelled", "task", task_id, ip_address=request.remote_addr)
        flash(f"Task #{task_id} cancelled", "success")
    return redirect(target)


@bp.route("/backups/<int:task_id>/cancel", methods=["POST"])
@roles_required("admin", "operator")
def cancel_task_legacy(task_id):
    return cancel_task(task_id)
