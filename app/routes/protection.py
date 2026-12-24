import time

from flask import Blueprint, current_app, render_template, request

from app import db
from app.security.auth import login_required
from app.services.openstack import OpenStackClient, OpenStackError

bp = Blueprint("protection", __name__, url_prefix="/protection")


@bp.route("")
@login_required
def index():
    clusters = db.list_clusters()
    cluster_id = request.args.get("cluster_id", type=int)
    selected_cluster = db.get_cluster(cluster_id) if cluster_id else None
    volumes = []
    error = None
    if cluster_id and not selected_cluster:
        error = "Selected cluster not found."
    elif selected_cluster:
        try:
            client = OpenStackClient(selected_cluster, timeout=current_app.config["OPENSTACK_TIMEOUT"])
            volumes = client.list_volumes()
        except OpenStackError as exc:
            error = str(exc)

    recovery_query = request.args.get("recovery_q", "").strip()
    recovery_cluster_id = request.args.get("recovery_cluster_id", type=int)
    recovery_page = max(1, request.args.get("recovery_page", 1, type=int))
    recovery_per_page = 10
    recovery_total = db.count_recovery_points(
        search=recovery_query or None,
        cluster_id=recovery_cluster_id,
    )
    recovery_pages = max(1, (recovery_total + recovery_per_page - 1) // recovery_per_page)
    recovery_page = min(recovery_page, recovery_pages)
    recovery_start = (recovery_page - 1) * recovery_per_page
    page_tasks = db.list_recovery_points(
        limit=recovery_per_page,
        offset=recovery_start,
        search=recovery_query or None,
        cluster_id=recovery_cluster_id,
    )
    restore_candidates, unreachable_clusters = _check_recovery_points(page_tasks, clusters)
    return render_template(
        "protection.html",
        clusters=clusters,
        selected_cluster=selected_cluster,
        volumes=volumes,
        error=error,
        restore_candidates=restore_candidates,
        unreachable_clusters=unreachable_clusters,
        recovery_filters={"q": recovery_query, "cluster_id": recovery_cluster_id},
        recovery_page=recovery_page,
        recovery_pages=recovery_pages,
        recovery_total=recovery_total,
    )


def _mark_not_checked(task, cluster_name):
    task["live_status"] = "not_checked"
    task["live_label"] = "Not checked"
    task["live_note"] = (
        f"Status not verified: source cluster {cluster_name} could not be reached. "
        "Restore is still allowed, but verify this backup in OpenStack."
    )
    task["can_restore"] = True


def _check_recovery_points(page_tasks, clusters):
    """Check only the current page of backups against source Cinder."""
    recovery_timeout = max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5)))
    cluster_by_id = {cluster["id"]: cluster for cluster in clusters}
    clients = {}
    failed_clusters = set()
    unreachable_clusters = []
    candidates = []

    for task in page_tasks:
        backup_id = task.get("source_backup_id")
        cluster = cluster_by_id.get(task.get("source_cluster_id"))
        if not backup_id or not cluster:
            continue
        if cluster["id"] in failed_clusters:
            _mark_not_checked(task, cluster["name"])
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
                task["can_restore"] = False
            else:
                current_app.logger.warning("Unable to reconcile backup %s on %s: %s", backup_id, cluster["name"], exc)
                failed_clusters.add(cluster["id"])
                if cluster["name"] not in unreachable_clusters:
                    unreachable_clusters.append(cluster["name"])
                _mark_not_checked(task, cluster["name"])
            candidates.append(task)
            continue

        status = backup.get("status")
        if status == "available":
            task["live_status"] = "available"
            task["live_label"] = "available"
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

    return candidates, unreachable_clusters
