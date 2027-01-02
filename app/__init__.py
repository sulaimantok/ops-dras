import logging

from flask import Flask, flash, g, jsonify, request

from config import Config, validate_secret_key
from app import db as db_module
from app.formatting import DEFAULT_BACKUP_MODE, format_duration, format_gib, format_utc
from app.security.auth import get_current_user
from app.security.csrf import protect as csrf_protect, token as csrf_token
from app.security.network import parse_trusted_proxies
from app.version import __version__


def create_app(config_object=Config):
    app = Flask(__name__)
    app.config.from_object(config_object)
    if app.config.get("MAX_CONTENT_LENGTH") is None:
        app.config["MAX_CONTENT_LENGTH"] = 3 * 1024 * 1024

    logging.basicConfig(level=logging.INFO)

    validate_secret_key(app.config.get("SECRET_KEY"))
    parse_trusted_proxies(app.config.get("TRUSTED_PROXIES", ""))
    if not app.config["CLUSTER_CREDENTIALS_KEY"]:
        app.logger.warning("CLUSTER_CREDENTIALS_KEY is not configured; saving cluster credentials is disabled")

    db_module.init_db(app)

    app.before_request(csrf_protect)

    @app.errorhandler(413)
    def _handle_request_too_large(_err):
        if request.path.startswith("/api/") or request.is_json or (
            request.accept_mimetypes.best == "application/json"
        ):
            return jsonify({"error": "request_too_large"}), 413
        if request.path.startswith("/account/avatar"):
            flash("Upload is too large (maximum 2 MiB photo).", "error")
            if get_current_user():
                from app.routes.account import render_account
                return render_account("photo", status=413)
            return "Upload is too large (maximum 2 MiB photo).", 413
        flash("Request body is too large.", "error")
        return "Request body is too large (maximum 3 MiB).", 413
    app.jinja_env.filters["fmt_utc"] = format_utc
    app.jinja_env.filters["fmt_gib"] = format_gib
    app.jinja_env.filters["fmt_duration"] = format_duration

    def _attention_count(current_user):
        if not current_user:
            return 0
        endpoint = request.endpoint or ""
        if endpoint in (
            "static",
            "backups.list_backups_fragment",
            "backups.list_backups_fragment_legacy",
        ) or endpoint.startswith(("api.", "api_v1.")):
            return 0
        cached = getattr(g, "attention_count", None)
        if cached is not None:
            return cached
        try:
            count = int(db_module.task_tab_counts().get("attention", 0))
        except Exception:
            app.logger.warning("Failed to compute attention count", exc_info=True)
            count = 0
        g.attention_count = count
        return count

    def _template_context():
        user = get_current_user()
        return {
            "csrf_token": csrf_token,
            "app_version": __version__,
            "default_backup_mode": DEFAULT_BACKUP_MODE,
            "current_user": user,
            "attention_count": _attention_count(user),
        }

    app.context_processor(_template_context)

    from app.routes.auth import bp as auth_bp
    from app.routes.account import bp as account_bp
    from app.routes.volumes import bp as volumes_bp
    from app.routes.backups import bp as backups_bp
    from app.routes.backup_catalog import bp as backup_catalog_bp
    from app.routes.clusters import bp as clusters_bp
    from app.routes.api import bp as api_bp
    from app.routes.api_v1 import bp as api_v1_bp
    from app.routes.dashboard import bp as dashboard_bp
    from app.routes.admin import bp as admin_bp
    from app.routes.protection import bp as protection_bp
    from app.routes.backup_policies import bp as backup_policies_bp
    from app.routes.topology import bp as topology_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(account_bp)
    app.register_blueprint(volumes_bp)
    app.register_blueprint(backups_bp)
    app.register_blueprint(backup_catalog_bp)
    app.register_blueprint(clusters_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(api_v1_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(protection_bp)
    app.register_blueprint(backup_policies_bp)
    app.register_blueprint(topology_bp)

    return app
