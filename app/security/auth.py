from functools import wraps
from uuid import UUID

from flask import abort, g, jsonify, redirect, request, session, url_for

from app import db

_UNLOADED = object()
MANUAL_DELETE_ENDPOINTS = frozenset({"backups.delete_backup", "backups.clear_manual_delete"})


def safe_backup_resource_id(view_args):
    args = view_args or {}
    cluster_id = args.get("cluster_id")
    backup_id = args.get("backup_id")
    safe_cluster = cluster_id if isinstance(cluster_id, int) and not isinstance(cluster_id, bool) else "invalid"
    try:
        safe_backup = str(UUID(str(backup_id))) if backup_id is not None else "invalid"
    except (ValueError, TypeError, AttributeError):
        safe_backup = "invalid"
    return f"{safe_cluster}/{safe_backup}"


def get_current_user():
    cached = getattr(g, "_current_user", _UNLOADED)
    if cached is not _UNLOADED:
        return cached
    user_id = session.get("user_id")
    if not user_id:
        g._current_user = None
        return None
    user = db.get_user_by_id(user_id)
    if user is None:
        session.clear()
        g._current_user = None
        return None
    db_sv = int(user.get("session_version") or 1)
    raw_sv = session.get("sv")
    if raw_sv is None:
        # Pre-4B cookies (and test fixtures setting only session["user_id"]) remain
        # valid at initial version 1, and are invalidated once password changes bump sv >= 2.
        cookie_sv = 1
    else:
        try:
            cookie_sv = int(raw_sv)
        except (TypeError, ValueError):
            cookie_sv = 0
    if cookie_sv != db_sv:
        session.clear()
        g._current_user = None
        return None
    g._current_user = user
    return user


def _unauthenticated_response():
    endpoint = request.endpoint or ""
    if (
        request.path.startswith("/api/")
        or endpoint in {"backups.list_backups_fragment", "backups.list_backups_fragment_legacy"}
        or endpoint in MANUAL_DELETE_ENDPOINTS
        or request.path in {"/tasks/fragment", "/backups/fragment"}
    ):
        return jsonify({"error": "session_expired"}), 401
    return redirect(url_for("auth.login", next=request.path))


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not get_current_user():
            return _unauthenticated_response()
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user:
                return _unauthenticated_response()
            if user["role"] not in roles:
                if request.endpoint in MANUAL_DELETE_ENDPOINTS:
                    db.create_audit_log(
                        user["username"], "backup.delete.blocked", "backup",
                        safe_backup_resource_id(request.view_args), "admin_required", request.remote_addr,
                    )
                    return jsonify({"status": "blocked", "reason": "admin_required"}), 403
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator
