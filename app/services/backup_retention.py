"""Expire scheduled Cinder backups only after their dependents are gone."""
from datetime import timedelta
import logging
import time
from uuid import UUID

from flask import current_app
from sqlalchemy import and_, exists, or_, select

from app import db
from app.db.schema import audit_logs, backup_schedules, retention_deletions, retention_policies, tasks
from app.security.redaction import safe_error_code
from app.services.backup_scheduler import lock_cluster_operations, utcnow
from app.services.openstack import OpenStackClient, OpenStackError

logger = logging.getLogger(__name__)
DELETE_TIMEOUT = 5
RECONCILE_DELAY = timedelta(minutes=1)
REJECTION_DELAY = timedelta(hours=1)
REJECTED_DELETE_STATUSES = {400, 401, 403, 405, 409, 413, 415, 422, 429}
PRE_SEND_REJECTION_CODES = {"cinder_catalog_missing", "tls_ca_bundle_invalid"}


class RetentionClient(OpenStackClient):
    def delete_backup(self, backup_id):
        # A streaming, non-redirected request reads only the response headers.
        self._deadline = time.monotonic() + DELETE_TIMEOUT
        try:
            with self._request(
                "DELETE", f"/backups/{UUID(backup_id)}", allow_redirects=False, retry_on_401=False, stream=True,
            ) as response:
                if not 200 <= response.status_code < 300:
                    raise OpenStackError("Cinder deletion result is unknown", code="retention_delete_unknown")
        finally:
            self._deadline = None


def _backup_details(client, backup_id):
    try:
        return client.get_backup(backup_id)
    except OpenStackError as exc:
        if exc.code == "cinder_http" and exc.http_status == 404:
            return None
        raise


def _cluster_busy(conn, cluster_id):
    return conn.scalar(select(tasks.c.id).where(
        or_(tasks.c.source_cluster_id == cluster_id, tasks.c.dest_cluster_id == cluster_id),
        or_(tasks.c.status.in_(("queued", "running")), and_(
            tasks.c.task_type == "restore",
            tasks.c.stage == "unverified",
            tasks.c.idempotency_key.is_not(None),
        )),
    ).limit(1)) is not None


def _is_leaf(backup, volume_id):
    return (
        backup is not None
        and backup.get("volume_id") == volume_id
        and backup.get("status") == "available"
        and backup.get("has_dependent_backups") is False
    )


def _audit(conn, task_id, action, now):
    conn.execute(audit_logs.insert().values(
        actor="retention", action=action, resource_type="task", resource_id=str(task_id), created_at=now,
    ))


def _snapshot(conn, cluster_id, now):
    other = tasks.alias("other_backup_task")
    policy = retention_policies.c
    rows = conn.execute(
        select(
            tasks.c.id, tasks.c.volume_id, tasks.c.source_backup_id, tasks.c.finished_at, tasks.c.schedule_id,
            policy.max_age_days, policy.max_copies,
            exists(select(other.c.id).where(
                other.c.id != tasks.c.id,
                other.c.task_type == "backup",
                other.c.source_cluster_id == cluster_id,
                other.c.source_backup_id == tasks.c.source_backup_id,
            )).label("shared"),
            exists(select(audit_logs.c.id).where(
                audit_logs.c.actor == "retention",
                audit_logs.c.action.in_(("retention.rejected", "retention.rechecked")),
                audit_logs.c.resource_type == "task",
                audit_logs.c.resource_id == tasks.c.id.cast(audit_logs.c.resource_id.type),
                audit_logs.c.created_at > now - REJECTION_DELAY,
            )).label("cooldown"),
        ).join(backup_schedules, backup_schedules.c.id == tasks.c.schedule_id)
        .join(retention_policies, policy.id == backup_schedules.c.retention_policy_id)
        .where(
            tasks.c.source_cluster_id == cluster_id,
            tasks.c.task_type == "backup",
            tasks.c.status == "succeeded",
            tasks.c.finished_at.is_not(None),
            tasks.c.source_backup_id.is_not(None),
        )
        .order_by(tasks.c.schedule_id, tasks.c.finished_at.desc(), tasks.c.id.desc())
    ).mappings().all()
    intents = conn.execute(select(retention_deletions, tasks.c.volume_id, tasks.c.schedule_id).join(
        tasks, tasks.c.id == retention_deletions.c.task_id,
    ).where(retention_deletions.c.cluster_id == cluster_id).order_by(retention_deletions.c.task_id)).mappings().all()
    children = conn.execute(select(tasks.c.volume_id, tasks.c.source_backup_id, tasks.c.parent_backup_id).where(
        tasks.c.source_cluster_id == cluster_id, tasks.c.task_type == "backup",
        tasks.c.parent_backup_id.is_not(None),
    ).order_by(tasks.c.id)).all()
    return rows, intents, children


def _candidates(snapshot, inventory, now):
    rows, intents, children = snapshot
    markers = {intent["backup_id"]: intent for intent in intents}
    parents = {parent for volume, child, parent in children if child in inventory.get(volume, {})}
    ranks = {}
    uncertain_schedules = set()
    candidates = {}
    for row in rows:
        backup_id, volume_id, schedule_id = row["source_backup_id"], row["volume_id"], row["schedule_id"]
        backup = inventory.get(volume_id, {}).get(backup_id)
        marker = markers.get(backup_id)
        if not backup or backup.get("status") != "available" or (marker and marker["deleted_at"] is not None):
            continue
        ranks[schedule_id] = ranks.get(schedule_id, 0) + 1
        if ranks[schedule_id] == 1 and marker and marker["attempted_at"] is not None:
            uncertain_schedules.add(schedule_id)
        if ranks[schedule_id] == 1 or schedule_id in uncertain_schedules or row["shared"] or row["cooldown"]:
            continue
        expired = row["max_age_days"] and row["finished_at"] <= now - timedelta(days=row["max_age_days"])
        excess = row["max_copies"] and ranks[schedule_id] > row["max_copies"]
        if (expired or excess) and backup_id not in parents and _is_leaf(backup, volume_id):
            candidates[backup_id] = row
    return candidates


def _intent_key(cluster_id, backup_id):
    return and_(
        retention_deletions.c.cluster_id == cluster_id, retention_deletions.c.backup_id == backup_id,
    )


def _withdraw(conn, key, task_id, action, now):
    conn.execute(retention_deletions.delete().where(key))
    _audit(conn, task_id, action, now)


def _mark_deleted(conn, key, task_id, now):
    conn.execute(retention_deletions.update().where(key).values(deleted_at=now))
    _audit(conn, task_id, "retention.deleted", now)


def _confirm_missing(client, volume_id, backup_id):
    try:
        backups = client.list_backups(volume_id)
    except OpenStackError as exc:
        logger.warning(
            "Retention 404 confirmation unavailable for backup %s (%s, HTTP %s)",
            backup_id, safe_error_code(exc.code), exc.http_status,
        )
        return False
    return all(not (entry.get("volume_id") == volume_id and entry.get("id") == backup_id) for entry in backups)


def _delete(conn, intent, client, now):
    key, task_id, backup_id = _intent_key(intent["cluster_id"], intent["backup_id"]), intent["task_id"], intent["backup_id"]
    # Commit the attempt marker independently while the cluster lock excludes admission.
    # A worker crash after sending DELETE must leave an indeterminate intent.
    with db.db_cursor() as marker:
        marker.execute(retention_deletions.update().where(key).values(attempted_at=now))
    try:
        client.delete_backup(backup_id)
    except OpenStackError as exc:
        if exc.code == "cinder_http" and exc.http_status == 404:
            client._deadline = time.monotonic() + DELETE_TIMEOUT
            try:
                confirmed = _confirm_missing(client, intent["volume_id"], backup_id)
            finally:
                client._deadline = None
            if confirmed:
                _mark_deleted(conn, key, task_id, now)
            else:
                logger.warning("Retention DELETE 404 could not be confirmed for task %s backup %s", task_id, backup_id)
        elif exc.code.startswith("keystone_") or exc.code in PRE_SEND_REJECTION_CODES or (
            exc.code == "cinder_http" and exc.http_status in REJECTED_DELETE_STATUSES
        ):
            _withdraw(conn, key, task_id, "retention.rejected", now)
        else:
            logger.warning(
                "Retention delete result unknown for task %s (%s, HTTP %s)",
                task_id, safe_error_code(exc.code), exc.http_status,
            )


def _reconcile(conn, intent, backup, candidates, now, apply, volume_inventory=None):
    backup_id, task_id = intent["backup_id"], intent["task_id"]
    key = _intent_key(intent["cluster_id"], backup_id)
    if backup is None:
        if volume_inventory is not None and backup_id not in volume_inventory:
            _mark_deleted(conn, key, task_id, now)
        else:
            logger.warning("Retention 404 could not be confirmed for task %s backup %s", task_id, backup_id)
    elif backup.get("status") in {"error", "error_deleting"}:
        logger.warning("Retention backup in %s state for task %s backup %s", backup.get("status"), task_id, backup_id)
    elif backup.get("volume_id") == intent["volume_id"] and backup.get("status") == "available":
        attempted_at = intent["attempted_at"]
        if attempted_at is not None:
            if now - attempted_at >= RECONCILE_DELAY:
                _withdraw(conn, key, task_id, "retention.rechecked", now)
        elif not apply or backup_id not in candidates or not _is_leaf(backup, intent["volume_id"]):
            _withdraw(conn, key, task_id, "retention.skipped", now)
        else:
            return True
    return False


def _lock_policies(conn, rows, intents):
    schedule_ids = {row["schedule_id"] for row in (*rows, *intents)}
    policy_ids = conn.scalars(select(backup_schedules.c.retention_policy_id).where(
        backup_schedules.c.id.in_(schedule_ids),
    ).order_by(backup_schedules.c.id).with_for_update()).all()
    conn.execute(select(retention_policies.c.id).where(
        retention_policies.c.id.in_([identifier for identifier in set(policy_ids) if identifier is not None]),
    ).order_by(retention_policies.c.id).with_for_update())


def inspect_cluster(cluster_id, *, now=None, apply=False, client=None):
    fixed_now = now
    now = now if now is not None else utcnow()
    with db.db_cursor() as conn:
        if conn.dialect.name != "postgresql":
            return 0
        snapshot = _snapshot(conn, cluster_id, now)
    rows, intents, _ = snapshot
    pending = [intent for intent in intents if intent["deleted_at"] is None]
    if not rows and not pending:
        return 0
    if client is None:
        cluster = db.get_cluster(cluster_id)
        if not cluster:
            return 0
        client = RetentionClient(cluster, timeout=current_app.config["OPENSTACK_TIMEOUT"])

    inventory = {}
    volume_ids = dict.fromkeys([*(row["volume_id"] for row in rows), *(intent["volume_id"] for intent in pending)])
    for volume_id in volume_ids:
        try:
            inventory[volume_id] = {
                backup["id"]: backup for backup in client.list_backups(volume_id)
                if backup.get("volume_id") == volume_id and backup.get("id")
            }
        except OpenStackError as exc:
            logger.warning(
                "Retention inventory unavailable in cluster %s (%s, HTTP %s)",
                cluster_id, safe_error_code(exc.code), exc.http_status,
            )
    candidates = _candidates(snapshot, inventory, now)
    details = {}
    for intent in pending:
        try:
            details[intent["backup_id"]] = _backup_details(client, intent["backup_id"])
        except OpenStackError as exc:
            logger.warning(
                "Retention status unavailable for task %s (%s, HTTP %s)",
                intent["task_id"], safe_error_code(exc.code), exc.http_status,
            )
    with db.db_cursor() as conn:
        if not lock_cluster_operations(conn, cluster_id, wait=False) or _cluster_busy(conn, cluster_id):
            return 0
        if apply:
            _lock_policies(conn, rows, pending)
        # Local task and policy changes during the inventory reads invalidate the plan.
        if _snapshot(conn, cluster_id, now) != snapshot:
            return 0
        eligible = []
        for intent in pending:
            backup_id = intent["backup_id"]
            if backup_id in details and _reconcile(
                conn, intent, details[backup_id], candidates, now, apply, inventory.get(intent["volume_id"]),
            ):
                eligible.append(intent)
        if eligible:
            _delete(conn, eligible[0], client, fixed_now if fixed_now is not None else utcnow())
            return 0
        for intent in pending:
            candidates.pop(intent["backup_id"], None)
        if not apply:
            for row in candidates.values():
                logger.info("Retention preview cluster %s task %s backup %s", cluster_id, row["id"], row["source_backup_id"])
            return len(candidates)
        if candidates:
            candidate = max(candidates.values(), key=lambda row: (row["finished_at"], row["id"]))
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=candidate["source_backup_id"],
                task_id=candidate["id"], requested_at=now,
            ))
            _audit(conn, candidate["id"], "retention.planned", now)
            return 1
    return 0


def run_retention():
    with db.db_cursor() as conn:
        if conn.dialect.name != "postgresql":
            return
        cluster_ids = conn.scalars(
            select(backup_schedules.c.cluster_id).where(
                backup_schedules.c.retention_policy_id.is_not(None),
                backup_schedules.c.cluster_id.is_not(None),
            ).union(select(retention_deletions.c.cluster_id).where(retention_deletions.c.deleted_at.is_(None)))
        ).all()
    for cluster_id in cluster_ids:
        try:
            inspect_cluster(cluster_id, apply=current_app.config["RETENTION_DELETE_ENABLED"])
        except Exception as exc:
            logger.warning("Retention check could not finish for cluster %s (%s)", cluster_id, type(exc).__name__)
