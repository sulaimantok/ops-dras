"""Small same-origin CSRF protection without a form framework dependency."""
import hmac
import secrets

from flask import abort, jsonify, request, session

from app import db
from app.security.auth import MANUAL_DELETE_ENDPOINTS, get_current_user, is_json_api_request, safe_backup_resource_id
from app.security.network import get_client_ip


def token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _tokens_match(left, right):
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _reject_csrf():
    if request.endpoint in MANUAL_DELETE_ENDPOINTS:
        user = get_current_user()
        db.create_audit_log(
            user["username"] if user else "anonymous", "backup.delete.blocked", "backup",
            safe_backup_resource_id(request.view_args), "invalid_csrf", get_client_ip(),
        )
        return jsonify({"status": "blocked", "reason": "invalid_csrf"}), 400
    if request.path.startswith("/api/"):
        return jsonify({"error": "invalid_csrf"}), 400
    abort(400, "Invalid or missing CSRF token")


def protect():
    """Reject unsafe requests missing a matching form field or X-CSRF-Token header."""
    if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return
    # Return JSON 401 before CSRF for expired sessions on protected JSON APIs.
    if is_json_api_request() and not get_current_user():
        return jsonify({"error": "session_expired"}), 401
    form_token = request.form.get("csrf_token")
    header_values = request.headers.getlist("X-CSRF-Token")
    if len(header_values) > 1:
        return _reject_csrf()
    header_token = header_values[0] if header_values else None
    if form_token is not None and header_token is not None and not _tokens_match(form_token, header_token):
        return _reject_csrf()
    supplied = form_token if form_token is not None else (header_token or "")
    if not isinstance(supplied, str) or not supplied.isascii() or not _tokens_match(supplied, token()):
        return _reject_csrf()
