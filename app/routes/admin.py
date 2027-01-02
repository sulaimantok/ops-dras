from flask import Blueprint, flash, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError

from app import db
from app.security.auth import get_current_user, roles_required
from app.security.network import get_client_ip

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.route("")
@roles_required("admin")
def index():
    return render_template("admin.html", users=db.list_users(), audit_logs=db.list_audit_logs())


@bp.route("/users", methods=["POST"])
@roles_required("admin")
def create_user():
    username = request.form.get("username", "").strip()
    role = request.form.get("role", "viewer")
    try:
        user_id = db.create_user(username, request.form.get("password", ""), role)
    except (ValueError, IntegrityError):
        flash("Unable to create user: username may already exist or the input is invalid", "error")
        return redirect(url_for("admin.index"))
    db.create_audit_log(get_current_user()["username"], "user.created", "user", user_id, f"{username}:{role}", get_client_ip())
    flash(f"User '{username}' created", "success")
    return redirect(url_for("admin.index"))


@bp.route("/users/<username>/role", methods=["POST"])
@roles_required("admin")
def update_role(username):
    role = request.form.get("role", "")
    actor = get_current_user()["username"]
    if username == actor and role != "admin":
        flash("You cannot remove your own admin role", "error")
        return redirect(url_for("admin.index"))
    try:
        changed = db.update_user_role(username, role)
    except ValueError as exc:
        flash(str(exc), "error")
        return redirect(url_for("admin.index"))
    if changed:
        db.create_audit_log(actor, "user.role_updated", "user", username, role, get_client_ip())
        flash(f"Role for '{username}' updated", "success")
    return redirect(url_for("admin.index"))
