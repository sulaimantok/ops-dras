"""Admission and dependency guards shared by cluster operations."""
from uuid import UUID

from sqlalchemy import and_, func, or_, select

from app.db.schema import retention_deletions, tasks

CLUSTER_OPERATIONS_LOCK = 0x4F445250


def normalize_backup_id(raw):
    """Return canonical lowercase UUID text when valid, or trimmed lowercase text."""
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


def find_deletion_marker(conn, cluster_id, backup_id, *, with_volume_id=False):
    """Look up a deletion marker within one cluster using normalized backup identity."""
    target_norm = normalize_backup_id(backup_id)
    if not target_norm or cluster_id is None:
        return None
    if with_volume_id:
        stmt = select(retention_deletions, tasks.c.volume_id).join(
            tasks, tasks.c.id == retention_deletions.c.task_id,
        )
    else:
        stmt = select(retention_deletions)
    try:
        target_hex = UUID(target_norm).hex
    except (ValueError, TypeError, AttributeError):
        match_clause = func.lower(func.trim(retention_deletions.c.backup_id)) == target_norm
    else:
        match_clause = func.lower(func.replace(func.trim(retention_deletions.c.backup_id), "-", "")) == target_hex
    rows = conn.execute(
        stmt.where(retention_deletions.c.cluster_id == cluster_id, match_clause)
        .order_by(retention_deletions.c.task_id)
    ).mappings().all()
    for row in rows:
        if normalize_backup_id(row["backup_id"]) == target_norm:
            return row
    return None


def lock_cluster_operations(conn, cluster_id, *, wait=True):
    if conn.dialect.name != "postgresql" or cluster_id is None:
        return True
    if wait:
        conn.execute(select(func.pg_advisory_xact_lock(CLUSTER_OPERATIONS_LOCK, cluster_id)))
        return True
    return conn.scalar(select(func.pg_try_advisory_xact_lock(CLUSTER_OPERATIONS_LOCK, cluster_id)))


def is_leaf(backup, volume_id):
    return (
        isinstance(backup, dict)
        and backup.get("volume_id") == volume_id
        and backup.get("status") == "available"
        and backup.get("has_dependent_backups") is False
    )


def cluster_busy(conn, cluster_id, *, strict_unverified=True):
    # Manual deletion blocks every unverified task; retention preserves its existing
    # contract and blocks unverified restores until their retry key is cleared.
    unverified = (
        tasks.c.stage == "unverified"
        if strict_unverified
        else and_(
            tasks.c.task_type == "restore",
            tasks.c.stage == "unverified",
            tasks.c.idempotency_key.is_not(None),
        )
    )
    return conn.scalar(select(tasks.c.id).where(
        or_(tasks.c.source_cluster_id == cluster_id, tasks.c.dest_cluster_id == cluster_id),
        or_(tasks.c.status.in_(("queued", "running")), unverified),
    ).limit(1)) is not None


def pending_deletion(conn, cluster_id, *, include_retention=False):
    scope = (
        or_(retention_deletions.c.origin == "manual", retention_deletions.c.attempted_at.is_not(None))
        if include_retention
        else retention_deletions.c.origin == "manual"
    )
    return conn.scalar(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == cluster_id,
        retention_deletions.c.deleted_at.is_(None),
        scope,
    ).limit(1)) is not None


def has_pending_deletion_for_cluster(conn, cluster_id):
    return conn.scalar(select(retention_deletions.c.task_id).where(
        retention_deletions.c.cluster_id == cluster_id,
        retention_deletions.c.deleted_at.is_(None),
    ).limit(1)) is not None


def pending_manual_deletion_for_volume(conn, cluster_id, volume_id):
    return conn.scalar(select(retention_deletions.c.task_id).join(
        tasks, tasks.c.id == retention_deletions.c.task_id,
    ).where(
        retention_deletions.c.cluster_id == cluster_id,
        retention_deletions.c.origin == "manual",
        retention_deletions.c.deleted_at.is_(None),
        tasks.c.volume_id == volume_id,
    ).limit(1)) is not None


def deletion_key(cluster_id, backup_id):
    return and_(retention_deletions.c.cluster_id == cluster_id, retention_deletions.c.backup_id == backup_id)
