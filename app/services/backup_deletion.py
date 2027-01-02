"""Fail-closed manual deletion with durable intent and absence reconciliation."""
from dataclasses import dataclass
import time
from uuid import UUID

from sqlalchemy import and_, exists, or_, select

from app import db
from app.db.schema import audit_logs, backup_schedules, clusters, retention_deletions, tasks, users
from app.services.backup_safety import cluster_busy, deletion_key, is_leaf, lock_cluster_operations
from app.services.backup_scheduler import utcnow
from app.services.openstack import OpenStackClient, OpenStackError

REJECTED_STATUSES = {400, 401, 403, 405, 409, 413, 415, 422, 429}
MAX_CLUSTER_ID = 2**31 - 1


@dataclass(frozen=True)
class DeletionResult:
    status: str
    reason: str
    http_status: int


def audit(conn, actor, action, cluster_id, backup_id, reason=None, ip_address=None):
    conn.execute(audit_logs.insert().values(
        actor=actor, action=f"backup.delete.{action}", resource_type="backup",
        resource_id=f"{cluster_id}/{backup_id}", details=reason, ip_address=ip_address, created_at=utcnow(),
    ))


def _blocked(conn, actor, cluster_id, backup_id, reason, http_status=409, ip_address=None):
    audit(conn, actor, "blocked", cluster_id, backup_id, reason, ip_address=ip_address)
    return DeletionResult("blocked", reason, http_status)


def _deletion_started_expression():
    return exists(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == tasks.c.source_cluster_id,
        retention_deletions.c.backup_id == tasks.c.source_backup_id,
    ))


def _deletion_confirmed_expression():
    return exists(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == tasks.c.source_cluster_id,
        retention_deletions.c.backup_id == tasks.c.source_backup_id,
        retention_deletions.c.deleted_at.is_not(None),
    ))


def _guard(conn, cluster_id, backup_id):
    rows = conn.execute(select(tasks).where(
        tasks.c.source_cluster_id == cluster_id, tasks.c.source_backup_id == backup_id,
        tasks.c.task_type == "backup",
    ).order_by(tasks.c.id)).mappings().all()
    if not rows:
        return None, "backup_not_recorded"
    if any(row["status"] != "succeeded" or row["stage"] == "unverified" for row in rows):
        return None, "backup_not_verified"
    row = rows[0]
    volume_id = row["volume_id"]
    if not volume_id or any(item["volume_id"] != volume_id for item in rows):
        return None, "volume_unknown"
    if conn.scalar(select(tasks.c.id).where(
        tasks.c.task_type == "restore",
        tasks.c.source_cluster_id == cluster_id,
        tasks.c.source_backup_id == backup_id,
        or_(tasks.c.status.in_(("queued", "running")), tasks.c.stage == "unverified"),
    ).limit(1)) is not None:
        return None, "restore_in_progress"
    if cluster_busy(conn, cluster_id):
        return None, "cluster_busy"
    if conn.scalar(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == cluster_id, retention_deletions.c.deleted_at.is_(None),
    ).limit(1)) is not None:
        return None, "deletion_pending"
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
        return None, "policy_protected"
    remaining = conn.scalar(select(tasks.c.id).where(
        tasks.c.task_type == "backup", tasks.c.source_cluster_id == cluster_id,
        tasks.c.volume_id == volume_id, tasks.c.status == "succeeded", tasks.c.stage != "unverified",
        tasks.c.source_backup_id.is_not(None), tasks.c.source_backup_id != "",
        tasks.c.source_backup_id != backup_id, ~_deletion_started_expression(),
    ).limit(1))
    if remaining is None:
        return None, "last_copy"
    if conn.scalar(select(tasks.c.id).where(
        tasks.c.source_cluster_id == cluster_id, tasks.c.task_type == "backup",
        tasks.c.parent_backup_id == backup_id, ~_deletion_confirmed_expression(),
    ).limit(1)) is not None:
        return None, "dependent_backup"
    return row, None


def _remote_absent(client, volume_id, backup_id):
    try:
        client.get_backup(backup_id)
    except OpenStackError as exc:
        if exc.code != "cinder_http" or exc.http_status != 404:
            return False
    else:
        return False
    try:
        inventory = client.list_backups(volume_id)
    except OpenStackError:
        return False
    # An invalid or truncated inventory cannot corroborate a 404.
    if not isinstance(inventory, list) or any(
        not isinstance(item, dict) or not isinstance(item.get("id"), str)
        or not item["id"] or item.get("volume_id") != volume_id
        for item in inventory
    ):
        return False
    return all(item["id"].lower() != backup_id.lower() for item in inventory)


def reconcile_intent(conn, intent, client, now=None, *, ip_address=None):
    """Observe an earlier request; never resend an indeterminate DELETE."""
    if intent["deleted_at"] is not None:
        return True
    previous_deadline = getattr(client, "_deadline", None)
    client._deadline = time.monotonic() + 5
    try:
        absent = _remote_absent(client, intent["volume_id"], intent["backup_id"])
    except Exception:
        absent = False
    finally:
        client._deadline = previous_deadline
    if absent:
        conn.execute(retention_deletions.update().where(
            deletion_key(intent["cluster_id"], intent["backup_id"]), retention_deletions.c.deleted_at.is_(None),
        ).values(deleted_at=now or utcnow()))
        audit(
            conn, intent["actor"], "succeeded", intent["cluster_id"], intent["backup_id"],
            "verified_absent", ip_address=ip_address,
        )
    return absent


def _canonical_uuid(raw):
    if isinstance(raw, UUID):
        return str(raw)
    if not isinstance(raw, str):
        return None
    try:
        return str(UUID(raw))
    except (ValueError, TypeError, AttributeError):
        return None


def delete_backup(cluster_id, backup_id, confirm_backup_id, *, actor_id, client=None, ip_address=None):
    """Authorize against the database and hold admission closed across the HTTP request."""
    canonical_id = _canonical_uuid(backup_id)
    if canonical_id is None:
        return DeletionResult("blocked", "invalid_backup_id", 400)
    if not isinstance(cluster_id, int) or isinstance(cluster_id, bool) or not 1 <= cluster_id <= MAX_CLUSTER_ID:
        return DeletionResult("blocked", "invalid_cluster_id", 400)
    with db.db_cursor() as conn:
        user = conn.execute(select(users).where(users.c.id == actor_id).with_for_update(read=True)).mappings().first()
        actor = user["username"] if user else "anonymous"
        if not user or user["role"] != "admin":
            return _blocked(
                conn, actor, cluster_id, canonical_id, "admin_required", 403 if user else 401, ip_address=ip_address,
            )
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
        row, reason = (None, None) if marker else _guard(conn, cluster_id, canonical_id)
        if reason:
            return _blocked(conn, actor, cluster_id, canonical_id, reason, ip_address=ip_address)
        if client is None:
            cluster_row = conn.execute(select(clusters).where(clusters.c.id == cluster_id)).mappings().first()
            if not cluster_row:
                return _blocked(conn, actor, cluster_id, canonical_id, "cluster_not_found", ip_address=ip_address)
            cluster = db._decrypt_cluster(cluster_row)
            client = OpenStackClient(cluster, timeout=5, retry_on_401=False)
        if marker:
            verified = reconcile_intent(conn, marker, client, ip_address=ip_address)
            return DeletionResult("deleted", "verified_absent", 200) if verified else DeletionResult(
                "unverified", "result_unknown", 202,
            )
        previous_deadline = getattr(client, "_deadline", None)
        client._deadline = time.monotonic() + 5
        try:
            backup = client.get_backup(canonical_id)
        except OpenStackError:
            return _blocked(conn, actor, cluster_id, canonical_id, "live_status_unknown", ip_address=ip_address)
        finally:
            client._deadline = previous_deadline
        if not is_leaf(backup, row["volume_id"]) or backup.get("id") != canonical_id:
            return _blocked(conn, actor, cluster_id, canonical_id, "live_backup_not_safe", ip_address=ip_address)
        # The independent commit survives process death while this transaction holds the cluster lock.
        with db.db_cursor() as intent_conn:
            intent_conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=canonical_id, task_id=row["id"], origin="manual", actor=actor,
                requested_at=utcnow(), attempted_at=utcnow(),
            ))
            audit(intent_conn, actor, "requested", cluster_id, canonical_id, ip_address=ip_address)
        try:
            client.delete_backup(canonical_id)
        except OpenStackError as exc:
            if exc.code == "cinder_http" and exc.http_status in REJECTED_STATUSES:
                conn.execute(retention_deletions.delete().where(deletion_key(cluster_id, canonical_id)))
                audit(conn, actor, "rejected", cluster_id, canonical_id, f"http_{exc.http_status}", ip_address=ip_address)
                return DeletionResult("rejected", "remote_rejected", 409)
            # Timeout, 5xx, redirects, auth transport failures and unexpected exceptions retain intent.
        except Exception:
            audit(conn, actor, "unverified", cluster_id, canonical_id, "result_unknown", ip_address=ip_address)
            return DeletionResult("unverified", "result_unknown", 202)
        intent = dict(cluster_id=cluster_id, backup_id=canonical_id, volume_id=row["volume_id"], actor=actor, deleted_at=None)
        if reconcile_intent(conn, intent, client, ip_address=ip_address):
            return DeletionResult("deleted", "verified_absent", 200)
        audit(conn, actor, "unverified", cluster_id, canonical_id, "result_unknown", ip_address=ip_address)
        return DeletionResult("unverified", "result_unknown", 202)
