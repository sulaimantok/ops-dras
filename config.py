import os
from datetime import timedelta

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

MIN_SECRET_KEY_LENGTH = 32
INSECURE_SECRET_KEYS = frozenset({
    "change-me-in-production",
    "please-change-this-to-a-random-value",
})

MIN_ADMIN_PASSWORD_LENGTH = 12
INSECURE_ADMIN_PASSWORDS = frozenset({
    "admin",
    "change-me",
})


def validate_secret_key(secret_key):
    upgrade_hint = (
        "For an existing .env, replace only SECRET_KEY with output from `openssl rand -hex 32` "
        "and keep CLUSTER_CREDENTIALS_KEY, POSTGRES_PASSWORD, and other values intact. "
        "For a fresh install without .env, run scripts/init_env.sh."
    )
    if not isinstance(secret_key, str) or not secret_key.strip():
        raise RuntimeError(
            f"SECRET_KEY is required and must be at least 32 characters. {upgrade_hint}"
        )
    stripped = secret_key.strip()
    if stripped.lower() in INSECURE_SECRET_KEYS:
        raise RuntimeError(
            f"SECRET_KEY cannot use a default or example placeholder value. {upgrade_hint}"
        )
    if len(stripped) < MIN_SECRET_KEY_LENGTH:
        raise RuntimeError(
            f"SECRET_KEY must be at least 32 characters long. {upgrade_hint}"
        )
    return secret_key


def validate_default_admin_password(password):
    if not isinstance(password, str) or not password.strip():
        raise RuntimeError(
            "DEFAULT_ADMIN_PASSWORD is required on initial bootstrap when no administrator account exists "
            "(minimum 12 characters). Set a strong password in .env, or run scripts/init_env.sh on a fresh install."
        )
    stripped = password.strip()
    if stripped.lower() in INSECURE_ADMIN_PASSWORDS:
        raise RuntimeError(
            "DEFAULT_ADMIN_PASSWORD cannot use a default or example placeholder value on initial bootstrap. "
            "Set a strong password of at least 12 characters."
        )
    if len(stripped) < MIN_ADMIN_PASSWORD_LENGTH:
        raise RuntimeError(
            "DEFAULT_ADMIN_PASSWORD must be at least 12 characters long on initial bootstrap."
        )
    return password


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "")
    DATABASE_PATH = os.environ.get("DATABASE_PATH", os.path.join(BASE_DIR, "data", "ops-dras.sqlite3"))
    # PostgreSQL is the supported production backend. DATABASE_URL also
    # accepts sqlite:///... for legacy data migration and local tests.
    DATABASE_URL = os.environ.get("DATABASE_URL") or f"sqlite:///{DATABASE_PATH}"
    # A URL-safe Fernet key used to encrypt OpenStack passwords and
    # application-credential secrets at rest. New credentials cannot be
    # saved until this value is configured.
    CLUSTER_CREDENTIALS_KEY = os.environ.get("CLUSTER_CREDENTIALS_KEY", "")

    DEFAULT_ADMIN_USERNAME = os.environ.get("DEFAULT_ADMIN_USERNAME", "admin")
    DEFAULT_ADMIN_PASSWORD = os.environ.get("DEFAULT_ADMIN_PASSWORD", "")

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "1").lower() not in {"0", "false", "no"}
    SESSION_COOKIE_SAMESITE = "Lax"
    PERMANENT_SESSION_LIFETIME = timedelta(hours=int(os.environ.get("SESSION_LIFETIME_HOURS", "8")))

    # OpenStack connection details are intentionally NOT read from environment
    # variables. They are entered at runtime and stored encrypted in the
    # configured application database.

    OPENSTACK_TIMEOUT = int(os.environ.get("OPENSTACK_TIMEOUT", "30"))
    RECOVERY_CHECK_TIMEOUT = float(os.environ.get("RECOVERY_CHECK_TIMEOUT", "5"))
    VOLUME_LIST_TIMEOUT = float(os.environ.get("VOLUME_LIST_TIMEOUT", "12"))
    BACKUP_POLL_INTERVAL = int(os.environ.get("BACKUP_POLL_INTERVAL", "5"))
    BACKUP_POLL_TIMEOUT = int(os.environ.get("BACKUP_POLL_TIMEOUT", "1800"))
    RESTORE_POLL_TIMEOUT = int(os.environ.get("RESTORE_POLL_TIMEOUT", "7200"))
    TASK_MAX_ATTEMPTS = int(os.environ.get("TASK_MAX_ATTEMPTS", "3"))
    TASK_RETRY_BASE_SECONDS = int(os.environ.get("TASK_RETRY_BASE_SECONDS", "5"))
    WORKER_POLL_INTERVAL = float(os.environ.get("WORKER_POLL_INTERVAL", "2"))
    POLICY_WORKER_INTERVAL = max(1, int(os.environ.get("POLICY_WORKER_INTERVAL", "15")))
    RETENTION_WORKER_INTERVAL = max(60, int(os.environ.get("RETENTION_WORKER_INTERVAL", "300")))
    RETENTION_DELETE_ENABLED = os.environ.get("RETENTION_DELETE_ENABLED", "0").lower() in {"1", "true", "yes"}
    NOTIFICATION_WEBHOOK_HOSTS = os.environ.get("NOTIFICATION_WEBHOOK_HOSTS", "")
    NOTIFICATION_SMTP_HOSTS = os.environ.get("NOTIFICATION_SMTP_HOSTS", "")
    LOGIN_RATE_LIMIT_ATTEMPTS = int(os.environ.get("LOGIN_RATE_LIMIT_ATTEMPTS", "5"))
    LOGIN_RATE_LIMIT_WINDOW = int(os.environ.get("LOGIN_RATE_LIMIT_WINDOW", "300"))
    # Comma-separated reverse-proxy IPs or CIDR ranges trusted to supply
    # X-Forwarded-For. Empty (default) ignores X-Forwarded-For and uses
    # request.remote_addr only.
    TRUSTED_PROXIES = os.environ.get("TRUSTED_PROXIES", "")
    REQUIRE_HTTPS_AUTH_URL = os.environ.get("REQUIRE_HTTPS_AUTH_URL", "0").lower() not in {"0", "false", "no"}
    # Optional PEM bundle path used by OpenStackClient when verifying TLS.
    REQUESTS_CA_BUNDLE = os.environ.get("REQUESTS_CA_BUNDLE", "").strip()
    MAX_CONTENT_LENGTH = int(os.environ.get("MAX_CONTENT_LENGTH", str(3 * 1024 * 1024)))
