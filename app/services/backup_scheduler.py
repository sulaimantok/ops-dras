"""Queue a single backup for each due UTC cron slot."""
from datetime import datetime, timedelta, timezone
import logging
import re

from croniter import croniter
from flask import current_app
from sqlalchemy import exists, func, select
from sqlalchemy.dialects.postgresql import insert

from app import db
from app.db.schema import backup_schedules, retention_deletions, tasks
from app.services.backup_safety import (
    CLUSTER_OPERATIONS_LOCK as CLUSTER_OPERATIONS_LOCK,
    lock_cluster_operations,
    pending_deletion,
)

logger = logging.getLogger(__name__)
SCHEDULER_LOCK = 0x4F445253
MAX_CRON_SEARCH_YEARS = 10


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def cron_expression(value):
    value = " ".join(value.split())
    if (
        len(value) > 120 or len(value.split()) != 5 or re.search(r"\b[hr]\b", value, re.IGNORECASE)
        or not croniter.is_valid(value)
    ):
        raise ValueError("Enter a five-field UTC cron expression")
    return value


def next_run(expression, now):
    try:
        return croniter(expression, now, max_years_between_matches=MAX_CRON_SEARCH_YEARS).get_next(datetime)
    except (ValueError, OverflowError):
        raise ValueError("The cron expression must have a run within ten years") from None


def active_backup_task(conn, cluster_id, volume_id):
    return conn.execute(select(tasks.c.id, tasks.c.schedule_id).where(
        tasks.c.task_type == "backup",
        tasks.c.source_cluster_id == cluster_id,
        tasks.c.volume_id == volume_id,
        tasks.c.status.in_(("queued", "running")),
    ).order_by(tasks.c.id).limit(1)).first()


def active_backup(conn, cluster_id, volume_id):
    row = active_backup_task(conn, cluster_id, volume_id)
    return row.id if row is not None else None


def enqueue_due(*, now=None):
    now = now if now is not None else utcnow()
    inserted = 0
    with db.db_cursor() as conn:
        if conn.dialect.name != "postgresql":
            return 0
        if not conn.scalar(select(func.pg_try_advisory_xact_lock(SCHEDULER_LOCK, 0))):
            return 0
        # Exclude schedules waiting on another schedule or manual backup so they do not starve LIMIT 50.
        other_active = tasks.alias("other_active_backup")
        blocked_by_other = exists(select(other_active.c.id).where(
            other_active.c.task_type == "backup",
            other_active.c.source_cluster_id == backup_schedules.c.cluster_id,
            other_active.c.volume_id == backup_schedules.c.volume_id,
            other_active.c.status.in_(("queued", "running")),
            other_active.c.schedule_id.is_distinct_from(backup_schedules.c.id),
        ))
        blocked_by_deletion = exists(select(retention_deletions.c.task_id).where(
            retention_deletions.c.cluster_id == backup_schedules.c.cluster_id,
            retention_deletions.c.origin == "manual",
            retention_deletions.c.deleted_at.is_(None),
        ))
        schedules = conn.execute(
            select(backup_schedules).where(
                backup_schedules.c.enabled.is_(True),
                backup_schedules.c.cluster_id.is_not(None),
                backup_schedules.c.next_run_at <= now,
                ~blocked_by_other,
                ~blocked_by_deletion,
            ).order_by(backup_schedules.c.next_run_at, backup_schedules.c.id)
            .limit(50).with_for_update(skip_locked=True)
        ).mappings().all()
        for schedule in schedules:
            if not lock_cluster_operations(conn, schedule["cluster_id"], wait=False):
                continue
            if pending_deletion(conn, schedule["cluster_id"]):
                continue
            active = active_backup_task(conn, schedule["cluster_id"], schedule["volume_id"])
            if active is not None and active.schedule_id != schedule["id"]:
                logger.info(
                    "Backup schedule %s deferred on cluster %s volume %s (active task %s)",
                    schedule["id"], schedule["cluster_id"], schedule["volume_id"], active.id,
                )
                continue
            expression = schedule["cron_utc"]
            conn.execute(backup_schedules.update().where(
                backup_schedules.c.id == schedule["id"],
            ).values(next_run_at=next_run(expression, now)))
            if active is not None:
                logger.info(
                    "Backup schedule %s skipped on cluster %s volume %s (active task %s)",
                    schedule["id"], schedule["cluster_id"], schedule["volume_id"], active.id,
                )
                continue
            # Coalesce an outage to the newest due minute.
            boundary = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            slot = croniter(expression, boundary, max_years_between_matches=MAX_CRON_SEARCH_YEARS).get_prev(datetime)
            statement = insert(tasks).values(
                task_type="backup",
                source_cluster_id=schedule["cluster_id"],
                volume_id=schedule["volume_id"],
                volume_name=schedule["volume_name"],
                backup_mode=schedule["backup_mode"],
                schedule_id=schedule["id"],
                scheduled_for_utc=slot,
                status="queued",
                created_by="scheduler",
                message="Scheduled backup queued",
                max_attempts=current_app.config["TASK_MAX_ATTEMPTS"],
            ).on_conflict_do_nothing(
                constraint="uq_tasks_schedule_slot",
            ).returning(tasks.c.id)
            inserted += conn.scalar(statement) is not None
    return inserted
