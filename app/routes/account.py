"""Account Center routes: profile, safe raster avatar blob, password change, preferences."""
import io
import ipaddress
import warnings

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from PIL import Image, ImageOps, UnidentifiedImageError, features
from werkzeug.security import check_password_hash

from app import db
from app.security.auth import get_current_user, login_required
from config import INSECURE_ADMIN_PASSWORDS, MIN_ADMIN_PASSWORD_LENGTH

bp = Blueprint("account", __name__, url_prefix="/account")

ACCOUNT_TABS = ("profile", "photo", "password", "preferences")
MAX_AVATAR_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_AVATAR_STORED_BYTES = 128 * 1024
AVATAR_SIZE = (256, 256)
MAX_AVATAR_DIMENSION = 4096
MAX_AVATAR_PIXELS = 16_000_000
ALLOWED_AVATAR_MIMES = frozenset({"image/png", "image/jpeg", "image/webp"})
ALLOWED_AVATAR_FORMATS = frozenset({"PNG", "JPEG", "WEBP"})
_DISALLOWED_SNIFF_PREFIXES = (b"<svg", b"<?xml", b"<!doctype", b"<html", b"<script")

AVATAR_COLOR_LABELS = {
    "#1d4ed8": "Cobalt",
    "#0369a1": "Ocean",
    "#0f766e": "Teal",
    "#334155": "Slate",
    "#7c3aed": "Violet",
    "#b45309": "Amber",
}


def _client_ip():
    """Return a validated IP from remote_addr only (never trust raw X-Forwarded-For)."""
    raw = (request.remote_addr or "").strip()
    if not raw:
        return None
    try:
        addr = ipaddress.ip_address(raw)
    except ValueError:
        return None
    text = str(addr)
    return text if len(text) <= 64 else None


def _avatar_url_for(user):
    if not user or not user.get("has_avatar"):
        return None
    updated = user.get("avatar_updated_at")
    if updated is not None:
        return url_for("account.get_avatar", user_id=user["id"], v=int(updated.timestamp()))
    return url_for("account.get_avatar", user_id=user["id"])


def render_account(tab="profile", status=200):
    user = get_current_user()
    active_tab = tab if tab in ACCOUNT_TABS else "profile"
    return (
        render_template(
            "account.html",
            user=user,
            active_tab=active_tab,
            prefs=user["preferences"],
            avatar_colors=db.AVATAR_COLORS,
            avatar_color_labels=AVATAR_COLOR_LABELS,
            avatar_color_slugs=db.AVATAR_COLOR_SLUGS,
            table_densities=db.TABLE_DENSITIES,
            allowed_timezones=db.ALLOWED_TIMEZONES,
            avatar_url=_avatar_url_for(user),
            min_password_length=MIN_ADMIN_PASSWORD_LENGTH,
        ),
        status,
    )


_render_account = render_account


def _process_avatar_upload(file_storage):
    if not file_storage or not (file_storage.filename or "").strip():
        raise ValueError("Choose a PNG, JPEG, or WebP image to upload.")

    declared_mime = (file_storage.mimetype or "").split(";", 1)[0].strip().lower()
    if declared_mime and declared_mime not in ALLOWED_AVATAR_MIMES:
        raise ValueError("Only PNG, JPEG, and WebP images are allowed.")

    raw = file_storage.stream.read(MAX_AVATAR_UPLOAD_BYTES + 1)
    if not raw:
        raise ValueError("The uploaded file is empty.")
    if len(raw) > MAX_AVATAR_UPLOAD_BYTES:
        raise ValueError("Avatar image must be 2 MiB or smaller.")

    prefix = raw[:256].lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    if any(prefix.startswith(marker) for marker in _DISALLOWED_SNIFF_PREFIXES):
        raise ValueError("Only PNG, JPEG, and WebP raster images are allowed.")

    Image.MAX_IMAGE_PIXELS = MAX_AVATAR_PIXELS
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as img:
                if img.format not in ALLOWED_AVATAR_FORMATS:
                    raise ValueError("Only PNG, JPEG, and WebP images are allowed.")
                width, height = img.size
                if width <= 0 or height <= 0 or width > MAX_AVATAR_DIMENSION or height > MAX_AVATAR_DIMENSION:
                    raise ValueError("Image dimensions must be between 1 and 4096 pixels.")
                if width * height > MAX_AVATAR_PIXELS:
                    raise ValueError("Image pixel dimensions exceed the safety limit.")
                if getattr(img, "is_animated", False) or getattr(img, "n_frames", 1) > 1:
                    raise ValueError("Animated or multi-frame images are not allowed.")
                img.load()
                oriented = ImageOps.exif_transpose(img)
                has_alpha = oriented.mode in ("RGBA", "LA") or (
                    oriented.mode == "P" and "transparency" in oriented.info
                )
                target_mode = "RGBA" if has_alpha else "RGB"
                converted = oriented.convert(target_mode)
                fitted = ImageOps.fit(converted, AVATAR_SIZE, method=Image.Resampling.LANCZOS)
                # Copy raw pixels into a brand-new image so no EXIF, XMP, ICC, or text chunks survive.
                clean = Image.frombytes(target_mode, AVATAR_SIZE, fitted.tobytes())
    except (Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("Image dimensions exceed the safety limit.") from None
    except (UnidentifiedImageError, OSError):
        raise ValueError("The uploaded file is not a valid PNG, JPEG, or WebP image.") from None

    if features.check("webp"):
        for quality in (82, 72, 60, 48):
            buf = io.BytesIO()
            clean.save(buf, format="WEBP", quality=quality, method=4)
            data = buf.getvalue()
            if len(data) <= MAX_AVATAR_STORED_BYTES:
                return data, "image/webp"

    buf = io.BytesIO()
    clean.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    if len(data) <= MAX_AVATAR_STORED_BYTES:
        return data, "image/png"

    raise ValueError("Processed image exceeded the 128 KiB storage limit. Try a simpler image.")


@bp.route("")
@login_required
def index():
    return _render_account(request.args.get("tab", "profile"))


@bp.route("/profile", methods=["POST"])
@login_required
def update_profile():
    user = get_current_user()
    display_name = request.form.get("display_name", "")
    avatar_color = request.form.get("avatar_color", "")
    try:
        db.update_user_profile(user["id"], display_name=display_name, avatar_color=avatar_color)
    except ValueError as exc:
        flash(str(exc), "error")
        return _render_account("profile", status=400)
    db.create_audit_log(
        user["username"],
        "user.profile_updated",
        "user",
        user["id"],
        ip_address=_client_ip(),
    )
    flash("Profile updated.", "success")
    return redirect(url_for("account.index", tab="profile"))


@bp.route("/avatar", methods=["POST"])
@login_required
def upload_avatar():
    user = get_current_user()
    try:
        blob, mime = _process_avatar_upload(request.files.get("avatar"))
    except ValueError as exc:
        flash(str(exc), "error")
        return _render_account("photo", status=400)

    db.set_user_avatar(user["id"], blob=blob, mime=mime)
    db.create_audit_log(
        user["username"],
        "user.avatar_updated",
        "user",
        user["id"],
        details=f"{mime}:{len(blob)}B",
        ip_address=_client_ip(),
    )
    flash("Profile photo updated.", "success")
    return redirect(url_for("account.index", tab="photo"))


@bp.route("/avatar/delete", methods=["POST"])
@login_required
def delete_avatar():
    user = get_current_user()
    db.clear_user_avatar(user["id"])
    db.create_audit_log(
        user["username"],
        "user.avatar_removed",
        "user",
        user["id"],
        ip_address=_client_ip(),
    )
    flash("Profile photo removed.", "success")
    return redirect(url_for("account.index", tab="photo"))


@bp.route("/avatar/<int:user_id>")
@login_required
def get_avatar(user_id):
    current = get_current_user()
    if user_id != current["id"] and current["role"] != "admin":
        abort(403)
    record = db.get_user_avatar(user_id)
    if not record or not record.get("avatar_blob"):
        abort(404)
    mime = record.get("avatar_mime")
    if mime not in {"image/webp", "image/png"}:
        abort(404)
    response = Response(bytes(record["avatar_blob"]), mimetype=mime)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, max-age=300"
    return response


@bp.route("/password", methods=["POST"])
@login_required
def change_password():
    user = get_current_user()
    client_ip = _client_ip()
    limit = current_app.config["LOGIN_RATE_LIMIT_ATTEMPTS"]
    window = current_app.config["LOGIN_RATE_LIMIT_WINDOW"]

    if db.count_recent_password_change_failures(user["username"], window) >= limit:
        db.create_audit_log(
            user["username"],
            "user.password_change_blocked",
            "user",
            user["id"],
            ip_address=client_ip,
        )
        flash("Too many failed password attempts. Try again later.", "error")
        return _render_account("password", status=429)

    current_password = request.form.get("current_password", "")
    new_password = request.form.get("new_password", "")
    confirm_password = request.form.get("confirm_password", "")

    if not current_password or not check_password_hash(user["password_hash"], current_password):
        db.create_audit_log(
            user["username"],
            "user.password_change_failed",
            "user",
            user["id"],
            details="invalid current password",
            ip_address=client_ip,
        )
        flash("Current password is incorrect.", "error")
        return _render_account("password", status=400)

    if not new_password.strip() or len(new_password) < MIN_ADMIN_PASSWORD_LENGTH:
        flash(f"New password must be at least {MIN_ADMIN_PASSWORD_LENGTH} non-whitespace characters.", "error")
        return _render_account("password", status=400)

    if new_password.strip().lower() in INSECURE_ADMIN_PASSWORDS:
        flash("New password cannot use a common or example placeholder value.", "error")
        return _render_account("password", status=400)

    if new_password != confirm_password:
        flash("New password and confirmation do not match.", "error")
        return _render_account("password", status=400)

    if new_password == current_password:
        flash("New password must be different from your current password.", "error")
        return _render_account("password", status=400)

    expected_sv = int(user["session_version"])
    try:
        new_sv = db.update_user_password(
            user["id"],
            new_password=new_password,
            expected_session_version=expected_sv,
            audit_actor=user["username"],
            audit_ip=client_ip,
        )
    except ValueError as exc:
        flash(str(exc), "error")
        return _render_account("password", status=400)
    if new_sv is None:
        flash("Your password was changed in another session. Please try again.", "error")
        return _render_account("password", status=409)
    session["sv"] = new_sv
    flash("Password updated. Other signed-in sessions have been signed out.", "success")
    return redirect(url_for("account.index", tab="password"))


@bp.route("/preferences", methods=["POST"])
@login_required
def update_preferences():
    user = get_current_user()
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"error": "JSON object required"}), 400
        try:
            prefs = db.update_user_preferences(user["id"], payload)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify({"ok": True, "preferences": prefs})

    updates = {}
    if "sidebar_collapsed_present" in request.form or "sidebar_collapsed" in request.form:
        updates["sidebar_collapsed"] = request.form.get("sidebar_collapsed") in {"1", "true", "on", "yes"}
    if "table_density" in request.form:
        updates["table_density"] = request.form.get("table_density", "")
    if "timezone" in request.form:
        updates["timezone"] = request.form.get("timezone", "")
    try:
        db.update_user_preferences(user["id"], updates)
    except ValueError as exc:
        flash(str(exc), "error")
        return _render_account("preferences", status=400)
    db.create_audit_log(
        user["username"],
        "user.preferences_updated",
        "user",
        user["id"],
        ip_address=_client_ip(),
    )
    flash("Preferences saved.", "success")
    return redirect(url_for("account.index", tab="preferences"))
