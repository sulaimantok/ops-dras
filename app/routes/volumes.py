import os

from flask import Blueprint, current_app, flash, redirect, render_template, request, send_from_directory, url_for
from werkzeug.exceptions import Conflict

from app import db
from app.formatting import DEFAULT_BACKUP_MODE
from app.routes.backups import _enrich_task_view
from app.security.auth import get_current_user, login_required, roles_required
from app.security.network import get_client_ip
from app.services.openstack import OpenStackClient
from app.services.volume_inventory import fetch_volumes_inventory

bp = Blueprint("volumes", __name__)


@bp.route("/")
@login_required
def index():
    return redirect(url_for("dashboard.index"))


@bp.route("/volumes")
@login_required
def list_volumes():
    raw_cluster_id = (request.args.get("cluster_id") or "").strip()
    cluster_id = request.args.get("cluster_id", type=int) if raw_cluster_id else None
    search_q = (request.args.get("q") or "").strip()
    coverage = (request.args.get("coverage") or "all").strip().lower()
    if coverage not in {"all", "with_backup", "without_backup"}:
        coverage = "all"
    state_filter = (request.args.get("state") or "all").strip().lower()
    bootable_filter = (request.args.get("bootable") or "all").strip().lower()
    if bootable_filter not in {"all", "true", "false"}:
        bootable_filter = "all"
    sort_key = (request.args.get("sort") or "name_asc").strip().lower()
    selected_vol_id = (request.args.get("selected_vol") or "").strip()
    selected_vol_cluster_id = request.args.get("selected_cluster_id", type=int)
    page = request.args.get("page", 1, type=int) or 1
    per_page = 15

    volume_timeout = max(0.1, float(current_app.config.get("VOLUME_LIST_TIMEOUT", 12)))
    auth_timeout = min(volume_timeout, max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5))))

    data = fetch_volumes_inventory(
        cluster_id=cluster_id,
        q=search_q,
        coverage=coverage,
        state=state_filter,
        bootable=bootable_filter,
        sort=sort_key,
        page=page,
        per_page=per_page,
        volume_timeout=volume_timeout,
        auth_timeout=auth_timeout,
        client_cls=OpenStackClient,
    )

    paginated_volumes = data["items"]
    all_items = data["all_items"]
    drilldown_volume = None
    drilldown_recovery_points = []
    drilldown_incident = None

    if selected_vol_id:
        drilldown_volume = next(
            (
                v for v in all_items
                if v["id"] == selected_vol_id
                and (selected_vol_cluster_id is None or v["cluster_id"] == selected_vol_cluster_id)
            ),
            None,
        )
    if drilldown_volume is None and paginated_volumes:
        drilldown_volume = paginated_volumes[0]

    if drilldown_volume and drilldown_volume["id"]:
        dv_cid = drilldown_volume["cluster_id"]
        dv_vid = drilldown_volume["id"]
        drilldown_recovery_points = db.list_recovery_points_for_volume(dv_cid, dv_vid, limit=3)
        raw_incident = db.related_restore_incident_for_volume(dv_cid, dv_vid)
        if raw_incident:
            drilldown_incident = _enrich_task_view(raw_incident)

    dist_index = os.path.join(current_app.static_folder, "dist", "index.html")
    has_hybrid_ui = os.path.isfile(dist_index)

    return render_template(
        "volumes.html",
        clusters=data["clusters"],
        selected_cluster=data["selected_cluster"],
        volumes=paginated_volumes,
        total_volumes=data["total_volumes"],
        page=data["page"],
        total_pages=data["total_pages"],
        search_q=data["filters"]["q"],
        coverage=data["filters"]["coverage"],
        state_filter=data["filters"]["state"],
        bootable_filter=data["filters"]["bootable"],
        sort_key=data["filters"]["sort"],
        available_states=data["available_states"],
        coverage_counts=data["coverage_counts"],
        cluster_statuses=data["cluster_statuses"],
        total_clusters=data["total_clusters"],
        responded_clusters=data["responded_clusters"],
        failed_clusters=data["failed_clusters"],
        partial=data["partial"],
        all_failed=data["all_failed"],
        drilldown_volume=drilldown_volume,
        drilldown_recovery_points=drilldown_recovery_points,
        drilldown_incident=drilldown_incident,
        fetched_utc=data["fetched_utc"],
        error=data["error"],
        has_hybrid_ui=has_hybrid_ui,
    )


@bp.route("/app/volumes")
@login_required
def hybrid_volumes():
    """Serve the progressive React + TypeScript + Vite static bundle for Volume Inventory."""
    dist_dir = os.path.join(current_app.static_folder, "dist")
    if not os.path.isfile(os.path.join(dist_dir, "index.html")):
        return redirect(url_for("volumes.list_volumes"))
    return send_from_directory(dist_dir, "index.html")


@bp.route("/volumes/backup", methods=["POST"])
@roles_required("admin", "operator")
def backup_volume():
    cluster_id = request.form.get("cluster_id", type=int)
    volume_id = request.form.get("volume_id")
    volume_name = request.form.get("volume_name", volume_id)
    backup_mode = request.form.get("backup_mode", DEFAULT_BACKUP_MODE)
    if backup_mode not in {"full", "incremental", "automatic"}:
        flash("Invalid backup type", "error")
        return redirect(url_for("volumes.list_volumes", cluster_id=cluster_id))

    cluster = db.get_cluster(cluster_id) if cluster_id else None
    if not cluster or not volume_id:
        flash("Missing cluster or volume", "error")
        return redirect(url_for("volumes.list_volumes"))

    actor = get_current_user()["username"]
    try:
        task_id, created = db.create_task(
            task_type="backup",
            volume_id=volume_id,
            volume_name=volume_name,
            source_cluster_id=cluster_id,
            created_by=actor,
            status="queued",
            message="Queued",
            backup_mode=backup_mode,
            idempotency_key=f"backup:{cluster_id}:{volume_id}",
            max_attempts=current_app.config["TASK_MAX_ATTEMPTS"],
        )
    except Conflict as exc:
        flash(exc.description, "error")
        return redirect(url_for("volumes.list_volumes", cluster_id=cluster_id))
    if created:
        db.create_audit_log(actor, "backup.queued", "task", task_id, ip_address=get_client_ip())
        flash(
            f"{backup_mode.title()} backup queued for volume {volume_name} on "
            f"{cluster['name']} (task #{task_id})",
            "success",
        )
    else:
        flash(f"An equivalent backup task already exists (task #{task_id})", "info")
    return redirect(url_for("backups.list_backups"))
