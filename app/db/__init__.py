"""Database access layer backed by SQLAlchemy Core.

The same queries run against PostgreSQL (production) and SQLite (legacy
migration/local testing). Schema creation is owned by Alembic, not this file.
"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from uuid import uuid4

from flask import current_app
from sqlalchemy import and_, case, create_engine, exists, func, inspect, not_, or_, select, text, update
from sqlalchemy.engine import make_url
from werkzeug.exceptions import Conflict
from werkzeug.security import check_password_hash, generate_password_hash

from config import INSECURE_ADMIN_PASSWORDS, MIN_ADMIN_PASSWORD_LENGTH, validate_default_admin_password
from app.db.schema import (
    audit_logs,
    backup_schedules,
    clusters,
    metadata,
    retention_deletions,
    retention_policies,
    tasks,
    users,
)
from app.security.credentials import CredentialCipher
from app.security.redaction import redact_error

logger = logging.getLogger(__name__)
TASK_LOCK_NAMESPACE = 0x4F445241

CLUSTER_FIELDS = [
    "name", "auth_url", "auth_method", "username", "password",
    "app_cred_id", "app_cred_secret", "project_name", "project_id",
    "user_domain", "project_domain", "region", "verify_ssl",
]
CLUSTER_SCOPE_FIELDS = (
    "auth_url", "auth_method", "username", "app_cred_id",
    "project_name", "project_id", "user_domain", "project_domain", "region",
)


def _engine():
    return current_app.extensions["ops_dras_db_engine"]


def _credential_cipher(required=False):
    key = current_app.config.get("CLUSTER_CREDENTIALS_KEY", "")
    if not key:
        if required:
            raise ValueError("CLUSTER_CREDENTIALS_KEY must be configured before saving cluster credentials")
        return None
    return CredentialCipher(key)


def _decrypt_cluster(row):
    cluster = dict(row)
    cipher = _credential_cipher()
    if cipher:
        for field in ("password", "app_cred_secret"):
            cluster[field] = cipher.decrypt(cluster[field])
    return cluster


def _encrypt_cluster_fields(fields):
    secret_fields = {field: fields[field] for field in ("password", "app_cred_secret") if field in fields}
    if not any(secret_fields.values()):
        return fields
    cipher = _credential_cipher(required=True)
    encrypted = dict(fields)
    for field, value in secret_fields.items():
        encrypted[field] = cipher.encrypt(value)
    return encrypted


def _database_url(app):
    url = app.config["DATABASE_URL"]
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite" and parsed.database and parsed.database != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(parsed.database)), exist_ok=True)
    return url


def _assert_schema(engine):
    required = set(metadata.tables)
    existing = set(inspect(engine).get_table_names())
    missing = required - existing
    if missing:
        raise RuntimeError(
            "Database schema is not initialized. Run `alembic upgrade head` before starting ops-dras. "
            f"Missing tables: {', '.join(sorted(missing))}"
        )


def _migrate_cluster_credentials(engine):
    key = current_app.config.get("CLUSTER_CREDENTIALS_KEY", "")
    if not key:
        return
    cipher = CredentialCipher(key)
    with engine.begin() as conn:
        for row in conn.execute(select(clusters.c.id, clusters.c.password, clusters.c.app_cred_secret)).mappings():
            for field in ("password", "app_cred_secret"):
                if row[field] and row[field].startswith("enc:v1:"):
                    cipher.decrypt(row[field])  # fail startup immediately when the configured key is wrong
            values = {
                field: cipher.encrypt(row[field])
                for field in ("password", "app_cred_secret")
                if row[field] and not row[field].startswith("enc:v1:")
            }
            if values:
                conn.execute(update(clusters).where(clusters.c.id == row["id"]).values(**values))


def _bootstrap_admin_user(engine, config):
    default_username = (config.get("DEFAULT_ADMIN_USERNAME") or "").strip()
    with engine.begin() as conn:
        admin_match = users.c.role == "admin"
        if default_username:
            admin_match = or_(admin_match, users.c.username == default_username)
        has_admin = conn.execute(select(users.c.id).where(admin_match).limit(1)).first() is not None
        if has_admin:
            return
        if not default_username or len(default_username) > 255:
            raise RuntimeError("DEFAULT_ADMIN_USERNAME must be between 1 and 255 characters on initial bootstrap.")
        admin_password = validate_default_admin_password(config.get("DEFAULT_ADMIN_PASSWORD"))
        values = {
            "username": default_username,
            "password_hash": generate_password_hash(admin_password),
            "role": "admin",
        }
        # Every Gunicorn worker creates an app instance. Use a native
        # upsert so simultaneous first boots seed one admin safely.
        if engine.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
            statement = insert(users).values(**values).on_conflict_do_nothing(index_elements=[users.c.username])
        elif engine.dialect.name == "sqlite":
            from sqlalchemy.dialects.sqlite import insert
            statement = insert(users).values(**values).on_conflict_do_nothing(index_elements=[users.c.username])
        else:
            statement = users.insert().values(**values)
        conn.execute(statement)


def _warn_insecure_admin_passwords(engine):
    with engine.connect() as conn:
        rows = conn.execute(
            select(users.c.username, users.c.password_hash)
            .where(users.c.role == "admin")
            .order_by(users.c.username)
        ).mappings().all()
    candidates = sorted(INSECURE_ADMIN_PASSWORDS)
    for row in rows:
        username = row["username"]
        stored_hash = row["password_hash"]
        if not isinstance(stored_hash, str) or not stored_hash:
            logger.warning(
                "Administrator account '%s' has an empty or unreadable password hash. "
                "Replace this account; see docs/deployment.md#replace-a-legacy-admin-password.",
                username,
            )
            continue
        for candidate in candidates:
            try:
                matched = check_password_hash(stored_hash, candidate)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "Administrator account '%s' has an unreadable password hash. "
                    "Replace this account; see docs/deployment.md#replace-a-legacy-admin-password.",
                    username,
                )
                break
            if matched:
                logger.warning(
                    "Administrator account '%s' still uses a documented example password. "
                    "Create a replacement administrator account, sign in with it, and delete this row via SQL. "
                    "See docs/deployment.md#replace-a-legacy-admin-password.",
                    username,
                )
                break


def init_db(app):
    engine = create_engine(_database_url(app), pool_pre_ping=True, hide_parameters=True)
    app.extensions["ops_dras_db_engine"] = engine
    try:
        _assert_schema(engine)
        with app.app_context():
            _migrate_cluster_credentials(engine)
            _bootstrap_admin_user(engine, app.config)
            _warn_insecure_admin_passwords(engine)
    except Exception:
        engine.dispose()
        app.extensions.pop("ops_dras_db_engine", None)
        raise


@contextmanager
def db_cursor():
    with _engine().begin() as conn:
        yield conn


AVATAR_COLORS = ("#1d4ed8", "#0369a1", "#0f766e", "#334155", "#7c3aed", "#b45309")
AVATAR_COLOR_SLUGS = {
    "#1d4ed8": "cobalt",
    "#0369a1": "ocean",
    "#0f766e": "teal",
    "#334155": "slate",
    "#7c3aed": "violet",
    "#b45309": "amber",
}
DEFAULT_AVATAR_COLOR = "#1d4ed8"
TABLE_DENSITIES = ("comfortable", "compact")
ALLOWED_TIMEZONES = ("UTC",)
DEFAULT_USER_PREFERENCES = {
    "sidebar_collapsed": False,
    "table_density": "comfortable",
    "timezone": "UTC",
}
_USER_COLUMNS = (
    users.c.id,
    users.c.username,
    users.c.password_hash,
    users.c.role,
    users.c.created_at,
    users.c.display_name,
    users.c.avatar_color,
    users.c.avatar_mime,
    users.c.avatar_updated_at,
    users.c.preferences_json,
    users.c.session_version,
    users.c.last_login_at,
    users.c.avatar_blob.is_not(None).label("has_avatar"),
)


def parse_user_preferences(raw_json):
    prefs = dict(DEFAULT_USER_PREFERENCES)
    if not raw_json:
        return prefs
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return prefs
    if not isinstance(parsed, dict):
        return prefs
    if isinstance(parsed.get("sidebar_collapsed"), bool):
        prefs["sidebar_collapsed"] = parsed["sidebar_collapsed"]
    if parsed.get("table_density") in TABLE_DENSITIES:
        prefs["table_density"] = parsed["table_density"]
    if parsed.get("timezone") in ALLOWED_TIMEZONES:
        prefs["timezone"] = parsed["timezone"]
    return prefs


def normalize_display_name(value):
    if value is None:
        return None
    cleaned = "".join(ch for ch in str(value) if ord(ch) >= 32 and ord(ch) != 127).strip()
    if len(cleaned) > 80:
        raise ValueError("Display name must be 80 characters or fewer")
    return cleaned or None


def user_initials(user):
    if not user:
        return "??"
    source = (user.get("display_name") or user.get("username") or "").strip()
    parts = [part for part in source.split() if part]
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    if parts:
        return parts[0][:2].upper()
    return "??"


def has_saved_sidebar_preference(raw_json):
    if not raw_json:
        return False
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and isinstance(parsed.get("sidebar_collapsed"), bool)


def _row_to_user(row):
    data = dict(row)
    data["has_avatar"] = bool(data.get("has_avatar"))
    data["session_version"] = int(data.get("session_version") or 1)
    color = data.get("avatar_color")
    data["avatar_color"] = color if color in AVATAR_COLORS else DEFAULT_AVATAR_COLOR
    data["avatar_tone"] = AVATAR_COLOR_SLUGS[data["avatar_color"]]
    data["preferences"] = parse_user_preferences(data.get("preferences_json"))
    data["has_saved_sidebar_pref"] = has_saved_sidebar_preference(data.get("preferences_json"))
    data["initials"] = user_initials(data)
    return data


def get_user_by_id(user_id):
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        return None
    with db_cursor() as conn:
        row = conn.execute(select(*_USER_COLUMNS).where(users.c.id == user_id)).mappings().first()
        return _row_to_user(row) if row else None


def get_user_by_username(username):
    with db_cursor() as conn:
        row = conn.execute(select(*_USER_COLUMNS).where(users.c.username == username)).mappings().first()
        return _row_to_user(row) if row else None


def list_users():
    with db_cursor() as conn:
        rows = conn.execute(select(*_USER_COLUMNS).order_by(users.c.username)).mappings()
        return [_row_to_user(row) for row in rows]


def update_user_profile(user_id, *, display_name, avatar_color):
    normalized_name = normalize_display_name(display_name)
    color = (avatar_color or "").strip().lower()
    if not color:
        color = DEFAULT_AVATAR_COLOR
    if color not in AVATAR_COLORS:
        raise ValueError("Invalid avatar color")
    with db_cursor() as conn:
        result = conn.execute(
            update(users)
            .where(users.c.id == user_id)
            .values(display_name=normalized_name, avatar_color=color)
        )
        return result.rowcount == 1


def get_user_avatar(user_id):
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        return None
    with db_cursor() as conn:
        row = conn.execute(
            select(users.c.avatar_blob, users.c.avatar_mime, users.c.avatar_updated_at)
            .where(users.c.id == user_id)
        ).mappings().first()
        return dict(row) if row else None


def set_user_avatar(user_id, *, blob, mime):
    if mime not in {"image/webp", "image/png"}:
        raise ValueError("Unsupported avatar MIME type")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with db_cursor() as conn:
        result = conn.execute(
            update(users)
            .where(users.c.id == user_id)
            .values(avatar_blob=blob, avatar_mime=mime, avatar_updated_at=now)
        )
        return result.rowcount == 1


def clear_user_avatar(user_id):
    with db_cursor() as conn:
        result = conn.execute(
            update(users)
            .where(users.c.id == user_id)
            .values(avatar_blob=None, avatar_mime=None, avatar_updated_at=None)
        )
        return result.rowcount == 1


def validate_password(password, label="Password"):
    """Validate password strength: >= 12 non-whitespace chars and not a placeholder."""
    if not isinstance(password, str) or not password.strip():
        raise ValueError(f"{label} must be at least {MIN_ADMIN_PASSWORD_LENGTH} non-whitespace characters")
    stripped = password.strip()
    if stripped.lower() in INSECURE_ADMIN_PASSWORDS:
        raise ValueError(f"{label} cannot use a common or example placeholder value")
    if len(stripped) < MIN_ADMIN_PASSWORD_LENGTH:
        raise ValueError(f"{label} must be at least {MIN_ADMIN_PASSWORD_LENGTH} non-whitespace characters")
    return password


def update_user_password(
    user_id,
    *,
    new_password,
    expected_session_version=None,
    audit_actor=None,
    audit_ip=None,
):
    validate_password(new_password, label="Password")
    password_hash = generate_password_hash(new_password)
    where_clauses = [users.c.id == user_id]
    if expected_session_version is not None:
        where_clauses.append(func.coalesce(users.c.session_version, 1) == int(expected_session_version))
    with db_cursor() as conn:
        result = conn.execute(
            update(users)
            .where(*where_clauses)
            .values(
                password_hash=password_hash,
                session_version=func.coalesce(users.c.session_version, 1) + 1,
            )
        )
        if result.rowcount != 1:
            return None
        new_sv = conn.execute(
            select(users.c.session_version).where(users.c.id == user_id)
        ).scalar_one()
        if audit_actor is not None:
            conn.execute(audit_logs.insert().values(
                actor=audit_actor or "system",
                action="user.password_changed",
                resource_type="user",
                resource_id=str(user_id),
                details="session_version rotated",
                ip_address=audit_ip,
            ))
        return int(new_sv)


def update_user_preferences(user_id, updates):
    if not isinstance(updates, dict):
        raise ValueError("Preferences payload must be an object")
    with db_cursor() as conn:
        raw = conn.execute(
            select(users.c.preferences_json).where(users.c.id == user_id)
        ).scalar_one_or_none()
        prefs = parse_user_preferences(raw)
        if "sidebar_collapsed" in updates:
            val = updates["sidebar_collapsed"]
            if not isinstance(val, bool):
                raise ValueError("sidebar_collapsed must be a boolean")
            prefs["sidebar_collapsed"] = val
        if "table_density" in updates:
            val = updates["table_density"]
            if val not in TABLE_DENSITIES:
                raise ValueError("table_density must be 'comfortable' or 'compact'")
            prefs["table_density"] = val
        if "timezone" in updates:
            val = updates["timezone"]
            if val not in ALLOWED_TIMEZONES:
                raise ValueError("timezone must be 'UTC'")
            prefs["timezone"] = val
        conn.execute(
            update(users)
            .where(users.c.id == user_id)
            .values(preferences_json=json.dumps(prefs, sort_keys=True))
        )
        return prefs


def touch_user_last_login(user_id):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with db_cursor() as conn:
        conn.execute(update(users).where(users.c.id == user_id).values(last_login_at=now))


def create_user(username, password, role="viewer"):
    username = username.strip()
    if not username or len(username) > 255:
        raise ValueError("Username is required and must be 255 characters or fewer")
    validate_password(password, label="Password")
    if role not in {"admin", "operator", "viewer"}:
        raise ValueError("Invalid role")
    with db_cursor() as conn:
        result = conn.execute(users.insert().values(
            username=username, password_hash=generate_password_hash(password), role=role,
        ))
        return result.inserted_primary_key[0]


def update_user_role(username, role):
    if role not in {"admin", "operator", "viewer"}:
        raise ValueError("Invalid role")
    with db_cursor() as conn:
        result = conn.execute(update(users).where(users.c.username == username).values(role=role))
        return result.rowcount == 1


def list_clusters():
    with db_cursor() as conn:
        rows = conn.execute(select(clusters).order_by(clusters.c.name.asc())).mappings()
        return [_decrypt_cluster(row) for row in rows]


def list_cluster_summaries():
    """Return cluster metadata (id, name, region) without decrypting stored secrets."""
    with db_cursor() as conn:
        rows = conn.execute(
            select(clusters.c.id, clusters.c.name, clusters.c.region).order_by(clusters.c.name.asc())
        ).mappings()
        return [dict(row) for row in rows]


def list_clusters_tolerant():
    """Return (decrypted_by_id, decrypt_errors_by_id) so one bad secret never crashes callers."""
    decrypted = {}
    errors = {}
    with db_cursor() as conn:
        rows = conn.execute(select(clusters).order_by(clusters.c.name.asc())).mappings().all()
    for row in rows:
        cid = row["id"]
        cname = row["name"]
        try:
            decrypted[cid] = _decrypt_cluster(row)
        except Exception:  # noqa: BLE001
            logger.warning("Failed to decrypt credentials for cluster %s (id=%s)", cname, cid)
            errors[cid] = f"{cname} credentials could not be decrypted. Check CLUSTER_CREDENTIALS_KEY or update the cluster."
    return decrypted, errors


def get_cluster(cluster_id):
    with db_cursor() as conn:
        row = conn.execute(select(clusters).where(clusters.c.id == cluster_id)).mappings().first()
        return _decrypt_cluster(row) if row else None


def create_cluster(**fields):
    fields = _encrypt_cluster_fields(fields)
    values = {field: fields[field] for field in CLUSTER_FIELDS if field in fields}
    with db_cursor() as conn:
        result = conn.execute(clusters.insert().values(**values))
        return result.inserted_primary_key[0]


def _scope_value(field, value):
    text_val = (value or "").strip() if isinstance(value, str) else ""
    return text_val.rstrip("/") if field == "auth_url" else text_val


def update_cluster(cluster_id, **fields):
    from app.services.backup_safety import has_pending_deletion_for_cluster, lock_cluster_operations

    values = {field: value for field, value in fields.items() if field in CLUSTER_FIELDS}
    if not values:
        return
    values = _encrypt_cluster_fields(values)
    with db_cursor() as conn:
        lock_cluster_operations(conn, cluster_id)
        existing = conn.execute(select(clusters).where(clusters.c.id == cluster_id)).mappings().first()
        if existing is None:
            return
        scope_changed = any(
            field in values and _scope_value(field, values[field]) != _scope_value(field, existing[field])
            for field in CLUSTER_SCOPE_FIELDS
        )
        if scope_changed and has_pending_deletion_for_cluster(conn, cluster_id):
            raise Conflict(
                "Cluster endpoint, project, region, or identity cannot be changed while a backup deletion is pending."
            )
        conn.execute(update(clusters).where(clusters.c.id == cluster_id).values(**values, updated_at=text("CURRENT_TIMESTAMP")))


def delete_cluster(cluster_id):
    from app.services.backup_safety import has_pending_deletion_for_cluster, lock_cluster_operations

    with db_cursor() as conn:
        lock_cluster_operations(conn, cluster_id)
        active = conn.execute(
            select(tasks.c.id).where(
                tasks.c.status.in_(["queued", "running"]),
                (tasks.c.source_cluster_id == cluster_id) | (tasks.c.dest_cluster_id == cluster_id),
            ).limit(1)
        ).first()
        if active is not None:
            raise Conflict("Cluster cannot be deleted while it is used by an active task.")
        if has_pending_deletion_for_cluster(conn, cluster_id):
            raise Conflict("Cluster cannot be deleted while a backup deletion is pending reconciliation.")
        conn.execute(clusters.delete().where(clusters.c.id == cluster_id))


def create_task(task_type, volume_id=None, volume_name=None, source_backup_id=None,
                source_cluster_id=None, dest_cluster_id=None, created_by=None,
                status="queued", message=None, dest_volume_id=None,
                dest_volume_name=None,
                idempotency_key=None, max_attempts=3, backup_mode="full",
                parent_backup_id=None, confirmed_retry_task_id=None, restore_audit=None):
    from app.services.backup_safety import (
        deletion_key,
        find_deletion_marker,
        lock_cluster_operations,
        normalize_backup_id,
        pending_deletion,
    )
    from app.services.backup_scheduler import active_backup

    values = dict(
        task_type=task_type, volume_id=volume_id, volume_name=volume_name,
        source_backup_id=source_backup_id, source_cluster_id=source_cluster_id,
        dest_cluster_id=dest_cluster_id, dest_volume_id=dest_volume_id,
        dest_volume_name=dest_volume_name,
        backup_mode=backup_mode, parent_backup_id=parent_backup_id,
        status=status, stage="queued", message=message, created_by=created_by,
        idempotency_key=idempotency_key, max_attempts=max_attempts,
    )
    with db_cursor() as conn:
        for cluster_id in sorted({source_cluster_id, dest_cluster_id} - {None}):
            lock_cluster_operations(conn, cluster_id)
        if task_type == "backup" and status == "queued" and conn.dialect.name == "postgresql":
            if pending_deletion(conn, source_cluster_id):
                raise Conflict(
                    "A backup deletion is pending on this cluster. Wait for it to settle before creating a backup."
                )
            if idempotency_key:
                existing_id = active_backup(conn, source_cluster_id, volume_id)
                if existing_id is not None:
                    return existing_id, False
        if task_type == "restore":
            marker = find_deletion_marker(conn, source_cluster_id, source_backup_id)
            if marker is not None:
                if marker["origin"] == "retention" and marker["attempted_at"] is None and marker["deleted_at"] is None:
                    conn.execute(retention_deletions.delete().where(
                        deletion_key(marker["cluster_id"], marker["backup_id"]),
                        retention_deletions.c.origin == "retention",
                        retention_deletions.c.attempted_at.is_(None),
                        retention_deletions.c.deleted_at.is_(None),
                    ))
                    conn.execute(audit_logs.insert().values(
                        actor=created_by or "system", action="retention.skipped",
                        resource_type="task", resource_id=str(marker["task_id"]),
                    ))
                elif marker["origin"] == "manual":
                    raise Conflict(
                        "This recovery point is being deleted or has already been deleted."
                    )
                else:
                    raise Conflict(
                        "This recovery point is being expired or has already expired under its retention policy."
                    )
            if values["source_backup_id"]:
                values["source_backup_id"] = normalize_backup_id(values["source_backup_id"])
        if not idempotency_key:
            result = conn.execute(tasks.insert().values(**values))
            return result.inserted_primary_key[0], True

        if conn.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        statement = insert(tasks).values(**values).on_conflict_do_nothing(
            index_elements=[tasks.c.idempotency_key],
        ).returning(tasks.c.id)
        query = select(tasks.c.id, tasks.c.status, tasks.c.stage).where(tasks.c.idempotency_key == idempotency_key)
        if conn.dialect.name == "postgresql":
            query = query.with_for_update()
        used_retry_task_id = None
        while True:
            task_id = conn.scalar(statement)
            if task_id is not None:
                if restore_audit is not None:
                    details = [f"overwrite dest_volume_id={dest_volume_id}"] if dest_volume_id else []
                    if used_retry_task_id is not None:
                        details.append(f"confirmed_retry_task_id={used_retry_task_id}")
                    conn.execute(audit_logs.insert().values(
                        actor=created_by or "system", action="restore.queued", resource_type="task",
                        resource_id=str(task_id), details=" ".join(details) or None, **restore_audit,
                    ))
                return task_id, True
            existing = conn.execute(query).first()
            if existing:
                if existing.status in {"queued", "running"} or (
                    existing.stage == "unverified" and existing.id != confirmed_retry_task_id
                ):
                    return existing.id, False
                if existing.stage == "unverified":
                    used_retry_task_id = existing.id
                conn.execute(update(tasks).where(tasks.c.id == existing.id).values(idempotency_key=None))


def _owned_task(task_id, claim_token):
    return and_(tasks.c.id == task_id, tasks.c.status == "running", tasks.c.claim_token == claim_token)


def update_task(task_id, *, claim_token, **fields):
    with db_cursor() as conn:
        result = conn.execute(
            update(tasks).where(_owned_task(task_id, claim_token)).values(**fields, updated_at=func.now())
        )
        return result.rowcount == 1


def _task_query():
    source = clusters.alias("source_cluster")
    destination = clusters.alias("dest_cluster")
    return select(
        *(column for column in tasks.c if column.name != "claim_token"),
        source.c.name.label("source_cluster_name"),
        destination.c.name.label("dest_cluster_name"),
    ).outerjoin(source, source.c.id == tasks.c.source_cluster_id).outerjoin(destination, destination.c.id == tasks.c.dest_cluster_id)


def _public_task(row):
    task = dict(row)
    if task.get("error_detail") is not None:
        task["error_detail"] = redact_error(task["error_detail"])
    if task["status"] == "failed" and task.get("message") is not None:
        task["message"] = redact_error(task["message"])
    return task


def _escape_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_tasks(limit=100, offset=0, status=None, task_type=None, search=None):
    query = _task_query()
    if status:
        query = query.where(tasks.c.status == status)
    if task_type:
        query = query.where(tasks.c.task_type == task_type)
    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.where(or_(
            tasks.c.volume_name.ilike(pattern, escape="\\"),
            tasks.c.volume_id.ilike(pattern, escape="\\"),
            tasks.c.message.ilike(pattern, escape="\\"),
        ))
    with db_cursor() as conn:
        rows = conn.execute(query.order_by(tasks.c.id.desc()).limit(limit).offset(offset)).mappings()
        return [_public_task(row) for row in rows]


def count_tasks(status=None, task_type=None, search=None):
    query = select(func.count()).select_from(tasks)
    if status:
        query = query.where(tasks.c.status == status)
    if task_type:
        query = query.where(tasks.c.task_type == task_type)
    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.where(or_(
            tasks.c.volume_name.ilike(pattern, escape="\\"),
            tasks.c.volume_id.ilike(pattern, escape="\\"),
            tasks.c.message.ilike(pattern, escape="\\"),
        ))
    with db_cursor() as conn:
        return conn.execute(query).scalar_one()


def _task_search_clause(search):
    pattern = f"%{_escape_like(search)}%"
    return or_(
        tasks.c.volume_name.ilike(pattern, escape="\\"),
        tasks.c.volume_id.ilike(pattern, escape="\\"),
        tasks.c.dest_volume_name.ilike(pattern, escape="\\"),
        tasks.c.dest_volume_id.ilike(pattern, escape="\\"),
        tasks.c.message.ilike(pattern, escape="\\"),
    )


def _superseded_failed_backup_expr():
    """True for failed backups replaced by a newer succeeded backup of the same volume and cluster."""
    newer = tasks.alias("newer_backup")
    is_newer = case(
        (
            and_(newer.c.finished_at.is_not(None), tasks.c.finished_at.is_not(None)),
            or_(
                newer.c.finished_at > tasks.c.finished_at,
                and_(newer.c.finished_at == tasks.c.finished_at, newer.c.id > tasks.c.id),
            ),
        ),
        else_=(newer.c.id > tasks.c.id),
    )
    return and_(
        tasks.c.task_type == "backup",
        tasks.c.status == "failed",
        tasks.c.stage != "unverified",
        tasks.c.volume_id.is_not(None),
        tasks.c.source_cluster_id.is_not(None),
        exists(
            select(1).where(
                newer.c.task_type == "backup",
                newer.c.status == "succeeded",
                newer.c.volume_id == tasks.c.volume_id,
                newer.c.source_cluster_id == tasks.c.source_cluster_id,
                is_newer,
            )
        ),
    )


def task_tab_counts():
    superseded = _superseded_failed_backup_expr()
    attention_cond = and_(tasks.c.status == "failed", not_(superseded))
    progress_cond = tasks.c.status.in_(["queued", "running"])
    finished_cond = or_(tasks.c.status.in_(["succeeded", "cancelled"]), superseded)
    with db_cursor() as conn:
        row = conn.execute(
            select(
                func.coalesce(func.sum(case((attention_cond, 1), else_=0)), 0).label("attention"),
                func.coalesce(func.sum(case((progress_cond, 1), else_=0)), 0).label("in_progress"),
                func.coalesce(func.sum(case((finished_cond, 1), else_=0)), 0).label("finished"),
            )
        ).mappings().one()
        return {
            "attention": int(row["attention"]),
            "in_progress": int(row["in_progress"]),
            "finished": int(row["finished"]),
        }


def _apply_attention_filters(query, task_type=None, search=None, only_unverified=False):
    superseded = _superseded_failed_backup_expr()
    query = query.where(tasks.c.status == "failed", not_(superseded))
    if only_unverified:
        query = query.where(tasks.c.stage == "unverified")
    if task_type:
        query = query.where(tasks.c.task_type == task_type)
    if search:
        query = query.where(_task_search_clause(search))
    return query


def count_attention_tasks(task_type=None, search=None, only_unverified=False):
    query = _apply_attention_filters(
        select(func.count()).select_from(tasks),
        task_type=task_type,
        search=search,
        only_unverified=only_unverified,
    )
    with db_cursor() as conn:
        return conn.execute(query).scalar_one()


def list_attention_tasks(limit=20, offset=0, task_type=None, search=None, only_unverified=False):
    query = _apply_attention_filters(
        _task_query(),
        task_type=task_type,
        search=search,
        only_unverified=only_unverified,
    )
    order_priority = case((tasks.c.stage == "unverified", 0), else_=1)
    with db_cursor() as conn:
        rows = conn.execute(
            query.order_by(order_priority.asc(), tasks.c.id.desc()).limit(limit).offset(offset)
        ).mappings()
        return [_public_task(row) for row in rows]


def _apply_progress_filters(query, status=None, task_type=None, search=None):
    query = query.where(tasks.c.status.in_(["queued", "running"]))
    if status in {"queued", "running"}:
        query = query.where(tasks.c.status == status)
    if task_type:
        query = query.where(tasks.c.task_type == task_type)
    if search:
        query = query.where(_task_search_clause(search))
    return query


def count_in_progress_tasks(status=None, task_type=None, search=None):
    query = _apply_progress_filters(
        select(func.count()).select_from(tasks),
        status=status,
        task_type=task_type,
        search=search,
    )
    with db_cursor() as conn:
        return conn.execute(query).scalar_one()


def list_in_progress_tasks(limit=20, offset=0, status=None, task_type=None, search=None):
    query = _apply_progress_filters(
        _task_query(),
        status=status,
        task_type=task_type,
        search=search,
    )
    order_priority = case((tasks.c.status == "running", 0), else_=1)
    with db_cursor() as conn:
        rows = conn.execute(
            query.order_by(order_priority.asc(), tasks.c.id.desc()).limit(limit).offset(offset)
        ).mappings()
        return [_public_task(row) for row in rows]


def _apply_finished_filters(query, task_type=None, result=None, search=None):
    superseded = _superseded_failed_backup_expr()
    query = query.where(or_(tasks.c.status.in_(["succeeded", "cancelled"]), superseded))
    if result in {"succeeded", "cancelled"}:
        query = query.where(tasks.c.status == result)
    elif result == "failed":
        query = query.where(superseded)
    if task_type:
        query = query.where(tasks.c.task_type == task_type)
    if search:
        query = query.where(_task_search_clause(search))
    return query


def count_finished_tasks(task_type=None, result=None, search=None):
    query = _apply_finished_filters(
        select(func.count()).select_from(tasks),
        task_type=task_type,
        result=result,
        search=search,
    )
    with db_cursor() as conn:
        return conn.execute(query).scalar_one()


def list_finished_tasks(limit=20, offset=0, task_type=None, result=None, search=None):
    superseded = _superseded_failed_backup_expr()
    query = _apply_finished_filters(
        _task_query().add_columns(superseded.label("superseded_failed")),
        task_type=task_type,
        result=result,
        search=search,
    )
    with db_cursor() as conn:
        rows = conn.execute(
            query.order_by(func.coalesce(tasks.c.finished_at, tasks.c.updated_at).desc(), tasks.c.id.desc())
            .limit(limit)
            .offset(offset)
        ).mappings()
        return [_public_task(row) for row in rows]


def _utc_date_range_filter(conn, ts_expr, start_date, end_date):
    """Build a dialect-safe inclusive UTC date range filter."""
    if conn.dialect.name == "sqlite":
        return and_(
            func.date(ts_expr) >= start_date.isoformat(),
            func.date(ts_expr) <= end_date.isoformat(),
        )
    start_dt = datetime(start_date.year, start_date.month, start_date.day)
    if end_date >= date.max:
        return ts_expr >= start_dt
    end_dt = datetime(end_date.year, end_date.month, end_date.day) + timedelta(days=1)
    return and_(ts_expr >= start_dt, ts_expr < end_dt)


def _normalize_utc_date(value):
    if value is None:
        return None
    if hasattr(value, "year") and hasattr(value, "month") and hasattr(value, "day"):
        return value.date() if isinstance(value, datetime) else value
    raw = str(value).strip()
    if len(raw) < 10:
        return None
    try:
        return datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except (ValueError, OverflowError):
        return None


def _month_bounds(year, month):
    start_date = date(year, month, 1)
    if month == 12:
        return start_date, date(year, 12, 31)
    return start_date, date(year, month + 1, 1) - timedelta(days=1)


def _recovery_points_filters(query, search=None, cluster_id=None, utc_date=None, dialect_name=None):
    query = query.where(
        tasks.c.task_type == "backup",
        tasks.c.status == "succeeded",
        tasks.c.source_backup_id.is_not(None),
        tasks.c.source_backup_id != "",
        ~_retention_started(),
    )
    if cluster_id:
        query = query.where(tasks.c.source_cluster_id == cluster_id)
    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.where(or_(
            tasks.c.volume_name.ilike(pattern, escape="\\"),
            tasks.c.volume_id.ilike(pattern, escape="\\"),
            tasks.c.source_backup_id.ilike(pattern, escape="\\"),
        ))
    parsed_date = _normalize_utc_date(utc_date)
    if parsed_date is not None:
        ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at)
        if dialect_name == "sqlite":
            query = query.where(func.date(ts_expr) == parsed_date.isoformat())
        else:
            start_dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day)
            if parsed_date >= date.max:
                query = query.where(ts_expr >= start_dt)
            else:
                query = query.where(and_(ts_expr >= start_dt, ts_expr < start_dt + timedelta(days=1)))
    return query


def _retention_started():
    return exists(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == tasks.c.source_cluster_id,
        retention_deletions.c.backup_id == tasks.c.source_backup_id,
    ))


def _backup_catalog_filters(
    query,
    *,
    conn,
    cluster_id=None,
    search=None,
    backup_type=None,
    task_status=None,
    date_from=None,
    date_to=None,
):
    query = query.where(tasks.c.task_type == "backup")
    if cluster_id:
        query = query.where(tasks.c.source_cluster_id == cluster_id)
    if search:
        pattern = f"%{_escape_like(search)}%"
        query = query.where(or_(
            tasks.c.volume_name.ilike(pattern, escape="\\"),
            tasks.c.volume_id.ilike(pattern, escape="\\"),
            tasks.c.source_backup_id.ilike(pattern, escape="\\"),
        ))
    if backup_type == "incremental":
        query = query.where(or_(
            tasks.c.is_incremental.is_(True),
            and_(tasks.c.is_incremental.is_(None), tasks.c.backup_mode == "incremental"),
        ))
    elif backup_type == "full":
        query = query.where(or_(
            tasks.c.is_incremental.is_(False),
            and_(tasks.c.is_incremental.is_(None), tasks.c.backup_mode != "incremental"),
        ))
    if task_status == "creating":
        query = query.where(tasks.c.status.in_(["queued", "running"]))
    elif task_status == "failed":
        query = query.where(tasks.c.status == "failed", tasks.c.stage != "unverified")
    elif task_status == "unverified":
        query = query.where(tasks.c.status == "failed", tasks.c.stage == "unverified")
    elif task_status in {"available", "not_checked"}:
        query = query.where(
            tasks.c.status == "succeeded",
            tasks.c.source_backup_id.is_not(None),
            tasks.c.source_backup_id != "",
            ~_retention_started(),
        )
    elif task_status == "cancelled":
        query = query.where(tasks.c.status == "cancelled")

    start_date = _normalize_utc_date(date_from)
    end_date = _normalize_utc_date(date_to)
    if start_date is not None or end_date is not None:
        query = query.where(
            _utc_date_range_filter(
                conn,
                tasks.c.created_at,
                start_date if start_date is not None else date.min,
                end_date if end_date is not None else date.max,
            )
        )
    return query


def _deletion_status_label(state, origin, *, detail=False):
    is_manual = origin == "manual"
    if state == "deleted":
        return "Deleted manually" if is_manual else "Deleted by retention"
    if state == "deleting":
        return "Pending manual deletion" if is_manual else "Deletion attempted"
    if state == "pending_delete":
        if is_manual:
            return "Pending manual deletion"
        return "Pending retention delete" if detail else "Pending deletion"
    return None


def _canonical_backup_uuid(raw):
    if not isinstance(raw, str):
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        from uuid import UUID
        return str(UUID(stripped))
    except (ValueError, TypeError, AttributeError):
        return None


def _enrich_catalog_row(row):
    item = _public_task(row)
    if item.get("is_incremental") is None:
        is_inc = (item.get("backup_mode") or "").lower() == "incremental"
    else:
        is_inc = bool(item["is_incremental"])
    item["is_incremental_display"] = is_inc
    item["type_label"] = "Incremental" if is_inc else "Full"
    item["child_count"] = int(item.get("child_count") or 0)
    item["has_active_restore"] = bool(item.get("has_active_restore"))
    if item.get("retention_deleted_at") is not None:
        item["retention_state"] = "deleted"
    elif item.get("retention_attempted_at") is not None:
        item["retention_state"] = "deleting"
    elif item.get("retention_requested_at") is not None:
        item["retention_state"] = "pending_delete"
    else:
        item["retention_state"] = None
    item["retention_origin"] = row.get("retention_origin") if item["retention_state"] else None
    item["retention_actor"] = row.get("retention_actor") if item["retention_state"] else None
    item["deletion_label"] = _deletion_status_label(item["retention_state"], item["retention_origin"], detail=False)
    item["deletion_detail_label"] = _deletion_status_label(item["retention_state"], item["retention_origin"], detail=True)
    item["origin_label"] = (
        f"Policy: {item['schedule_name']}"
        if item.get("schedule_name")
        else ("Scheduled" if item.get("schedule_id") else "Manual")
    )
    item["can_remove_history"] = (
        item.get("status") not in ("queued", "running")
        and not (item.get("task_type") == "backup" and item.get("status") == "succeeded")
    )
    # Initial DB-recorded status (overlaid asynchronously by /api/backups/live-status)
    status = item.get("status")
    stage = item.get("stage")
    if item["retention_state"] == "deleted":
        item["db_status"] = "deleted"
        item["db_status_label"] = item["deletion_label"]
        item["db_status_tone"] = "muted"
    elif item["retention_state"] in ("deleting", "pending_delete"):
        item["db_status"] = item["retention_state"]
        item["db_status_label"] = item["deletion_label"]
        item["db_status_tone"] = "wait"
    elif status in ("queued", "running"):
        item["db_status"] = "creating"
        item["db_status_label"] = "Queued" if status == "queued" else "Creating"
        item["db_status_tone"] = "info"
    elif status == "failed" and stage == "unverified":
        item["db_status"] = "unverified"
        item["db_status_label"] = "Result unknown"
        item["db_status_tone"] = "wait"
    elif status == "failed":
        item["db_status"] = "failed"
        item["db_status_label"] = "Failed"
        item["db_status_tone"] = "bad"
    elif status == "cancelled":
        item["db_status"] = "cancelled"
        item["db_status_label"] = "Cancelled"
        item["db_status_tone"] = "muted"
    elif status == "succeeded" and item.get("source_backup_id"):
        item["db_status"] = "recorded"
        item["db_status_label"] = "Recorded"
        item["db_status_tone"] = "ok"
    else:
        item["db_status"] = "recorded"
        item["db_status_label"] = (status or "unknown").title()
        item["db_status_tone"] = "muted"
    return item


def _backup_catalog_base_select():
    source = clusters.alias("source_cluster")
    child = tasks.alias("child_inc")
    child_rd = retention_deletions.alias("child_rd")
    parent = tasks.alias("parent_bk")
    active_restore = tasks.alias("active_restore")
    rd = retention_deletions.alias("rd")
    sched = backup_schedules.alias("sched")
    rp = retention_policies.alias("rp")

    child_active_clause = and_(
        child.c.task_type == "backup",
        child.c.source_cluster_id == tasks.c.source_cluster_id,
        child.c.parent_backup_id == tasks.c.source_backup_id,
        tasks.c.source_backup_id.is_not(None),
        tasks.c.source_backup_id != "",
        or_(
            child.c.status.in_(["queued", "running", "succeeded"]),
            and_(child.c.status == "failed", child.c.stage == "unverified"),
        ),
        ~exists(
            select(1).where(
                child_rd.c.cluster_id == child.c.source_cluster_id,
                child_rd.c.backup_id == child.c.source_backup_id,
                child_rd.c.deleted_at.is_not(None),
            )
        ),
    )
    child_count_subq = (
        select(func.count())
        .select_from(child)
        .where(child_active_clause)
        .correlate(tasks)
        .scalar_subquery()
    )
    parent_task_id_subq = (
        select(parent.c.id)
        .select_from(parent)
        .where(
            parent.c.task_type == "backup",
            parent.c.source_cluster_id == tasks.c.source_cluster_id,
            parent.c.source_backup_id == tasks.c.parent_backup_id,
            tasks.c.parent_backup_id.is_not(None),
            tasks.c.parent_backup_id != "",
        )
        .correlate(tasks)
        .order_by(parent.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    has_active_restore_expr = exists(
        select(1).where(
            active_restore.c.task_type == "restore",
            active_restore.c.source_cluster_id == tasks.c.source_cluster_id,
            active_restore.c.source_backup_id == tasks.c.source_backup_id,
            tasks.c.source_backup_id.is_not(None),
            tasks.c.source_backup_id != "",
            or_(
                active_restore.c.status.in_(["queued", "running"]),
                and_(
                    active_restore.c.status == "failed",
                    active_restore.c.stage == "unverified",
                    active_restore.c.idempotency_key.is_not(None),
                ),
            ),
        )
    )
    return (
        select(
            tasks,
            source.c.name.label("source_cluster_name"),
            sched.c.name.label("schedule_name"),
            sched.c.retention_policy_id.label("retention_policy_id"),
            rp.c.name.label("retention_policy_name"),
            rd.c.requested_at.label("retention_requested_at"),
            rd.c.attempted_at.label("retention_attempted_at"),
            rd.c.deleted_at.label("retention_deleted_at"),
            rd.c.origin.label("retention_origin"),
            rd.c.actor.label("retention_actor"),
            child_count_subq.label("child_count"),
            parent_task_id_subq.label("parent_task_id"),
            has_active_restore_expr.label("has_active_restore"),
        )
        .select_from(
            tasks
            .outerjoin(source, source.c.id == tasks.c.source_cluster_id)
            .outerjoin(sched, sched.c.id == tasks.c.schedule_id)
            .outerjoin(rp, rp.c.id == sched.c.retention_policy_id)
            .outerjoin(
                rd,
                and_(
                    rd.c.cluster_id == tasks.c.source_cluster_id,
                    rd.c.backup_id == tasks.c.source_backup_id,
                ),
            )
        )
    )


def count_backup_catalog(
    cluster_id=None,
    search=None,
    backup_type=None,
    task_status=None,
    date_from=None,
    date_to=None,
):
    with db_cursor() as conn:
        query = _backup_catalog_filters(
            select(func.count()).select_from(tasks),
            conn=conn,
            cluster_id=cluster_id,
            search=search,
            backup_type=backup_type,
            task_status=task_status,
            date_from=date_from,
            date_to=date_to,
        )
        return int(conn.execute(query).scalar_one())


def list_backup_catalog(
    limit=20,
    offset=0,
    cluster_id=None,
    search=None,
    backup_type=None,
    task_status=None,
    date_from=None,
    date_to=None,
):
    with db_cursor() as conn:
        query = _backup_catalog_filters(
            _backup_catalog_base_select(),
            conn=conn,
            cluster_id=cluster_id,
            search=search,
            backup_type=backup_type,
            task_status=task_status,
            date_from=date_from,
            date_to=date_to,
        )
        rows = conn.execute(
            query.order_by(tasks.c.created_at.desc(), tasks.c.id.desc()).limit(limit).offset(offset)
        ).mappings()
        return [_enrich_catalog_row(row) for row in rows]


_MAX_PG_INT32 = 2_147_483_647


def get_backup_catalog_detail(task_id):
    if isinstance(task_id, bool) or not isinstance(task_id, int) or not (1 <= task_id <= _MAX_PG_INT32):
        return None
    ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at, tasks.c.created_at)
    child_rd = retention_deletions.alias("child_rd")
    with db_cursor() as conn:
        row = conn.execute(
            _backup_catalog_base_select()
            .where(tasks.c.task_type == "backup", tasks.c.id == task_id)
        ).mappings().first()
        if not row:
            return None
        item = _enrich_catalog_row(row)

        children = []
        if item.get("source_backup_id") and item.get("source_cluster_id"):
            child_rows = conn.execute(
                select(
                    tasks.c.id,
                    tasks.c.source_backup_id,
                    tasks.c.volume_name,
                    tasks.c.status,
                    tasks.c.stage,
                    tasks.c.finished_at,
                    tasks.c.updated_at,
                    tasks.c.created_at,
                )
                .where(
                    tasks.c.task_type == "backup",
                    tasks.c.source_cluster_id == item["source_cluster_id"],
                    tasks.c.parent_backup_id == item["source_backup_id"],
                    or_(
                        tasks.c.status.in_(["queued", "running", "succeeded"]),
                        and_(tasks.c.status == "failed", tasks.c.stage == "unverified"),
                    ),
                    ~exists(
                        select(1).where(
                            child_rd.c.cluster_id == tasks.c.source_cluster_id,
                            child_rd.c.backup_id == tasks.c.source_backup_id,
                            child_rd.c.deleted_at.is_not(None),
                        )
                    ),
                )
                .order_by(ts_expr.asc(), tasks.c.id.asc())
            ).mappings()
            children = [dict(c) for c in child_rows]
        item["child_backups"] = children

        canonical_uuid = _canonical_backup_uuid(item.get("source_backup_id"))
        item["canonical_backup_id"] = canonical_uuid
        item["has_valid_uuid"] = canonical_uuid is not None
        item["backup_is_verified"] = (
            item.get("status") == "succeeded" and item.get("stage") != "unverified"
        )

        # Match app/services/backup_deletion.py: any local child task referencing this parent
        # without a confirmed deleted marker (including failed/cancelled tasks with or without
        # a source_backup_id) still blocks manual deletion.
        idless_child_tasks = []
        blocking_child_tasks = []
        if item.get("source_backup_id") and item.get("source_cluster_id"):
            parent_norm = canonical_uuid or item["source_backup_id"].strip().lower()
            confirmed_rows = conn.execute(
                select(retention_deletions.c.backup_id)
                .where(
                    retention_deletions.c.cluster_id == item["source_cluster_id"],
                    retention_deletions.c.deleted_at.is_not(None),
                )
            ).scalars().all()
            confirmed_norms = {
                (_canonical_backup_uuid(mid) or (mid or "").strip().lower())
                for mid in confirmed_rows
                if mid
            }
            all_child_rows = conn.execute(
                select(
                    tasks.c.id,
                    tasks.c.parent_backup_id,
                    tasks.c.source_backup_id,
                    tasks.c.status,
                    tasks.c.stage,
                )
                .where(
                    tasks.c.task_type == "backup",
                    tasks.c.source_cluster_id == item["source_cluster_id"],
                    tasks.c.parent_backup_id.is_not(None),
                    tasks.c.parent_backup_id != "",
                )
                .order_by(tasks.c.id.asc())
            ).mappings().all()
            for crow in all_child_rows:
                cp = _canonical_backup_uuid(crow["parent_backup_id"]) or (crow["parent_backup_id"] or "").strip().lower()
                if cp != parent_norm:
                    continue
                raw_cid = crow["source_backup_id"]
                child_norm = (
                    (_canonical_backup_uuid(raw_cid) or raw_cid.strip().lower())
                    if isinstance(raw_cid, str) and raw_cid.strip()
                    else ""
                )
                if not child_norm:
                    idless_child_tasks.append({
                        "id": crow["id"],
                        "status": crow["status"],
                        "stage": crow["stage"],
                    })
                elif child_norm not in confirmed_norms and (
                    crow["status"] not in ("queued", "running", "succeeded")
                    and not (crow["status"] == "failed" and crow["stage"] == "unverified")
                ):
                    blocking_child_tasks.append({
                        "id": crow["id"],
                        "backup_id": child_norm,
                        "status": crow["status"],
                        "stage": crow["stage"],
                    })
        item["idless_child_tasks"] = idless_child_tasks
        item["blocking_child_tasks"] = blocking_child_tasks

        is_last_copy = False
        if (
            item["backup_is_verified"]
            and item.get("source_backup_id")
            and item.get("source_cluster_id")
            and item.get("volume_id")
        ):
            target_norm = canonical_uuid or item["source_backup_id"].strip().lower()
            marker_rows = conn.execute(
                select(retention_deletions.c.backup_id)
                .where(retention_deletions.c.cluster_id == item["source_cluster_id"])
            ).scalars().all()
            started_norms = {
                (_canonical_backup_uuid(mid) or (mid or "").strip().lower())
                for mid in marker_rows
                if mid
            }
            sibling_rows = conn.execute(
                select(tasks.c.source_backup_id)
                .where(
                    tasks.c.task_type == "backup",
                    tasks.c.status == "succeeded",
                    tasks.c.stage != "unverified",
                    tasks.c.source_cluster_id == item["source_cluster_id"],
                    tasks.c.volume_id == item["volume_id"],
                    tasks.c.source_backup_id.is_not(None),
                    tasks.c.source_backup_id != "",
                )
            ).scalars().all()
            other_surviving = {
                (_canonical_backup_uuid(bid) or bid.strip().lower())
                for bid in sibling_rows
                if bid
            } - {target_norm} - started_norms
            is_last_copy = len(other_surviving) == 0
        item["is_last_copy"] = is_last_copy

        is_policy_protected = False
        cluster_is_busy = False
        other_cluster_pending_deletion = False
        if item.get("source_cluster_id") is not None:
            cid = item["source_cluster_id"]
            volume_id = item.get("volume_id")
            sched_clauses = []
            if item.get("schedule_id") is not None:
                sched_clauses.append(backup_schedules.c.id == item["schedule_id"])
            if volume_id:
                sched_clauses.append(and_(
                    backup_schedules.c.cluster_id == cid,
                    backup_schedules.c.volume_id == volume_id,
                ))
            if sched_clauses:
                is_policy_protected = conn.scalar(
                    select(backup_schedules.c.id).where(
                        or_(*sched_clauses),
                        or_(
                            backup_schedules.c.enabled.is_(True),
                            backup_schedules.c.retention_policy_id.is_not(None),
                        ),
                    ).limit(1)
                ) is not None

            cluster_is_busy = conn.scalar(
                select(tasks.c.id).where(
                    or_(tasks.c.source_cluster_id == cid, tasks.c.dest_cluster_id == cid),
                    or_(tasks.c.status.in_(("queued", "running")), tasks.c.stage == "unverified"),
                ).limit(1)
            ) is not None

            pending_rows = conn.execute(
                select(retention_deletions.c.backup_id).where(
                    retention_deletions.c.cluster_id == cid,
                    retention_deletions.c.deleted_at.is_(None),
                )
            ).scalars().all()
            target_norm = canonical_uuid or (item.get("source_backup_id") or "").strip().lower()
            other_cluster_pending_deletion = any(
                (_canonical_backup_uuid(mid) or (mid or "").strip().lower()) != target_norm
                for mid in pending_rows
            )

        item["is_policy_protected"] = is_policy_protected
        item["cluster_busy"] = cluster_is_busy
        item["other_cluster_pending_deletion"] = other_cluster_pending_deletion
        return item


def list_backup_catalog_by_ids(task_ids):
    """Resolve backup task IDs to authoritative (cluster_id, backup_id) records for live checks."""
    unique_ids = []
    seen = set()
    for raw in task_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or not (1 <= raw <= _MAX_PG_INT32):
            continue
        if raw not in seen:
            seen.add(raw)
            unique_ids.append(raw)
        if len(unique_ids) >= 100:
            break
    if not unique_ids:
        return []
    source = clusters.alias("source_cluster")
    rd = retention_deletions.alias("rd")
    with db_cursor() as conn:
        rows = conn.execute(
            select(
                tasks.c.id,
                tasks.c.source_cluster_id,
                tasks.c.source_backup_id,
                tasks.c.status,
                tasks.c.stage,
                source.c.name.label("source_cluster_name"),
                rd.c.requested_at.label("deletion_requested_at"),
                rd.c.attempted_at.label("deletion_attempted_at"),
                rd.c.deleted_at.label("deletion_deleted_at"),
                rd.c.origin.label("deletion_origin"),
            )
            .select_from(
                tasks
                .outerjoin(source, source.c.id == tasks.c.source_cluster_id)
                .outerjoin(
                    rd,
                    and_(
                        rd.c.cluster_id == tasks.c.source_cluster_id,
                        rd.c.backup_id == tasks.c.source_backup_id,
                    ),
                )
            )
            .where(tasks.c.task_type == "backup", tasks.c.id.in_(unique_ids))
        ).mappings()
        return [dict(r) for r in rows]


def count_recovery_points(search=None, cluster_id=None, utc_date=None):
    source = clusters.alias("source_cluster")
    with db_cursor() as conn:
        query = select(func.count()).select_from(
            tasks.join(source, source.c.id == tasks.c.source_cluster_id)
        )
        query = _recovery_points_filters(
            query,
            search=search,
            cluster_id=cluster_id,
            utc_date=utc_date,
            dialect_name=conn.dialect.name,
        )
        return conn.execute(query).scalar_one()


def list_recovery_points(limit=10, offset=0, search=None, cluster_id=None, utc_date=None):
    source = clusters.alias("source_cluster")
    ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at)
    with db_cursor() as conn:
        query = select(
            tasks,
            source.c.name.label("source_cluster_name"),
        ).select_from(
            tasks.join(source, source.c.id == tasks.c.source_cluster_id)
        )
        query = _recovery_points_filters(
            query,
            search=search,
            cluster_id=cluster_id,
            utc_date=utc_date,
            dialect_name=conn.dialect.name,
        )
        rows = conn.execute(query.order_by(ts_expr.desc(), tasks.c.id.desc()).limit(limit).offset(offset)).mappings()
        return [_public_task(row) for row in rows]


def list_recovery_points_for_volume(cluster_id, volume_id, limit=3):
    """Return latest succeeded recovery points matching exact cluster_id and volume_id."""
    if not cluster_id or not volume_id:
        return []
    source = clusters.alias("source_cluster")
    ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at)
    query = (
        select(
            tasks,
            source.c.name.label("source_cluster_name"),
        )
        .select_from(tasks.join(source, source.c.id == tasks.c.source_cluster_id))
        .where(
            tasks.c.task_type == "backup",
            tasks.c.status == "succeeded",
            tasks.c.source_cluster_id == cluster_id,
            tasks.c.volume_id == volume_id,
            tasks.c.source_backup_id.is_not(None),
            tasks.c.source_backup_id != "",
            ~_retention_started(),
        )
        .order_by(ts_expr.desc(), tasks.c.id.desc())
        .limit(limit)
    )
    with db_cursor() as conn:
        rows = conn.execute(query).mappings()
        return [_public_task(row) for row in rows]


def daily_backup_counts(days=30, now=None):
    """Return daily succeeded backup counts in UTC for the last `days` days (oldest first)."""
    days = max(1, int(days))
    if now is None:
        end_date = datetime.now(timezone.utc).date()
    elif isinstance(now, datetime):
        ref = now.astimezone(timezone.utc) if now.tzinfo is not None else now
        end_date = ref.date()
    else:
        end_date = now
    start_date = end_date - timedelta(days=days - 1)
    ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at)
    day_expr = func.date(ts_expr)
    counts_by_day = {}
    with db_cursor() as conn:
        query = (
            select(day_expr.label("day"), func.count().label("cnt"))
            .select_from(tasks)
            .where(
                tasks.c.task_type == "backup",
                tasks.c.status == "succeeded",
                _utc_date_range_filter(conn, ts_expr, start_date, end_date),
            )
            .group_by(day_expr)
        )
        for row in conn.execute(query).mappings():
            parsed = _normalize_utc_date(row["day"])
            if parsed is not None and start_date <= parsed <= end_date:
                counts_by_day[parsed] = int(row["cnt"])
    result = []
    for offset in range(days):
        day = start_date + timedelta(days=offset)
        result.append({
            "date": day.isoformat(),
            "label": day.strftime("%d %b %Y"),
            "short_label": day.strftime("%d %b"),
            "day_num": str(day.day),
            "count": counts_by_day.get(day, 0),
        })
    return result


def monthly_recovery_point_counts(year, month, search=None, cluster_id=None):
    """Return {YYYY-MM-DD: count} of succeeded recovery points per UTC day in a month."""
    start_date, end_date = _month_bounds(year, month)
    source = clusters.alias("source_cluster")
    ts_expr = func.coalesce(tasks.c.finished_at, tasks.c.updated_at)
    day_expr = func.date(ts_expr)
    counts = {}
    with db_cursor() as conn:
        base_query = select(day_expr.label("day"), func.count().label("cnt")).select_from(
            tasks.join(source, source.c.id == tasks.c.source_cluster_id)
        )
        query = _recovery_points_filters(
            base_query,
            search=search,
            cluster_id=cluster_id,
            dialect_name=conn.dialect.name,
        ).where(
            _utc_date_range_filter(conn, ts_expr, start_date, end_date)
        ).group_by(day_expr)
        for row in conn.execute(query).mappings():
            parsed = _normalize_utc_date(row["day"])
            if parsed is not None and start_date <= parsed <= end_date:
                counts[parsed.isoformat()] = int(row["cnt"])
    return counts


def backup_stats_for_volumes(cluster_id, volume_ids):
    """Return recovery-point count and latest succeeded backup metadata keyed by volume_id."""
    if not cluster_id or not volume_ids:
        return {}
    unique_ids = list(dict.fromkeys(vid for vid in volume_ids if isinstance(vid, str) and vid))
    if not unique_ids:
        return {}
    stats = {}
    chunk_size = 500
    with db_cursor() as conn:
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start : start + chunk_size]
            query = (
                select(
                    tasks.c.id,
                    tasks.c.volume_id,
                    tasks.c.source_backup_id,
                    tasks.c.is_incremental,
                    tasks.c.backup_mode,
                    tasks.c.finished_at,
                    tasks.c.updated_at,
                )
                .where(
                    tasks.c.task_type == "backup",
                    tasks.c.status == "succeeded",
                    tasks.c.source_cluster_id == cluster_id,
                    tasks.c.volume_id.in_(chunk),
                    tasks.c.source_backup_id.is_not(None),
                    tasks.c.source_backup_id != "",
                    ~_retention_started(),
                )
                .order_by(func.coalesce(tasks.c.finished_at, tasks.c.updated_at).desc(), tasks.c.id.desc())
            )
            for row in conn.execute(query).mappings():
                vid = row["volume_id"]
                if vid not in stats:
                    stats[vid] = {
                        "count": 1,
                        "last_succeeded_at": row["finished_at"] or row["updated_at"],
                        "last_backup_id": row["source_backup_id"],
                        "last_task_id": row["id"],
                        "is_incremental": row["is_incremental"],
                        "backup_mode": row["backup_mode"],
                    }
                else:
                    stats[vid]["count"] += 1
    return stats


def related_restore_incident_for_volume(cluster_id, volume_id):
    """Return the highest-priority active or attention restore task for a volume, if any."""
    if not volume_id:
        return None
    vol_match = or_(
        and_(tasks.c.volume_id == volume_id, tasks.c.source_cluster_id == cluster_id) if cluster_id else (tasks.c.volume_id == volume_id),
        and_(tasks.c.dest_volume_id == volume_id, tasks.c.dest_cluster_id == cluster_id) if cluster_id else (tasks.c.dest_volume_id == volume_id),
    )
    priority = case(
        (and_(tasks.c.status == "failed", tasks.c.stage == "unverified"), 0),
        (tasks.c.status == "running", 1),
        (tasks.c.status == "queued", 2),
        else_=3,
    )
    query = (
        _task_query()
        .where(
            tasks.c.task_type == "restore",
            or_(
                tasks.c.status.in_(["queued", "running"]),
                tasks.c.status == "failed",
            ),
            vol_match,
        )
        .order_by(priority.asc(), func.coalesce(tasks.c.finished_at, tasks.c.updated_at).desc(), tasks.c.id.desc())
        .limit(1)
    )
    with db_cursor() as conn:
        row = conn.execute(query).mappings().first()
        return _public_task(row) if row else None


def latest_backups_for_volumes(cluster_id, volume_ids):
    """Return the latest succeeded backup task metadata keyed by volume_id."""
    if not cluster_id or not volume_ids:
        return {}
    unique_ids = list(dict.fromkeys(vid for vid in volume_ids if isinstance(vid, str) and vid))
    if not unique_ids:
        return {}
    latest = {}
    chunk_size = 500
    with db_cursor() as conn:
        for start in range(0, len(unique_ids), chunk_size):
            chunk = unique_ids[start : start + chunk_size]
            query = (
                select(
                    tasks.c.id,
                    tasks.c.volume_id,
                    tasks.c.source_backup_id,
                    tasks.c.is_incremental,
                    tasks.c.backup_mode,
                    tasks.c.finished_at,
                    tasks.c.updated_at,
                )
                .where(
                    tasks.c.task_type == "backup",
                    tasks.c.status == "succeeded",
                    tasks.c.source_cluster_id == cluster_id,
                    tasks.c.volume_id.in_(chunk),
                    ~_retention_started(),
                )
                .order_by(func.coalesce(tasks.c.finished_at, tasks.c.updated_at).desc(), tasks.c.id.desc())
            )
            for row in conn.execute(query).mappings():
                vid = row["volume_id"]
                if vid not in latest:
                    latest[vid] = dict(row)
    return latest


def dashboard_stats():
    with db_cursor() as conn:
        cluster_count = conn.execute(select(func.count()).select_from(clusters)).scalar_one()
        status_rows = conn.execute(select(tasks.c.status, func.count()).group_by(tasks.c.status)).all()
        last_restore = conn.execute(
            select(tasks).where(tasks.c.task_type == "restore").order_by(tasks.c.id.desc()).limit(1)
        ).mappings().first()
        return {
            "clusters": cluster_count,
            "statuses": dict(status_rows),
            "last_restore": _public_task(last_restore) if last_restore else None,
        }


def get_task(task_id):
    with db_cursor() as conn:
        row = conn.execute(_task_query().where(tasks.c.id == task_id)).mappings().first()
        return _public_task(row) if row else None


def delete_task(task_id):
    """Keep history required for recovery points or outstanding restore confirmations."""
    with db_cursor() as conn:
        result = conn.execute(
            tasks.delete().where(
                tasks.c.id == task_id,
                tasks.c.status.notin_(["queued", "running"]),
                ~((tasks.c.task_type == "backup") & (tasks.c.status == "succeeded")),
                ~(and_(
                    tasks.c.task_type == "restore",
                    tasks.c.status == "failed",
                    tasks.c.stage == "unverified",
                    tasks.c.idempotency_key.is_not(None),
                )),
            )
        )
        return result.rowcount == 1


def cancel_task(task_id):
    with db_cursor() as conn:
        result = conn.execute(
            update(tasks)
            .where(
                tasks.c.id == task_id,
                tasks.c.status == "queued",
                tasks.c.restore_requested_at.is_(None),
                tasks.c.restore_submission_started.is_(False),
            )
            .values(
                status="cancelled", stage="cancelled", message="Cancelled by operator",
                finished_at=text("CURRENT_TIMESTAMP"), updated_at=text("CURRENT_TIMESTAMP"),
            )
        )
        return result.rowcount == 1


def _ready_task(task_type, recover=False):
    ready = and_(tasks.c.status == "queued", tasks.c.available_at <= func.now())
    if recover:
        ready = or_(ready, tasks.c.status == "running")
    if task_type == "restore":
        return and_(ready, tasks.c.task_type == "restore")
    if task_type == "backup":
        return and_(ready, tasks.c.task_type != "restore")
    return ready


def _claim_task(conn, condition):
    return conn.execute(
        update(tasks).where(condition).values(
            status="running",
            stage=case((tasks.c.restore_requested_at.is_not(None), "waiting_restore"), else_="running"),
            attempts=tasks.c.attempts + 1,
            claim_token=uuid4().hex,
            started_at=func.coalesce(tasks.c.started_at, func.now()),
            updated_at=func.now(),
        ).returning(tasks)
    ).mappings().first()


def claim_next_task(task_type=None):
    with db_cursor() as conn:
        if conn.dialect.name != "sqlite":
            raise RuntimeError("Use worker_claim for PostgreSQL tasks")
        ready = _ready_task(task_type)
        next_id = select(tasks.c.id).where(ready).order_by(tasks.c.id).limit(1).scalar_subquery()
        row = _claim_task(conn, and_(tasks.c.id == next_id, ready))
        return dict(row) if row else None


@contextmanager
def worker_claim(task_type):
    if _engine().dialect.name == "sqlite":
        yield claim_next_task(task_type)
        return

    # The session lock survives the claim commit, but releases on disconnect.
    # All worker writes also check the claim token in case another session takes over.
    with _engine().connect() as conn:
        try:
            with conn.begin():
                ready = _ready_task(task_type, recover=True)
                candidates = conn.scalars(select(tasks.c.id).where(ready).order_by(tasks.c.id)).all()
                row = None
                for task_id in candidates:
                    if not conn.scalar(select(func.pg_try_advisory_lock(TASK_LOCK_NAMESPACE, task_id))):
                        continue
                    unlocked_row = (
                        select(tasks.c.id).where(tasks.c.id == task_id, ready)
                        .with_for_update(skip_locked=True).scalar_subquery()
                    )
                    row = _claim_task(conn, tasks.c.id == unlocked_row)
                    if row:
                        break
                    conn.execute(select(func.pg_advisory_unlock(TASK_LOCK_NAMESPACE, task_id)))
            yield dict(row) if row else None
        finally:
            if not conn.invalidated:
                try:
                    conn.execute(select(func.pg_advisory_unlock_all()))
                    conn.commit()
                except Exception:
                    conn.invalidate()
                    raise


def _future_timestamp(conn, delay_seconds):
    if conn.dialect.name == "postgresql":
        return text(f"CURRENT_TIMESTAMP + INTERVAL '{int(delay_seconds)} seconds'")
    return text(f"datetime(CURRENT_TIMESTAMP, '+{int(delay_seconds)} seconds')")


def complete_task(task_id, audit_action, *, claim_token, actor=None, audit_details=None, **fields):
    with db_cursor() as conn:
        result = conn.execute(
            update(tasks)
            .where(_owned_task(task_id, claim_token))
            .values(
                **fields,
                status="succeeded",
                claim_token=None,
                stage="succeeded",
                error_code=None,
                error_detail=None,
                finished_at=text("CURRENT_TIMESTAMP"),
                updated_at=text("CURRENT_TIMESTAMP"),
            )
        )
        if result.rowcount != 1:
            return False
        conn.execute(audit_logs.insert().values(
            actor=actor or "system",
            action=audit_action,
            resource_type="task",
            resource_id=str(task_id),
            details=audit_details,
        ))
        return True


def fail_task(task_id, stage, message, *, claim_token, error_code=None, error_detail=None,
              audit_action="task.failed", actor=None):
    from app.services.failure_notifications import enqueue_failure

    message = redact_error(message)
    error_detail = redact_error(error_detail)
    finished_at = datetime.now(timezone.utc).replace(tzinfo=None)
    with db_cursor() as conn:
        result = conn.execute(
            update(tasks)
            .where(_owned_task(task_id, claim_token))
            .values(
                status="failed",
                claim_token=None,
                stage=stage,
                message=message,
                error_code=error_code,
                error_detail=error_detail,
                finished_at=finished_at,
                updated_at=text("CURRENT_TIMESTAMP"),
            ).returning(tasks)
        ).mappings().first()
        if result is None:
            return False
        conn.execute(audit_logs.insert().values(
            actor=actor or "system",
            action=audit_action,
            resource_type="task",
            resource_id=str(task_id),
            details=message,
        ))
        enqueue_failure(conn, result)
        return True


def requeue_restore_monitoring(task_id, message, *, claim_token, delay_seconds=5):
    with db_cursor() as conn:
        result = conn.execute(
            update(tasks)
            .where(_owned_task(task_id, claim_token))
            .values(
                status="queued",
                claim_token=None,
                stage="queued",
                message=message,
                attempts=case((tasks.c.attempts > 0, tasks.c.attempts - 1), else_=0),
                available_at=_future_timestamp(conn, delay_seconds),
                updated_at=text("CURRENT_TIMESTAMP"),
            )
        )
        return result.rowcount == 1


def retry_task(task_id, message, *, claim_token, error_code=None, error_detail=None, delay_seconds=5):
    with db_cursor() as conn:
        conn.execute(
            update(tasks).where(_owned_task(task_id, claim_token)).values(
                status="queued", stage="queued", claim_token=None, message=message,
                error_code=error_code, error_detail=error_detail,
                available_at=_future_timestamp(conn, delay_seconds), updated_at=text("CURRENT_TIMESTAMP"),
            )
        )


def recover_interrupted_tasks():
    """SQLite supports one worker process and recovers its jobs at startup."""
    with db_cursor() as conn:
        if conn.dialect.name != "sqlite":
            return 0
        result = conn.execute(
            update(tasks).where(tasks.c.status == "running").values(
                status="queued", stage="queued", claim_token=None, message="Recovered after worker restart",
                available_at=text("CURRENT_TIMESTAMP"), updated_at=text("CURRENT_TIMESTAMP"),
            )
        )
        return result.rowcount


def has_active_tasks_for_cluster(cluster_id):
    with db_cursor() as conn:
        row = conn.execute(
            select(tasks.c.id).where(
                tasks.c.status.in_(["queued", "running"]),
                (tasks.c.source_cluster_id == cluster_id) | (tasks.c.dest_cluster_id == cluster_id),
            ).limit(1)
        ).first()
        return row is not None


def create_audit_log(actor, action, resource_type, resource_id=None, details=None, ip_address=None):
    with db_cursor() as conn:
        conn.execute(audit_logs.insert().values(
            actor=actor or "system", action=action, resource_type=resource_type,
            resource_id=str(resource_id) if resource_id is not None else None,
            details=details, ip_address=ip_address,
        ))


def list_audit_logs(limit=200):
    with db_cursor() as conn:
        rows = [dict(row) for row in conn.execute(
            select(audit_logs).order_by(audit_logs.c.id.desc()).limit(limit)
        ).mappings()]
    for row in rows:
        if row["action"] in {"task.failed", "task.unverified"}:
            row["details"] = redact_error(row["details"])
    return rows


def count_recent_login_failures(ip_address, window_seconds):
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=window_seconds)
    with db_cursor() as conn:
        return len(conn.execute(
            select(audit_logs.c.id).where(
                audit_logs.c.action == "login.failed",
                audit_logs.c.ip_address == ip_address,
                audit_logs.c.created_at >= cutoff,
            )
        ).all())


def count_recent_password_change_failures(actor, window_seconds):
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=window_seconds)
    with db_cursor() as conn:
        return len(conn.execute(
            select(audit_logs.c.id).where(
                audit_logs.c.action == "user.password_change_failed",
                audit_logs.c.actor == actor,
                audit_logs.c.created_at >= cutoff,
            )
        ).all())


def ping():
    with db_cursor() as conn:
        conn.execute(text("SELECT 1"))
