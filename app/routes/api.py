import time

from flask import Blueprint, jsonify, current_app, request

from app import db
from app.formatting import format_utc
from app.security.auth import get_current_user, login_required, roles_required
from app.security.network import get_client_ip
from app.services.openstack import OpenStackClient, OpenStackError, friendly_cluster_error, parse_size_gib
from app.version import __version__

bp = Blueprint("api", __name__)


@bp.route("/healthz")
def health():
    return jsonify({"status": "ok", "version": __version__})


@bp.route("/readyz")
def readiness():
    try:
        db.ping()
    except Exception:  # noqa: BLE001
        current_app.logger.exception("readiness database check failed")
        return jsonify({"status": "not_ready", "database": "unavailable"}), 503
    return jsonify({"status": "ready", "database": "ok", "version": __version__})


@bp.route("/api/audit-logs")
@roles_required("admin")
def audit_logs():
    return jsonify(db.list_audit_logs())


@bp.route("/api/users")
@roles_required("admin")
def users_list():
    return jsonify([
        {"id": user["id"], "username": user["username"], "role": user["role"], "created_at": str(user["created_at"])}
        for user in db.list_users()
    ])


@bp.route("/api/users/<username>/role", methods=["POST"])
@roles_required("admin")
def user_role(username):
    role = request.form.get("role", "")
    current_user = get_current_user()
    if username == current_user["username"] and role != "admin":
        return jsonify({"error": "You cannot remove your own admin role"}), 400
    try:
        changed = db.update_user_role(username, role)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    if not changed:
        return jsonify({"error": "user not found"}), 404
    db.create_audit_log(current_user["username"], "user.role_updated", "user", username, role, get_client_ip())
    return jsonify({"username": username, "role": role})


@bp.route("/api/tasks")
@login_required
def tasks_status():
    return jsonify(db.list_tasks())


@bp.route("/api/clusters/<int:cluster_id>/volumes")
@login_required
def cluster_volumes(cluster_id):
    """Used by the restore plan to populate existing destination volumes."""
    cfg = db.get_cluster(cluster_id)
    if not cfg:
        return jsonify({"error": "cluster not found"}), 404

    volume_timeout = max(0.1, float(current_app.config.get("VOLUME_LIST_TIMEOUT", 12)))
    auth_timeout = min(volume_timeout, max(0.1, float(current_app.config.get("RECOVERY_CHECK_TIMEOUT", 5))))
    try:
        client = OpenStackClient(
            cfg,
            timeout=volume_timeout,
            deadline=time.monotonic() + volume_timeout,
            auth_timeout=auth_timeout,
            retry_on_401=False,
        )
        volumes = client.list_volumes()
    except OpenStackError as exc:
        summary, detail = friendly_cluster_error(cfg["name"], exc)
        return jsonify({"error": summary, "detail": detail, "code": exc.code}), 502

    latest_map = db.latest_backups_for_volumes(cluster_id, [v.get("id") for v in volumes])
    result = []
    for v in volumes:
        vol_id = v.get("id")
        raw_name = (v.get("name") or "").strip()
        lb = latest_map.get(vol_id)
        if lb:
            if lb["is_incremental"] is None:
                lb_type = (lb["backup_mode"] or "full").title()
            else:
                lb_type = "Incremental" if lb["is_incremental"] else "Full"
        else:
            lb_type = None
        result.append({
            "id": vol_id,
            "name": raw_name or vol_id,
            "raw_name": raw_name,
            "size": parse_size_gib(v),
            "status": v.get("status"),
            "last_backup_at": format_utc(lb["finished_at"] or lb["updated_at"]) if lb else None,
            "last_backup_id": lb["source_backup_id"] if lb else None,
            "last_backup_type": lb_type,
        })
    return jsonify(result)
