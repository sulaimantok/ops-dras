from datetime import datetime, timezone
import math

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from werkzeug.exceptions import Conflict

from app import db
from app.formatting import DEFAULT_BACKUP_MODE
from app.routes.backups import _enrich_task_view
from app.security.auth import get_current_user, login_required, roles_required
from app.services.openstack import OpenStackClient, OpenStackError

bp = Blueprint("volumes", __name__)


@bp.route("/")
@login_required
def index():
    return redirect(url_for("dashboard.index"))


@bp.route("/volumes")
@login_required
def list_volumes():
    clusters = db.list_clusters()
    cluster_id = request.args.get("cluster_id", type=int)
    search_q = (request.args.get("q") or "").strip()
    coverage = (request.args.get("coverage") or "all").strip().lower()
    if coverage not in {"all", "with_backup", "without_backup"}:
        coverage = "all"
    selected_vol_id = (request.args.get("selected_vol") or "").strip()
    page = request.args.get("page", 1, type=int)
    per_page = 15

    selected_cluster = None
    paginated_volumes = []
    total_volumes = 0
    total_pages = 1
    coverage_counts = {"all": 0, "with_backup": 0, "without_backup": 0}
    backup_stats = {}
    drilldown_volume = None
    drilldown_recovery_points = []
    drilldown_incident = None
    fetched_utc = datetime.now(timezone.utc).strftime("%d %b %Y · %H:%M UTC")
    error = None

    if not clusters:
        error = "No clusters configured yet. Go to Clusters to add one."
    elif cluster_id:
        selected_cluster = db.get_cluster(cluster_id)
        if not selected_cluster:
            error = "Selected cluster not found."
        else:
            try:
                client = OpenStackClient(selected_cluster, timeout=current_app.config["OPENSTACK_TIMEOUT"])
                all_volumes = client.list_volumes()
                all_vol_ids = [v.get("id") for v in all_volumes if v.get("id")]
                backup_stats = db.backup_stats_for_volumes(selected_cluster["id"], all_vol_ids)

                with_backup_count = sum(1 for v in all_volumes if backup_stats.get(v.get("id"), {}).get("count", 0) > 0)
                coverage_counts = {
                    "all": len(all_volumes),
                    "with_backup": with_backup_count,
                    "without_backup": len(all_volumes) - with_backup_count,
                }

                filtered = all_volumes
                if search_q:
                    q_lower = search_q.lower()
                    filtered = [
                        v for v in filtered
                        if q_lower in (v.get("name") or "").lower() or q_lower in (v.get("id") or "").lower()
                    ]
                if coverage == "with_backup":
                    filtered = [v for v in filtered if backup_stats.get(v.get("id"), {}).get("count", 0) > 0]
                elif coverage == "without_backup":
                    filtered = [v for v in filtered if backup_stats.get(v.get("id"), {}).get("count", 0) == 0]

                total_volumes = len(filtered)
                total_pages = max(1, math.ceil(total_volumes / per_page))
                if page < 1:
                    page = 1
                elif page > total_pages:
                    page = total_pages

                start_idx = (page - 1) * per_page
                paginated_volumes = filtered[start_idx : start_idx + per_page]

                if selected_vol_id:
                    drilldown_volume = next((v for v in all_volumes if v.get("id") == selected_vol_id), None)
                if drilldown_volume is None and paginated_volumes:
                    drilldown_volume = paginated_volumes[0]

                if drilldown_volume and drilldown_volume.get("id"):
                    drilldown_recovery_points = db.list_recovery_points_for_volume(
                        selected_cluster["id"],
                        drilldown_volume["id"],
                        limit=3,
                    )
                    raw_incident = db.related_restore_incident_for_volume(
                        selected_cluster["id"],
                        drilldown_volume["id"],
                    )
                    if raw_incident:
                        drilldown_incident = _enrich_task_view(raw_incident)
            except OpenStackError as exc:
                error = str(exc)

    return render_template(
        "volumes.html",
        clusters=clusters,
        selected_cluster=selected_cluster,
        volumes=paginated_volumes,
        total_volumes=total_volumes,
        page=page,
        total_pages=total_pages,
        search_q=search_q,
        coverage=coverage,
        coverage_counts=coverage_counts,
        backup_stats=backup_stats,
        drilldown_volume=drilldown_volume,
        drilldown_recovery_points=drilldown_recovery_points,
        drilldown_incident=drilldown_incident,
        fetched_utc=fetched_utc,
        error=error,
    )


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
        db.create_audit_log(actor, "backup.queued", "task", task_id, ip_address=request.remote_addr)
        flash(
            f"{backup_mode.title()} backup queued for volume {volume_name} on "
            f"{cluster['name']} (task #{task_id})",
            "success",
        )
    else:
        flash(f"An equivalent backup task already exists (task #{task_id})", "info")
    return redirect(url_for("backups.list_backups"))
