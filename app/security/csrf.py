"""Small same-origin CSRF protection without a form framework dependency."""
import hmac
import secrets

from flask import abort, jsonify, request, session


def token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def _tokens_match(left, right):
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))


def _reject_csrf():
    if request.endpoint == "backups.delete_backup":
        return jsonify({"status": "blocked", "reason": "invalid_csrf"}), 400
    abort(400, "Invalid or missing CSRF token")


def protect():
    """Reject unsafe requests missing a matching form field or X-CSRF-Token header."""
    if request.method in {"GET", "HEAD", "OPTIONS", "TRACE"}:
        return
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
