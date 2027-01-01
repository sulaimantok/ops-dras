"""Persistent task execution shared by the standalone worker."""
from datetime import datetime, timezone
import logging
import time

from sqlalchemy.exc import SQLAlchemyError

from app import db
from app.security.redaction import redact_error, safe_error_code
from app.services.openstack import OpenStackClient, OpenStackError

logger = logging.getLogger(__name__)
MIN_RESUME_POLL_INTERVALS = 3
DB_COMMIT_MAX_ATTEMPTS = 3
CINDER_RESTORE_REJECTION_STATUSES = {401, 429}
CINDER_OVERWRITE_REJECTION_STATUSES = {400, 403, 404, 405, 409, 413, 415, 422}


class ClaimLost(Exception):
    pass


def process_task(app, task):
    with app.app_context():
        try:
            if task["task_type"] == "backup":
                _run_backup(app, task)
            elif task["task_type"] == "restore":
                _run_restore(app, task)
            else:
                raise OpenStackError(f"Unsupported task type: {task['task_type']}", code="invalid_task")
        except ClaimLost:
            logger.info("task %s is no longer owned by this worker", task["id"])
        except OpenStackError as exc:
            _handle_failure(app, task, exc)
        except SQLAlchemyError as exc:
            logger.error("task %s database error (%s)", task["id"], type(exc).__name__)
            if task["task_type"] == "restore" and task.get("restore_requested_at") is not None:
                _requeue_restore_after_db_error(app, task)
            else:
                _handle_failure(
                    app, task,
                    OpenStackError("An unexpected crash interrupted the task", code="unexpected_error", retryable=False),
                )
        except Exception as exc:  # noqa: BLE001
            logger.error("task %s crashed (%s)", task["id"], type(exc).__name__)
            _handle_failure(
                app, task,
                OpenStackError("An unexpected crash interrupted the task", code="unexpected_error", retryable=False),
            )


def _requeue_restore_after_db_error(app, task):
    try:
        db.requeue_restore_monitoring(
            task["id"],
            "Temporary database error while monitoring restore; retrying monitoring",
            claim_token=task["claim_token"],
            delay_seconds=app.config["TASK_RETRY_BASE_SECONDS"],
        )
    except SQLAlchemyError:
        logger.error("task %s failed to requeue restore monitoring after a database error", task["id"])
        raise


def _handle_failure(app, task, exc):
    logger.error(
        "task %s attempt %s failed (%s, %s)", task["id"], task["attempts"], type(exc).__name__,
        safe_error_code(exc.code),
    )
    detail = redact_error(exc)
    restore_accepted = task["task_type"] == "restore" and task.get("restore_requested_at") is not None
    submission_started = task["task_type"] == "restore" and task.get("restore_submission_started")
    attempts = task["attempts"]
    if not (restore_accepted or submission_started) and exc.retryable and attempts < task["max_attempts"]:
        delay = app.config["TASK_RETRY_BASE_SECONDS"] * (2 ** max(0, attempts - 1))
        db.retry_task(
            task["id"], f"Temporary failure; retry {attempts + 1}/{task['max_attempts']} in {delay}s",
            claim_token=task["claim_token"], error_code=exc.code, error_detail=detail, delay_seconds=delay,
        )
        return
    unverified = (restore_accepted or submission_started) and exc.code != "restore_failed"
    if unverified and not restore_accepted:
        detail = (
            "OpenStack may have received this restore request. "
            f"Check the destination in OpenStack before submitting another restore. Details: {detail}"
        )
    elif unverified and "already accepted" not in detail.lower():
        detail = (
            "Restore request was already accepted by OpenStack, so completion could not be verified. "
            f"Check the destination volume and restore result in OpenStack. Details: {detail}"
        )
    terminal_stage = "unverified" if unverified else "failed"
    audit_action = "task.unverified" if unverified else "task.failed"
    db.fail_task(
        task["id"],
        claim_token=task["claim_token"],
        stage=terminal_stage,
        message=detail,
        error_code=exc.code,
        error_detail=detail,
        audit_action=audit_action,
        actor=task.get("created_by"),
    )


def _run_backup(app, task):
    task_id, token = task["id"], task["claim_token"]
    if not db.update_task(
        task_id, claim_token=token, stage="creating_backup", message="Requesting backup from source cluster",
    ):
        return
    source_cfg = db.get_cluster(task["source_cluster_id"])
    if not source_cfg:
        raise OpenStackError("Source cluster no longer exists", code="cluster_missing")
    client = OpenStackClient(source_cfg, timeout=app.config["OPENSTACK_TIMEOUT"])
    backup_id = task.get("source_backup_id")
    resolved_incremental = bool(task.get("parent_backup_id"))
    if not backup_id:
        requested_mode = task.get("backup_mode") or "full"
        incremental = False
        parent_backup_id = task.get("parent_backup_id")
        if requested_mode in {"incremental", "automatic"}:
            backups = client.list_backups(task["volume_id"])
            candidates = [
                backup for backup in backups
                if backup.get("volume_id") == task["volume_id"] and backup.get("status") == "available"
            ]
            candidates.sort(key=lambda backup: backup.get("created_at") or "", reverse=True)
            parent_backup_id = candidates[0].get("id") if candidates else None
            if requested_mode == "incremental" and not parent_backup_id:
                raise OpenStackError(
                    "Incremental backup requires an available parent backup for this volume",
                    code="incremental_parent_missing",
                )
            incremental = parent_backup_id is not None
        resolved_incremental = incremental

        if not db.update_task(
            task_id, claim_token=token,
            parent_backup_id=parent_backup_id,
            message=(
                f"Requesting incremental backup using parent {parent_backup_id}"
                if incremental else "Requesting full backup from source cluster"
            ),
        ):
            return
        backup = client.create_backup(
            task["volume_id"],
            name=f"ops-dras-{task['volume_name'] or task['volume_id'][:8]}",
            incremental=incremental,
        )
        backup_id = backup["id"]
        if not db.update_task(
            task_id, claim_token=token, source_backup_id=backup_id, stage="waiting_backup",
            message=f"Backup {backup_id} created, waiting for completion",
        ):
            return
    completed = client.wait_for_backup_status(
        backup_id, interval=app.config["BACKUP_POLL_INTERVAL"],
        timeout=app.config["BACKUP_POLL_TIMEOUT"],
    )
    is_incremental = completed.get("is_incremental")
    if is_incremental is None:
        is_incremental = resolved_incremental
    db.complete_task(
        task_id, "backup.succeeded", claim_token=token, actor=task.get("created_by"),
        is_incremental=bool(is_incremental), message=f"Backup {backup_id} completed and available",
    )


def _utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _elapsed_seconds(timestamp):
    parsed = datetime.fromisoformat(timestamp) if isinstance(timestamp, str) else timestamp
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return max(0.0, (_utcnow() - parsed).total_seconds())


def _run_restore(app, task):
    task_id, token = task["id"], task["claim_token"]
    restore_requested_at = task.get("restore_requested_at")
    resumed = restore_requested_at is not None
    if not resumed and task.get("restore_submission_started"):
        raise OpenStackError("Restore submission could not be confirmed", code="restore_submission_unknown")

    same_cluster = task["source_cluster_id"] == task["dest_cluster_id"]
    dest_cfg = db.get_cluster(task["dest_cluster_id"])
    source_cfg = dest_cfg
    if not resumed and not same_cluster:
        source_cfg = db.get_cluster(task["source_cluster_id"])
    if not dest_cfg or not source_cfg:
        raise OpenStackError("Source or destination cluster no longer exists", code="cluster_missing")

    dest_client = OpenStackClient(dest_cfg, timeout=app.config["OPENSTACK_TIMEOUT"])
    dest_volume_id = task.get("dest_volume_id")
    dest_backup_id = task.get("dest_backup_id") or (task["source_backup_id"] if same_cluster else None)

    if not resumed:
        if not dest_backup_id:
            source_client = OpenStackClient(source_cfg, timeout=app.config["OPENSTACK_TIMEOUT"])
            if not db.update_task(
                task_id, claim_token=token, stage="exporting", message="Exporting backup record from source cluster",
            ):
                return
            record = source_client.export_record(task["source_backup_id"])
            if not db.update_task(
                task_id, claim_token=token, stage="importing", message="Importing backup record into destination cluster",
            ):
                return
            imported = dest_client.import_record(record["backup_service"], record["backup_url"])
            dest_backup_id = imported["id"]

        if not db.update_task(
            task_id, claim_token=token, dest_backup_id=dest_backup_id, restore_submission_started=True,
            stage="restoring", message="Requesting restore from Cinder",
        ):
            return
        task["restore_submission_started"] = True
        try:
            result = dest_client.restore_backup(dest_backup_id, volume_id=dest_volume_id)
        except OpenStackError as exc:
            # Cinder can return 400 after it creates a new destination volume.
            rejected = exc.http_status in CINDER_RESTORE_REJECTION_STATUSES or (
                dest_volume_id and exc.http_status in CINDER_OVERWRITE_REJECTION_STATUSES
            )
            if rejected or exc.code.startswith("keystone_") or exc.code == "cinder_catalog_missing":
                if not db.update_task(task_id, claim_token=token, restore_submission_started=False):
                    return
                task["restore_submission_started"] = False
            raise

        result_volume_id = (result or {}).get("volume_id") or dest_volume_id
        if not isinstance(result_volume_id, str) or not result_volume_id.strip():
            raise OpenStackError(
                "Cinder restore response did not include destination volume ID",
                code="restore_missing_volume",
            )
        if dest_volume_id and dest_volume_id != result_volume_id:
            raise OpenStackError("Cinder returned a different destination volume ID", code="restore_volume_mismatch")
        dest_volume_id = result_volume_id
        restore_requested_at = _utcnow()
        task["restore_requested_at"] = restore_requested_at
        if not db.update_task(
            task_id, claim_token=token, dest_volume_id=dest_volume_id, restore_requested_at=restore_requested_at,
            stage="waiting_restore", message=f"Restore accepted for volume {dest_volume_id}, waiting for completion",
            error_code=None, error_detail=None,
        ):
            return
    else:
        if not isinstance(dest_volume_id, str) or not dest_volume_id.strip():
            raise OpenStackError(
                "Cannot resume restore monitoring without destination volume ID",
                code="restore_missing_volume",
            )
        try:
            if not db.update_task(
                task_id, claim_token=token, stage="waiting_restore",
                message=f"Waiting for restore of volume {dest_volume_id} to complete",
            ):
                return
        except SQLAlchemyError:
            logger.warning("task %s failed to update resume progress message; continuing to poll", task_id)

    poll_interval = app.config["BACKUP_POLL_INTERVAL"]
    poll_timeout = app.config["RESTORE_POLL_TIMEOUT"]
    if resumed:
        elapsed_since_request = _elapsed_seconds(restore_requested_at)
        min_resume_window = min(
            poll_timeout,
            app.config["OPENSTACK_TIMEOUT"] + max(poll_interval, 1) * MIN_RESUME_POLL_INTERVALS,
        )
        remaining_timeout = max(max(0.0, poll_timeout - elapsed_since_request), min_resume_window)
        confirm_available_polls = 1 if (poll_interval > 0 and elapsed_since_request >= poll_interval) else 2
    else:
        remaining_timeout = poll_timeout
        confirm_available_polls = 2

    last_observed = None

    def _record_poll_status(volume, backup):
        nonlocal last_observed
        volume_status = volume.get("status")
        backup_status = backup.get("status") if backup is not None else None
        state = (volume_status, backup_status)
        if state == last_observed:
            return
        status_label = f"volume={volume_status}"
        if backup_status is not None:
            status_label = f"{status_label}, backup={backup_status}"
        try:
            if not db.update_task(
                task_id, claim_token=token,
                stage="waiting_restore",
                message=f"Waiting for restore of volume {dest_volume_id} ({status_label})",
            ):
                raise ClaimLost
            last_observed = state
        except SQLAlchemyError:
            logger.warning("task %s failed to record polling status; continuing to poll", task_id)

    def _record_transient_error(exc, _count):
        nonlocal last_observed
        state = ("transient_error", exc.code)
        if state == last_observed:
            return
        try:
            if not db.update_task(
                task_id, claim_token=token,
                stage="waiting_restore",
                message=f"Temporary polling error for volume {dest_volume_id} ({exc.code}); continuing to monitor",
            ):
                raise ClaimLost
            last_observed = state
        except SQLAlchemyError:
            logger.warning("task %s failed to record transient polling error; continuing to poll", task_id)

    dest_client.wait_for_restore_status(
        dest_volume_id,
        backup_id=dest_backup_id,
        interval=poll_interval,
        timeout=remaining_timeout,
        confirm_available_polls=confirm_available_polls,
        on_poll=_record_poll_status,
        on_transient_error=_record_transient_error,
    )

    for db_attempt in range(1, DB_COMMIT_MAX_ATTEMPTS + 1):
        try:
            db.complete_task(
                task_id,
                "restore.succeeded",
                claim_token=token,
                actor=task.get("created_by"),
                dest_backup_id=dest_backup_id,
                dest_volume_id=dest_volume_id,
                message=f"Restore completed (volume {dest_volume_id})",
            )
            return
        except SQLAlchemyError:
            if db_attempt == DB_COMMIT_MAX_ATTEMPTS:
                raise
            logger.warning(
                "task %s failed to persist restore completion (attempt %s/%s); retrying",
                task_id, db_attempt, DB_COMMIT_MAX_ATTEMPTS,
            )
            time.sleep(db_attempt)
