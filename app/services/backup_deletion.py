"""Fail-closed manual deletion with durable intent and scope-bound reconciliation."""
from dataclasses import dataclass
from datetime import timedelta
import time
from urllib.parse import urlsplit
from uuid import UUID

from sqlalchemy import and_, or_, select

from app import db
from app.db.schema import audit_logs, backup_schedules, clusters, retention_deletions, tasks, users
from app.services.backup_safety import cluster_busy, deletion_key, is_leaf, lock_cluster_operations
from app.services.backup_scheduler import utcnow
from app.services.openstack import OpenStackClient, OpenStackError

REJECTED_STATUSES = {400, 401, 403, 405, 409, 413, 415, 422, 429}
MAX_CLUSTER_ID = 2**31 - 1
MANUAL_DELETE_SETTLE = timedelta(minutes=1)
_INTENT_BOUNDARY_ACTIONS = (
    "backup.delete.requested",
    "backup.delete.rejected",
    "backup.delete.succeeded",
)


@dataclass(frozen=True)
class DeletionResult:
    status: str
    reason: str
    http_status: int


def sanitize_scope(raw_scope):
    """Validate a (cinder_endpoint, project_id) pair without credentials or query parts."""
    if not isinstance(raw_scope, (tuple, list)) or len(raw_scope) != 2:
        return None
    endpoint, project_id = raw_scope
    if not isinstance(endpoint, str) or not isinstance(project_id, str):
        return None
    endpoint = endpoint.strip().rstrip("/")
    project_id = project_id.strip()
    if not endpoint or not project_id:
        return None
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        return None
    return (endpoint, project_id)


def _intent_scope(intent):
    return sanitize_scope((intent.get("cinder_endpoint"), intent.get("project_id")))


def _client_scope(client):
    getter = getattr(client, "get_scope", None)
    if not callable(getter):
        return None
    return sanitize_scope(getter())


def _normalize_id(raw):
    if isinstance(raw, UUID):
        return str(raw)
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        return str(UUID(stripped))
    except (ValueError, TypeError, AttributeError):
        return stripped.lower()


def audit(conn, actor, action, cluster_id, backup_id, reason=None, ip_address=None):
    conn.execute(audit_logs.insert().values(
        actor=actor, action=f"backup.delete.{action}", resource_type="backup",
        resource_id=f"{cluster_id}/{backup_id}", details=reason, ip_address=ip_address, created_at=utcnow(),
    ))


def _record_unverified_once(conn, actor, cluster_id, backup_id, ip_address=None):
    resource_id = f"{cluster_id}/{backup_id}"
    last_boundary_id = conn.scalar(select(audit_logs.c.id).where(
        audit_logs.c.action.in_(_INTENT_BOUNDARY_ACTIONS),
        audit_logs.c.resource_type == "backup",
        audit_logs.c.resource_id == resource_id,
    ).order_by(audit_logs.c.id.desc()).limit(1))
    query = select(audit_logs.c.id).where(
        audit_logs.c.action == "backup.delete.unverified",
        audit_logs.c.resource_type == "backup",
        audit_logs.c.resource_id == resource_id,
    )
    if last_boundary_id is not None:
        query = query.where(audit_logs.c.id > last_boundary_id)
    if conn.scalar(query.limit(1)) is None:
        audit(conn, actor, "unverified", cluster_id, backup_id, "result_unknown", ip_address=ip_address)


def _blocked(conn, actor, cluster_id, backup_id, reason, http_status=409, ip_address=None):
    audit(conn, actor, "blocked", cluster_id, backup_id, reason, ip_address=ip_address)
    return DeletionResult("blocked", reason, http_status)


def _guard(conn, cluster_id, canonical_id):
    all_backups = conn.execute(select(tasks).where(
        tasks.c.source_cluster_id == cluster_id,
        tasks.c.task_type == "backup",
    ).order_by(tasks.c.id)).mappings().all()
    rows = [item for item in all_backups if _normalize_id(item["source_backup_id"]) == canonical_id]
    if not rows:
        return None, None, "backup_not_recorded"
    if any(row["status"] != "succeeded" or row["stage"] == "unverified" for row in rows):
        return None, None, "backup_not_verified"
    row = rows[0]
    volume_id = row["volume_id"]
    if not volume_id or any(item["volume_id"] != volume_id for item in rows):
        return None, None, "volume_unknown"
    restore_rows = conn.execute(select(tasks.c.source_backup_id).where(
        tasks.c.task_type == "restore",
        tasks.c.source_cluster_id == cluster_id,
        or_(tasks.c.status.in_(("queued", "running")), tasks.c.stage == "unverified"),
    )).scalars().all()
    if any(_normalize_id(source_id) == canonical_id for source_id in restore_rows):
        return None, None, "restore_in_progress"
    if cluster_busy(conn, cluster_id):
        return None, None, "cluster_busy"
    if conn.scalar(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == cluster_id, retention_deletions.c.deleted_at.is_(None),
    ).limit(1)) is not None:
        return None, None, "deletion_pending"
    # A schedule protects every recorded copy of its volume, including manual copies.
    schedule_ids = [item["schedule_id"] for item in rows if item["schedule_id"] is not None]
    volume_match = and_(
        backup_schedules.c.cluster_id == cluster_id, backup_schedules.c.volume_id == volume_id,
    )
    schedule_match = or_(backup_schedules.c.id.in_(schedule_ids), volume_match) if schedule_ids else volume_match
    if conn.scalar(select(backup_schedules.c.id).where(
        schedule_match,
        or_(backup_schedules.c.enabled.is_(True), backup_schedules.c.retention_policy_id.is_not(None)),
    ).limit(1)) is not None:
        return None, None, "policy_protected"
    markers = conn.execute(select(
        retention_deletions.c.backup_id, retention_deletions.c.deleted_at,
    ).where(retention_deletions.c.cluster_id == cluster_id)).all()
    started_ids = {_normalize_id(backup_id) for backup_id, _ in markers}
    confirmed_ids = {_normalize_id(backup_id) for backup_id, deleted_at in markers if deleted_at is not None}
    other_ids = set()
    for item in all_backups:
        norm_id = _normalize_id(item["source_backup_id"])
        if (
            item["volume_id"] == volume_id
            and item["status"] == "succeeded"
            and item["stage"] != "unverified"
            and norm_id
            and norm_id != canonical_id
            and norm_id not in started_ids
        ):
            other_ids.add(norm_id)
    if not other_ids:
        return None, None, "last_copy"
    for item in all_backups:
        if _normalize_id(item["parent_backup_id"]) == canonical_id:
            child_norm = _normalize_id(item["source_backup_id"])
            if not child_norm or child_norm not in confirmed_ids:
                return None, None, "dependent_backup"
    return row, other_ids, None


def _fetch_strict_inventory(client, volume_id):
    inventory = client.list_backups_strict(volume_id)
    if not isinstance(inventory, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("id"), str)
        or not item["id"].strip() or item.get("volume_id") != volume_id
        for item in inventory
    ):
        raise OpenStackError("OpenStack returned an invalid backup list", code="invalid_inventory")
    return inventory


def _remote_absent(client, volume_id, backup_id, *, expected_scope):
    expected = sanitize_scope(expected_scope)
    if expected is None:
        return False
    try:
        client.get_backup(backup_id)
    except OpenStackError as exc:
        if exc.code != "cinder_http" or exc.http_status != 404:
            return False
    else:
        return False
    # Check scope after get_backup in case cold authentication resolved a different catalog.
    if _client_scope(client) != expected:
        return False
    try:
        inventory = _fetch_strict_inventory(client, volume_id)
    except OpenStackError:
        return False
    if _client_scope(client) != expected:
        return False
    target_norm = _normalize_id(backup_id)
    return all(_normalize_id(item["id"]) != target_norm for item in inventory)


def reconcile_intent(conn, intent, client, now=None, *, ip_address=None):
    """Observe a persisted manual intent under the cluster lock; never resend DELETE."""
    marker = conn.execute(select(retention_deletions, tasks.c.volume_id).join(
        tasks, tasks.c.id == retention_deletions.c.task_id,
    ).where(deletion_key(intent["cluster_id"], intent["backup_id"]))).mappings().first()
    if marker is None or marker["origin"] != "manual":
        return False
    if marker["deleted_at"] is not None:
        return True
    expected_scope = _intent_scope(marker)
    if expected_scope is None:
        _record_unverified_once(
            conn, marker["actor"], marker["cluster_id"], marker["backup_id"], ip_address=ip_address,
        )
        return False
    previous_deadline = getattr(client, "_deadline", None)
    client._deadline = time.monotonic() + 5
    try:
        absent = _remote_absent(
            client, marker["volume_id"], marker["backup_id"], expected_scope=expected_scope,
        )
    except Exception:
        absent = False
    finally:
        client._deadline = previous_deadline
    if absent:
        updated = conn.execute(retention_deletions.update().where(
            deletion_key(marker["cluster_id"], marker["backup_id"]),
            retention_deletions.c.task_id == marker["task_id"],
            retention_deletions.c.origin == "manual",
            retention_deletions.c.deleted_at.is_(None),
        ).values(deleted_at=now or utcnow()))
        if updated.rowcount == 1:
            audit(
                conn, marker["actor"], "succeeded", marker["cluster_id"], marker["backup_id"],
                "verified_absent", ip_address=ip_address,
            )
            return True
        return False
    _record_unverified_once(
        conn, marker["actor"], marker["cluster_id"], marker["backup_id"], ip_address=ip_address,
    )
    return False


def _canonical_uuid(raw):
    if isinstance(raw, UUID):
        return str(raw)
    if not isinstance(raw, str):
        return None
    try:
        return str(UUID(raw))
    except (ValueError, TypeError, AttributeError):
        return None


def _audit_invalid_target(actor_id, cluster_id, reason, ip_address=None):
    safe_cluster = cluster_id if isinstance(cluster_id, int) and not isinstance(cluster_id, bool) else "invalid"
    with db.db_cursor() as conn:
        user = conn.execute(select(users.c.username).where(users.c.id == actor_id)).first()
        actor = user.username if user else "anonymous"
        audit(conn, actor, "blocked", safe_cluster, "invalid", reason, ip_address=ip_address)


def _client_from_row(cluster_row):
    cluster = db._decrypt_cluster(cluster_row)
    return OpenStackClient(cluster, timeout=5, retry_on_401=False)


def _preflight_live(client, canonical_id, volume_id, other_backup_ids):
    previous_deadline = getattr(client, "_deadline", None)
    client._deadline = time.monotonic() + 5
    try:
        backup = client.get_backup(canonical_id)
        if not is_leaf(backup, volume_id) or _normalize_id(backup.get("id")) != canonical_id:
            return None, "live_backup_not_safe"
        scope = _client_scope(client)
        if scope is None:
            return None, "live_status_unknown"
        inventory = _fetch_strict_inventory(client, volume_id)
        if _client_scope(client) != scope:
            return None, "live_status_unknown"
    except OpenStackError:
        return None, "live_status_unknown"
    finally:
        client._deadline = previous_deadline
    other_normalized = {_normalize_id(item) for item in other_backup_ids if _normalize_id(item) != canonical_id}
    has_live_sibling = any(
        _normalize_id(item["id"]) in other_normalized
        and item.get("volume_id") == volume_id
        and item.get("status") == "available"
        for item in inventory
    )
    if not has_live_sibling:
        return None, "last_copy"
    return scope, None


def _mark_unverified(cluster_id, backup_id, task_id, ip_address=None):
    with db.db_cursor() as conn:
        lock_cluster_operations(conn, cluster_id)
        marker = conn.execute(select(retention_deletions).where(
            deletion_key(cluster_id, backup_id),
            retention_deletions.c.task_id == task_id,
            retention_deletions.c.origin == "manual",
            retention_deletions.c.deleted_at.is_(None),
        )).mappings().first()
        if marker is not None:
            _record_unverified_once(conn, marker["actor"], cluster_id, backup_id, ip_address=ip_address)


def delete_backup(
    cluster_id, backup_id, confirm_backup_id, *, actor_id,
    expected_session_version=None, client=None, ip_address=None,
):
    """Commit deletion intent and Cinder scope under the cluster lock before DELETE."""
    canonical_id = _canonical_uuid(backup_id)
    if canonical_id is None:
        _audit_invalid_target(actor_id, cluster_id, "invalid_backup_id", ip_address=ip_address)
        return DeletionResult("blocked", "invalid_backup_id", 400)
    if not isinstance(cluster_id, int) or isinstance(cluster_id, bool) or not 1 <= cluster_id <= MAX_CLUSTER_ID:
        _audit_invalid_target(actor_id, cluster_id, "invalid_cluster_id", ip_address=ip_address)
        return DeletionResult("blocked", "invalid_cluster_id", 400)

    reconcile_only = None
    actor = None
    task_id = None

    with db.db_cursor() as conn:
        user = conn.execute(select(users).where(users.c.id == actor_id).with_for_update(read=True)).mappings().first()
        actor = user["username"] if user else "anonymous"
        if not user:
            return _blocked(conn, actor, cluster_id, canonical_id, "session_expired", 401, ip_address=ip_address)
        if expected_session_version is not None and int(user["session_version"] or 1) != int(expected_session_version):
            return _blocked(conn, actor, cluster_id, canonical_id, "session_expired", 401, ip_address=ip_address)
        if user["role"] != "admin":
            return _blocked(conn, actor, cluster_id, canonical_id, "admin_required", 403, ip_address=ip_address)
        if not isinstance(confirm_backup_id, str) or confirm_backup_id.strip() != canonical_id:
            return _blocked(
                conn, actor, cluster_id, canonical_id, "confirmation_mismatch", 400, ip_address=ip_address,
            )
        if conn.dialect.name != "postgresql":
            return _blocked(
                conn, actor, cluster_id, canonical_id, "locking_unavailable", 503, ip_address=ip_address,
            )
        if not lock_cluster_operations(conn, cluster_id, wait=False):
            return _blocked(conn, actor, cluster_id, canonical_id, "cluster_busy", ip_address=ip_address)
        marker = conn.execute(select(retention_deletions, tasks.c.volume_id).join(
            tasks, tasks.c.id == retention_deletions.c.task_id,
        ).where(deletion_key(cluster_id, canonical_id))).mappings().first()
        if marker and marker["origin"] != "manual":
            return _blocked(conn, actor, cluster_id, canonical_id, "retention_protected", ip_address=ip_address)
        if marker and marker["deleted_at"] is not None:
            return DeletionResult("deleted", "verified_absent", 200)
        if marker:
            reconcile_only = dict(marker)
            if client is None:
                cluster_row = conn.execute(select(clusters).where(clusters.c.id == cluster_id)).mappings().first()
                if not cluster_row:
                    return _blocked(conn, actor, cluster_id, canonical_id, "cluster_not_found", ip_address=ip_address)
                client = _client_from_row(cluster_row)
        else:
            row, other_backup_ids, reason = _guard(conn, cluster_id, canonical_id)
            if reason:
                return _blocked(conn, actor, cluster_id, canonical_id, reason, ip_address=ip_address)
            volume_id = row["volume_id"]
            task_id = row["id"]
            if client is None:
                cluster_row = conn.execute(select(clusters).where(clusters.c.id == cluster_id)).mappings().first()
                if not cluster_row:
                    return _blocked(conn, actor, cluster_id, canonical_id, "cluster_not_found", ip_address=ip_address)
                client = _client_from_row(cluster_row)
            preflight_scope, live_reason = _preflight_live(client, canonical_id, volume_id, other_backup_ids)
            if live_reason:
                return _blocked(conn, actor, cluster_id, canonical_id, live_reason, ip_address=ip_address)
            # Commit intent and verified Cinder scope on the lock-holding transaction before DELETE.
            intent_requested_at = utcnow()
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=canonical_id, task_id=task_id, origin="manual", actor=actor,
                requested_at=intent_requested_at, attempted_at=intent_requested_at,
                cinder_endpoint=preflight_scope[0], project_id=preflight_scope[1],
            ))
            audit(conn, actor, "requested", cluster_id, canonical_id, ip_address=ip_address)

    if reconcile_only is not None:
        with db.db_cursor() as conn:
            if not lock_cluster_operations(conn, cluster_id, wait=False):
                return _blocked(conn, actor, cluster_id, canonical_id, "cluster_busy", ip_address=ip_address)
            if reconcile_intent(conn, reconcile_only, client, ip_address=ip_address):
                return DeletionResult("deleted", "verified_absent", 200)
            return DeletionResult("unverified", "result_unknown", 202)

    ambiguous = False
    try:
        client.delete_backup(canonical_id)
    except OpenStackError as exc:
        if exc.code == "cinder_http" and exc.http_status in REJECTED_STATUSES:
            with db.db_cursor() as conn:
                lock_cluster_operations(conn, cluster_id)
                deleted = conn.execute(retention_deletions.delete().where(
                    deletion_key(cluster_id, canonical_id),
                    retention_deletions.c.task_id == task_id,
                    retention_deletions.c.origin == "manual",
                    retention_deletions.c.deleted_at.is_(None),
                ))
                if deleted.rowcount == 1:
                    audit(
                        conn, actor, "rejected", cluster_id, canonical_id,
                        f"http_{exc.http_status}", ip_address=ip_address,
                    )
                    return DeletionResult("rejected", "remote_rejected", 409)
            return DeletionResult("unverified", "result_unknown", 202)
        if not (exc.code == "cinder_http" and exc.http_status == 404):
            ambiguous = True
    except Exception:
        ambiguous = True

    if ambiguous:
        _mark_unverified(cluster_id, canonical_id, task_id, ip_address=ip_address)
        return DeletionResult("unverified", "result_unknown", 202)

    intent = dict(cluster_id=cluster_id, backup_id=canonical_id)
    with db.db_cursor() as conn:
        if not lock_cluster_operations(conn, cluster_id, wait=False):
            return DeletionResult("unverified", "result_unknown", 202)
        if reconcile_intent(conn, intent, client, ip_address=ip_address):
            return DeletionResult("deleted", "verified_absent", 200)
        return DeletionResult("unverified", "result_unknown", 202)
