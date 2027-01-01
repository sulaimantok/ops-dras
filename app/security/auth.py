from functools import wraps

from flask import abort, g, jsonify, redirect, request, session, url_for

from app import db

_UNLOADED = object()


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
    g._current_user = user
    return user


def _unauthenticated_response():
    endpoint = request.endpoint or ""
    if (
        request.path.startswith("/api/")
        or endpoint == "backups.list_backups_fragment"
        or request.path == "/backups/fragment"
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
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator
