import calendar
from collections import Counter
from datetime import date, datetime, timezone
import time

from flask import Blueprint, current_app, render_template, request, url_for

from app import db
from app.formatting import _parse_utc_datetime, format_utc
from app.security.auth import get_current_user, login_required
from app.services.openstack import OpenStackClient, OpenStackError, friendly_cluster_error, parse_size_gib

bp = Blueprint("protection", __name__, url_prefix="/protection")


def _parse_month_param(raw):
    text = (raw or "").strip()
    if len(text) != 7 or text[4] != "-":
        return None
    try:
        year = int(text[:4])
        month = int(text[5:7])
    except ValueError:
        return None
    if not (1 <= year <= 9999 and 1 <= month <= 12):
        return None
    return year, month


def _parse_day_param(raw):
    text = (raw or "").strip()
    if len(text) != 10:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except (ValueError, OverflowError):
        return None


def _shift_month(year, month, delta):
    total = year * 12 + (month - 1) + delta
    new_year = total // 12
    new_month = (total % 12) + 1
    if not (1 <= new_year <= 9999):
        return None
    return new_year, new_month


def _build_calendar_data(year, month, day_counts, selected_day, today_utc, recovery_query, recovery_cluster_id):
    cal = calendar.Calendar(firstweekday=0)
    month_str = f"{year:04d}-{month:02d}"
    prev_ym = _shift_month(year, month, -1)
    next_ym = _shift_month(year, month, 1)
    base_kwargs = {
        "tab": "restore",
        "recovery_q": recovery_query or None,
        "recovery_cluster_id": recovery_cluster_id or None,
    }
    weeks = []
    for week in cal.monthdayscalendar(year, month):
        row = []
        for day_num in week:
            if day_num == 0:
                row.append(None)
                continue
            cell_date = date(year, month, day_num)
            iso = cell_date.isoformat()
            cnt = int(day_counts.get(iso, 0))
            row.append({
                "date_iso": iso,
                "day_num": day_num,
                "count": cnt,
                "dots": min(cnt, 3),
                "extra_dots": max(0, cnt - 3),
                "is_selected": selected_day is not None and cell_date == selected_day,
                "is_today": cell_date == today_utc,
                "label": cell_date.strftime("%d %b %Y"),
                "href": url_for("protection.index", month=month_str, day=iso, **base_kwargs),
            })
        weeks.append(row)

    return {
        "month_str": month_str,
        "month_label": date(year, month, 1).strftime("%B %Y"),
        "month_total": sum(int(v) for v in day_counts.values()),
        "prev_href": url_for("protection.index", month=f"{prev_ym[0]:04d}-{prev_ym[1]:02d}", **base_kwargs) if prev_ym else None,
        "prev_label": date(prev_ym[0], prev_ym[1], 1).strftime("%B %Y") if prev_ym else None,
        "next_href": url_for("protection.index", month=f"{next_ym[0]:04d}-{next_ym[1]:02d}", **base_kwargs) if next_ym else None,
        "next_label": date(next_ym[0], next_ym[1], 1).strftime("%B %Y") if next_ym else None,
        "clear_day_href": url_for("protection.index", month=month_str, **base_kwargs),
        "weeks": weeks,
        "selected_day_iso": selected_day.isoformat() if selected_day else None,
        "selected_day_label": selected_day.strftime("%A, %d %b %Y") if selected_day else None,
    }


def _interactive_volume_client(cluster):
    # Auth stays capped by RECOVERY_CHECK_TIMEOUT so dead clusters fail fast,
    # while healthy clusters keep the remaining VOLUME_LIST_TIMEOUT for /volumes/detail.
    volume_timeout = max(0.1, float(current_app.config.get("VOLUME_LIST_TIMEOUT", 12)))
    auth_timeout = min(volume_timeout, max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5))))
    return OpenStackClient(
        cluster,
        timeout=volume_timeout,
        deadline=time.monotonic() + volume_timeout,
        auth_timeout=auth_timeout,
        retry_on_401=False,
    )


def _resolve_active_tab():
    raw_tab = request.args.get("tab", "").strip().lower()
    if raw_tab in {"restore", "backup"}:
        return raw_tab
    restore_params = ("recovery_q", "recovery_cluster_id", "recovery_page", "select", "month", "day")
    if "cluster_id" in request.args and not any(k in request.args for k in restore_params):
        return "backup"
    return "restore"


def _load_nojs_destination(dest_cluster, source_size_gib, requested_volume_id):
    result = {
        "loaded": True,
        "cluster": dest_cluster,
        "error": None,
        "error_detail": None,
        "volumes": [],
        "eligible": [],
        "blocked": [],
        "selected_volume": None,
    }
    try:
        volumes = _interactive_volume_client(dest_cluster).list_volumes()
    except OpenStackError as exc:
        summary, detail = friendly_cluster_error(dest_cluster["name"], exc)
        result["error"] = summary
        result["error_detail"] = detail
        return result

    latest_map = db.latest_backups_for_volumes(dest_cluster["id"], [v.get("id") for v in volumes])
    name_counts = Counter((v.get("name") or "").strip().lower() for v in volumes if (v.get("name") or "").strip())

    for v in volumes:
        vol_id = v.get("id")
        raw_name = (v.get("name") or "").strip()
        display_name = raw_name or vol_id or "(unnamed)"
        size = parse_size_gib(v)
        status = v.get("status") or "unknown"

        lb = latest_map.get(vol_id)
        if lb:
            if lb["is_incremental"] is None:
                lb_type = (lb["backup_mode"] or "full").title()
            else:
                lb_type = "Incremental" if lb["is_incremental"] else "Full"
            last_backup_at = format_utc(lb["finished_at"] or lb["updated_at"])
        else:
            lb_type = None
            last_backup_at = None

        status_blocked = status != "available"
        if size is None:
            capacity_state = "unknown_dest"
            capacity_title = "Capacity check blocked: target size unknown"
            capacity_detail = (
                f"{display_name} does not report a known size in OpenStack. "
                "Overwriting is blocked until capacity can be verified. Restore to a new volume instead."
            )
        elif source_size_gib is None:
            capacity_state = "unknown_source"
            capacity_title = "Capacity check blocked: source size unknown"
            capacity_detail = (
                "Source backup size could not be verified. "
                "Overwriting is blocked until both capacities are known. Restore to a new volume instead."
            )
        elif size < source_size_gib:
            capacity_state = "too_small"
            capacity_title = f"Capacity check blocked ({size:,} GiB < {source_size_gib:,} GiB)"
            capacity_detail = (
                f"{display_name} ({size:,} GiB) is smaller than this {source_size_gib:,} GiB backup. "
                f"Select a volume of at least {source_size_gib:,} GiB or restore to a new volume."
            )
        else:
            capacity_state = "ok"
            capacity_title = f"Capacity check passed ({size:,} GiB >= {source_size_gib:,} GiB)"
            capacity_detail = f"{display_name} can accommodate this {source_size_gib:,} GiB backup."

        blocked_reasons = []
        option_tags = []
        if status_blocked:
            blocked_reasons.append(f"{status} (must be available)")
            option_tags.append(status)
        if capacity_state == "unknown_dest":
            blocked_reasons.append("Size unknown")
            option_tags.append("Size unknown")
        elif capacity_state == "unknown_source":
            blocked_reasons.append("Source size unknown")
            option_tags.append("Source size unknown")
        elif capacity_state == "too_small":
            blocked_reasons.append(f"{size:,} GiB < {source_size_gib:,} GiB")
            option_tags.append(f"{size:,} GiB < {source_size_gib:,} GiB")

        is_blocked = bool(blocked_reasons)
        size_label = f"{size:,} GiB" if size is not None else "Size unknown"
        if is_blocked:
            option_label = f"{display_name} · {' · '.join(option_tags)} (blocked)"
        else:
            option_label = f"{display_name} · Available · {size_label}"

        is_duplicate = bool(raw_name) and name_counts[raw_name.lower()] > 1
        entry = {
            "id": vol_id,
            "name": display_name,
            "raw_name": raw_name,
            "size": size,
            "status": status,
            "status_blocked": status_blocked,
            "capacity_state": capacity_state,
            "capacity_title": capacity_title,
            "capacity_detail": capacity_detail,
            "is_blocked": is_blocked,
            "blocked_reasons": blocked_reasons,
            "option_label": option_label,
            "last_backup_at": last_backup_at,
            "last_backup_type": lb_type,
            "needs_id_confirm": (not raw_name) or is_duplicate,
        }
        result["volumes"].append(entry)
        if is_blocked:
            result["blocked"].append(entry)
        else:
            result["eligible"].append(entry)

    if requested_volume_id:
        result["selected_volume"] = next(
            (v for v in result["volumes"] if v["id"] == requested_volume_id),
            None,
        )
    return result


@bp.route("")
@login_required
def index():
    clusters = db.list_clusters()
    cluster_by_id = {c["id"]: c for c in clusters}
    current_user = get_current_user()
    can_act = bool(current_user and current_user["role"] in ("admin", "operator"))
    active_tab = _resolve_active_tab()

    cluster_id = request.args.get("cluster_id", type=int)
    selected_cluster = cluster_by_id.get(cluster_id) if cluster_id else None
    volumes = []
    error = None
    error_detail = None

    recovery_query = request.args.get("recovery_q", "").strip()
    recovery_cluster_id = request.args.get("recovery_cluster_id", type=int)
    recovery_page = max(1, request.args.get("recovery_page", 1, type=int))
    recovery_per_page = 10
    recovery_pages = 1
    recovery_total = 0
    restore_candidates = []
    unreachable_clusters = []
    cluster_errors = []
    selected_candidate = None
    selection_error = None
    default_dest_cluster_id = None
    target_mode = "new"
    nojs_dest = None
    calendar_data = None
    selected_day = None
    explicit_month = None

    if active_tab == "backup":
        if cluster_id and not selected_cluster:
            error = "Selected cluster not found."
        elif selected_cluster:
            try:
                volumes = _interactive_volume_client(selected_cluster).list_volumes()
            except OpenStackError as exc:
                error, error_detail = friendly_cluster_error(selected_cluster["name"], exc)
    else:
        today_utc = datetime.now(timezone.utc).date()
        selected_day = _parse_day_param(request.args.get("day"))
        explicit_month = _parse_month_param(request.args.get("month"))
        if explicit_month is not None:
            cal_year, cal_month = explicit_month
        elif selected_day is not None:
            cal_year, cal_month = selected_day.year, selected_day.month
        else:
            cal_year, cal_month = today_utc.year, today_utc.month

        recovery_total = db.count_recovery_points(
            search=recovery_query or None,
            cluster_id=recovery_cluster_id,
            utc_date=selected_day,
        )
        recovery_pages = max(1, (recovery_total + recovery_per_page - 1) // recovery_per_page)
        recovery_page = min(recovery_page, recovery_pages)
        recovery_start = (recovery_page - 1) * recovery_per_page
        page_tasks = db.list_recovery_points(
            limit=recovery_per_page,
            offset=recovery_start,
            search=recovery_query or None,
            cluster_id=recovery_cluster_id,
            utc_date=selected_day,
        )
        day_counts = db.monthly_recovery_point_counts(
            cal_year,
            cal_month,
            search=recovery_query or None,
            cluster_id=recovery_cluster_id,
        )
        if explicit_month is None and selected_day is None and not day_counts and page_tasks:
            latest_dt = _parse_utc_datetime(page_tasks[0].get("finished_at") or page_tasks[0].get("updated_at"))
            if latest_dt is not None and (latest_dt.year, latest_dt.month) != (cal_year, cal_month):
                cal_year, cal_month = latest_dt.year, latest_dt.month
                day_counts = db.monthly_recovery_point_counts(
                    cal_year,
                    cal_month,
                    search=recovery_query or None,
                    cluster_id=recovery_cluster_id,
                )

        calendar_data = _build_calendar_data(
            cal_year,
            cal_month,
            day_counts,
            selected_day,
            today_utc,
            recovery_query,
            recovery_cluster_id,
        )
        restore_candidates, unreachable_clusters, cluster_errors = _check_recovery_points(page_tasks, clusters)

        select_id = request.args.get("select", type=int)
        if select_id is not None:
            matched = next((t for t in restore_candidates if t["id"] == select_id), None)
            if matched and matched.get("can_restore"):
                selected_candidate = matched
            elif matched:
                vol_label = matched.get("volume_name") or matched.get("volume_id")
                selection_error = (
                    f"The requested recovery point ({vol_label}) is {matched.get('live_label') or 'unavailable'} "
                    "and cannot be restored. Choose an available backup from the list."
                )
            else:
                selection_error = (
                    "The requested recovery point is not on this page or cannot be restored. "
                    "Choose a backup from the list."
                )

        requested_dest_id = request.args.get("dest_cluster_id", type=int)
        if requested_dest_id and requested_dest_id in cluster_by_id:
            default_dest_cluster_id = requested_dest_id
        elif len(clusters) == 1:
            default_dest_cluster_id = clusters[0]["id"]

        requested_target = (request.args.get("target") or request.args.get("target_mode") or "").strip().lower()
        if can_act and selected_candidate and requested_target == "existing" and default_dest_cluster_id:
            target_mode = "existing"
            nojs_dest = _load_nojs_destination(
                cluster_by_id[default_dest_cluster_id],
                selected_candidate.get("source_size_gib"),
                (request.args.get("dest_volume_id") or "").strip(),
            )

    return render_template(
        "protection.html",
        active_tab=active_tab,
        can_act=can_act,
        clusters=clusters,
        selected_cluster=selected_cluster,
        volumes=volumes,
        error=error,
        error_detail=error_detail,
        restore_candidates=restore_candidates,
        unreachable_clusters=unreachable_clusters,
        cluster_errors=cluster_errors,
        recovery_filters={"q": recovery_query, "cluster_id": recovery_cluster_id},
        calendar_data=calendar_data,
        selected_day=selected_day,
        recovery_page=recovery_page,
        recovery_pages=recovery_pages,
        recovery_total=recovery_total,
        selected_candidate=selected_candidate,
        selection_error=selection_error,
        default_dest_cluster_id=default_dest_cluster_id,
        target_mode=target_mode,
        nojs_dest=nojs_dest,
    )


def _mark_not_checked(task, summary):
    task["live_status"] = "not_checked"
    task["live_label"] = "Not checked"
    task["live_note"] = (
        f"Status not verified: {summary} "
        "Restore is still allowed, but verify this backup in OpenStack."
    )
    task["source_size_gib"] = None
    task["can_restore"] = True


def _check_recovery_points(page_tasks, clusters):
    """Check only the current page of backups against source Cinder."""
    recovery_timeout = max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5)))
    cluster_by_id = {cluster["id"]: cluster for cluster in clusters}
    clients = {}
    failed_clusters = {}
    unreachable_clusters = []
    cluster_errors_by_id = {}
    candidates = []

    for task in page_tasks:
        backup_id = task.get("source_backup_id")
        cluster = cluster_by_id.get(task.get("source_cluster_id"))
        if not backup_id or not cluster:
            continue
        if cluster["id"] in failed_clusters:
            entry = cluster_errors_by_id[cluster["id"]]
            entry["count"] += 1
            _mark_not_checked(task, failed_clusters[cluster["id"]])
            candidates.append(task)
            continue
        try:
            client = clients.get(cluster["id"])
            if client is None:
                # Share one deadline per cluster so auth and checks cannot stack retries.
                client = OpenStackClient(
                    cluster,
                    timeout=recovery_timeout,
                    deadline=time.monotonic() + recovery_timeout,
                    retry_on_401=False,
                )
                clients[cluster["id"]] = client
            backup = client.get_backup(backup_id)
        except OpenStackError as exc:
            if exc.http_status == 404:
                task["live_status"] = "not_found"
                task["live_label"] = "Not found"
                task["live_note"] = "Backup was not found in OpenStack (404). Restore is unavailable."
                task["source_size_gib"] = None
                task["can_restore"] = False
            else:
                current_app.logger.warning("Unable to reconcile backup %s on %s: %s", backup_id, cluster["name"], exc)
                summary, detail = friendly_cluster_error(cluster["name"], exc)
                failed_clusters[cluster["id"]] = summary
                if cluster["name"] not in unreachable_clusters:
                    unreachable_clusters.append(cluster["name"])
                cluster_errors_by_id[cluster["id"]] = {
                    "cluster": cluster["name"],
                    "summary": summary,
                    "detail": detail,
                    "code": getattr(exc, "code", "openstack_error"),
                    "count": 1,
                }
                _mark_not_checked(task, summary)
            candidates.append(task)
            continue

        status = backup.get("status")
        task["source_size_gib"] = parse_size_gib(backup)
        if status == "available":
            task["live_status"] = "available"
            task["live_label"] = "Available"
            task["live_note"] = ""
            task["live_backup"] = backup
            task["can_restore"] = True
        else:
            status_label = status or "unavailable"
            task["live_status"] = status_label
            task["live_label"] = status_label
            task["live_note"] = (
                f"Backup status in OpenStack is '{status_label}'. Only 'available' backups can be restored."
            )
            task["live_backup"] = backup
            task["can_restore"] = False
        candidates.append(task)

    return candidates, unreachable_clusters, list(cluster_errors_by_id.values())
