from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event
from unittest.mock import Mock, patch

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError

from app import db
from app.services.openstack import OpenStackError
from app.services.tasks import process_task
from scripts.migrate_sqlite_to_postgres import main as import_sqlite
from tests.conftest import csrf_token
from tests.integration.test_restore_worker import _create_cluster, _find_audit_logs
from worker import run_queue


def test_concurrent_submissions_share_one_queue_entry(pg_app):
    start = Barrier(2)

    def enqueue():
        with pg_app.app_context():
            start.wait(timeout=5)
            return db.create_task("restore", idempotency_key="restore:backup:1:new")

    with ThreadPoolExecutor(2) as workers:
        submissions = [workers.submit(enqueue) for _ in range(2)]
        first, second = [submission.result(timeout=10) for submission in submissions]

    assert first[0] == second[0]
    assert {first[1], second[1]} == {True, False}


def test_claim_skips_queued_row_locked_by_another_transaction(pg_app):
    with pg_app.app_context():
        first, _ = db.create_task("restore")
        second, _ = db.create_task("restore")
        with db.db_cursor() as conn:
            conn.execute(text("SELECT id FROM tasks WHERE id = :id FOR UPDATE"), {"id": first})
            with db.worker_claim("restore") as task:
                assert task["id"] == second
                assert db.complete_task(second, "restore.succeeded", claim_token=task["claim_token"])
        with db.worker_claim("restore") as task:
            assert task["id"] == first


def test_restore_queue_does_not_block_backup_and_live_claim_is_not_recovered(pg_app):
    pg_app.config["WORKER_POLL_INTERVAL"] = 0.05
    restore_started, backup_finished, finish_restore, stopping = Event(), Event(), Event(), Event()
    api = Mock()
    api.restore_backup.return_value = {"volume_id": "restored-volume"}
    api.create_backup.return_value = {"id": "new-backup"}
    api.wait_for_backup_status.return_value = {"status": "available", "is_incremental": False}

    def wait_for_restore(*_args, **_kwargs):
        restore_started.set()
        assert finish_restore.wait(timeout=10)

    api.wait_for_restore_status.side_effect = wait_for_restore

    with pg_app.app_context():
        cluster = _create_cluster("primary")
        restore_id, _ = db.create_task(
            "restore", source_backup_id="backup", source_cluster_id=cluster, dest_cluster_id=cluster,
        )

    with patch("app.services.tasks.OpenStackClient", return_value=api), ThreadPoolExecutor(2) as workers:
        restore_worker = workers.submit(run_queue, pg_app, "restore", stopping)

        def complete_task(*args, **kwargs):
            completed = real_complete(*args, **kwargs)
            if args[1] == "backup.succeeded" and completed:
                backup_finished.set()
            return completed

        real_complete = db.complete_task
        with patch("app.services.tasks.db.complete_task", side_effect=complete_task):
            try:
                assert restore_started.wait(timeout=5)
                with pg_app.app_context():
                    assert db.recover_interrupted_tasks() == 0
                    with db.worker_claim("restore") as competing_claim:
                        assert competing_claim is None
                    backup_id, _ = db.create_task("backup", volume_id="source-volume", source_cluster_id=cluster)

                backup_worker = workers.submit(run_queue, pg_app, "backup", stopping)
                assert backup_finished.wait(timeout=5)
                with pg_app.app_context():
                    assert db.get_task(restore_id)["stage"] == "waiting_restore"
                    assert db.get_task(backup_id)["status"] == "succeeded"
            finally:
                stopping.set()
                finish_restore.set()
        restore_worker.result(timeout=5)
        backup_worker.result(timeout=5)

    with pg_app.app_context():
        assert db.get_task(restore_id)["status"] == "succeeded"
    api.restore_backup.assert_called_once()


def test_database_session_loss_recovers_running_task_and_fences_old_worker(pg_app):
    with pg_app.app_context():
        task_id, _ = db.create_task("restore")
        with pytest.raises(OperationalError), db.worker_claim("restore") as stale:
            with db.db_cursor() as conn:
                terminated = conn.scalar(text("""
                    SELECT pg_terminate_backend(pid, 5000)
                    FROM pg_locks
                    WHERE locktype = 'advisory' AND classid = :namespace AND objid = :task_id
                """), {"namespace": db.TASK_LOCK_NAMESPACE, "task_id": task_id})
            assert terminated is True

            with db.worker_claim("restore") as current:
                assert current["id"] == stale["id"]
                assert current["claim_token"] != stale["claim_token"]
                assert current["attempts"] == 2
                old = stale["claim_token"]
                assert not db.update_task(task_id, claim_token=old, stage="waiting_restore")
                assert not db.complete_task(task_id, "restore.succeeded", claim_token=old)
                assert not db.fail_task(task_id, "failed", "late error", claim_token=old)
                assert not db.requeue_restore_monitoring(task_id, "late retry", claim_token=old)
                db.retry_task(task_id, "late retry", claim_token=old)
                assert db.get_task(task_id)["status"] == "running"
                assert db.complete_task(task_id, "restore.succeeded", claim_token=current["claim_token"])

            assert not db.update_task(task_id, claim_token=old, stage="waiting_restore")
            assert not db.update_task(task_id, claim_token=current["claim_token"], stage="waiting_restore")
            assert db.get_task(task_id)["stage"] == "succeeded"
            assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@pytest.mark.parametrize("failure", ["lost_response", "volume_create_error", "save_acceptance_failed"])
def test_restore_submission_from_protection_is_never_replayed(pg_app, failure):
    pg_app.config["TASK_RETRY_BASE_SECONDS"] = 0
    with pg_app.app_context():
        cluster = _create_cluster("primary")
        source_task_id, _ = db.create_task(
            "backup", status="succeeded", source_backup_id="backup", source_cluster_id=cluster,
        )
    client = pg_app.test_client()
    client.post("/login", data={
        "username": "admin", "password": "test-password", "csrf_token": csrf_token(client),
    })
    url = f"/backups/{source_task_id}/restore"
    form = {"dest_cluster_id": cluster, "target_mode": "new", "csrf_token": csrf_token(client, "/backups")}
    assert client.post(url, data=form).status_code == 302

    api = Mock()
    api.restore_backup.return_value = {"volume_id": "created-volume"}
    real_update = db.update_task

    def update_task(task_id, **fields):
        if failure == "save_acceptance_failed" and fields.get("restore_requested_at"):
            raise OperationalError("UPDATE", {}, Exception("database unavailable"))
        return real_update(task_id, **fields)

    if failure == "lost_response":
        api.restore_backup.side_effect = OpenStackError("response lost", code="cinder_network", retryable=True)
    elif failure == "volume_create_error":
        api.restore_backup.side_effect = OpenStackError("volume entered error", code="cinder_http", http_status=400)
    with (
        pg_app.app_context(),
        patch("app.services.tasks.OpenStackClient", return_value=api),
        patch("app.services.tasks.db.update_task", side_effect=update_task),
    ):
        with db.worker_claim("restore") as task:
            task_id = task["id"]
            process_task(pg_app, task)
        if failure == "save_acceptance_failed":
            with db.worker_claim("restore") as resumed:
                process_task(pg_app, resumed)
        assert db.get_task(task_id)["stage"] == "unverified"
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        with db.worker_claim("restore") as task:
            assert task is None
    api.restore_backup.assert_called_once_with("backup", volume_id=None)
    api.wait_for_restore_status.assert_not_called()

    attention = client.get("/backups?tab=attention")
    assert f'action="/backups/{task_id}/delete"'.encode() not in attention.data
    rejected = client.post(f"/backups/{task_id}/delete", data=form, follow_redirects=True)
    assert b"requires confirmation before retrying" in rejected.data

    retry = client.post(url, data=form)
    assert f"confirm_retry={task_id}" in retry.location
    with patch("app.routes.protection.OpenStackClient") as client_factory:
        client_factory.return_value.get_backup.return_value = {"status": "available", "size": 1}
        plan = client.get(retry.location)
        assert f'name="confirmed_retry_task_id" value="{task_id}"'.encode() in plan.data
    with pg_app.app_context(), db.worker_claim("restore") as task:
        assert task is None
    confirmed = client.post(url, data={**form, "confirmed_retry_task_id": task_id})
    assert confirmed.location.endswith("/backups")
    with pg_app.app_context(), db.worker_claim("restore") as task:
        assert task["id"] != task_id


def test_overwrite_retry_keeps_target_and_audits_only_the_consumed_confirmation(pg_app):
    with pg_app.app_context():
        cluster = _create_cluster("primary")
        source_id, _ = db.create_task(
            "backup", status="succeeded", source_cluster_id=cluster, source_backup_id="backup",
        )
        restore_key = f"restore:backup:{cluster}:target-volume"
        old_id, _ = db.create_task("restore", idempotency_key=restore_key)
        with db.worker_claim("restore") as task:
            assert db.fail_task(old_id, "unverified", "Response lost", claim_token=task["claim_token"])
    client = pg_app.test_client()
    client.post("/login", data={
        "username": "admin", "password": "test-password", "csrf_token": csrf_token(client),
    })
    url = f"/backups/{source_id}/restore"
    form = {"dest_cluster_id": cluster, "csrf_token": csrf_token(client, "/backups")}
    overwrite = {
        **form, "target_mode": "existing", "dest_volume_id": "target-volume",
        "confirm_overwrite_volume_id": "target-volume",
    }
    volume = {"id": "target-volume", "name": "Target volume", "status": "available", "size": 2}
    with (
        patch("app.routes.backups.OpenStackClient") as submit_api,
        patch("app.routes.protection.OpenStackClient") as plan_api,
    ):
        submit_api.return_value.get_volume.return_value = volume
        submit_api.return_value.get_backup.return_value = {"size": 1}
        plan_api.return_value.get_backup.return_value = {"status": "available", "size": 1}
        plan_api.return_value.list_volumes.return_value = [volume]

        retry = client.post(url, data=overwrite)
        plan = client.get(retry.location)
        assert b'name="target_mode" value="existing" checked' in plan.data
        assert b'<option value="target-volume" selected>' in plan.data
        assert f'name="confirmed_retry_task_id" value="{old_id}"'.encode() in plan.data

        client.post(url, data={**form, "target_mode": "new", "confirmed_retry_task_id": old_id})
        client.post(url, data={**overwrite, "confirmed_retry_task_id": old_id})

    with pg_app.app_context():
        assert db.get_task(old_id)["idempotency_key"] is None
        audits = [row["details"] for row in db.list_audit_logs() if row["action"] == "restore.queued"]
        assert len(audits) == 2
        assert None in audits
        assert f"overwrite dest_volume_id=target-volume confirmed_retry_task_id={old_id}" in audits



LEGACY_TERMINAL_RESTORES = text("""
    INSERT INTO tasks (task_type, status, stage, attempts, error_code, idempotency_key, restore_requested_at)
    VALUES
      ('restore', 'failed', 'failed', 1, 'cinder_network', 'legacy-network', NULL),
      ('restore', 'failed', 'failed', 1, 'keystone_network', 'legacy-preflight', NULL),
      ('restore', 'failed', 'failed', 2, 'keystone_network', 'legacy-retry', NULL),
      ('restore', 'cancelled', 'cancelled', 1, 'cinder_network', 'legacy-cancelled', NULL),
      ('restore', 'cancelled', 'cancelled', 0, NULL, 'legacy-never-started', NULL),
      ('restore', 'failed', 'failed', 3, 'restore_failed', 'legacy-accepted', CURRENT_TIMESTAMP),
      ('restore', 'failed', 'unverified', 2, 'restore_timeout', 'legacy-unverified', CURRENT_TIMESTAMP),
      ('restore', 'succeeded', 'succeeded', 2, NULL, 'legacy-succeeded', CURRENT_TIMESTAMP),
      ('restore', 'failed', 'failed', 2, 'cinder_network', NULL, NULL)
""")


def _assert_legacy_terminal_restores():
    all_rows = db.list_tasks(task_type="restore")
    rows = {row["idempotency_key"]: row for row in all_rows}
    for key in ("legacy-network", "legacy-retry", "legacy-cancelled"):
        row = rows[key]
        assert row["status"] == "failed"
        assert row["stage"] == "unverified"
        assert row["restore_submission_started"] is True
        assert row["restore_requested_at"] is None
        assert db.create_task("restore", idempotency_key=key) == (row["id"], False)
    for key, expected in {
        "legacy-preflight": ("failed", "failed"),
        "legacy-never-started": ("cancelled", "cancelled"),
        "legacy-accepted": ("failed", "failed"),
        "legacy-unverified": ("failed", "unverified"),
        "legacy-succeeded": ("succeeded", "succeeded"),
    }.items():
        row = rows[key]
        assert (row["status"], row["stage"]) == expected
        assert row["restore_submission_started"] is False
        assert (row["restore_requested_at"] is not None) == (
            key in {"legacy-accepted", "legacy-unverified", "legacy-succeeded"}
        )
    assert any(
        row["idempotency_key"] is None and row["status"] == "failed" and row["stage"] == "failed"
        and row["error_code"] == "cinder_network" and not row["restore_submission_started"]
        for row in all_rows
    )


def test_legacy_restore_upgrade_preserves_monitoring_and_fences_ambiguous_rows(pg_app):
    cfg = AlembicConfig("alembic.ini")
    command.downgrade(cfg, "20261224_05")
    with pg_app.app_context():
        cluster = _create_cluster("primary")
        with db.db_cursor() as conn:
            legacy = conn.execute(text("""
                INSERT INTO tasks (task_type, status, stage, attempts, source_cluster_id, dest_cluster_id,
                                   source_backup_id, dest_volume_id, restore_requested_at)
                VALUES
                  ('restore', 'running', 'restoring', 1, :cluster, :cluster, 'backup', NULL, NULL),
                  ('restore', 'running', 'waiting_restore', 1, :cluster, :cluster, 'backup', 'accepted', now()),
                  ('restore', 'queued', 'queued', 0, :cluster, :cluster, 'backup', NULL, NULL)
                RETURNING id
            """), {"cluster": cluster}).scalars().all()
            conn.execute(LEGACY_TERMINAL_RESTORES)
    command.upgrade(cfg, "head")

    api = Mock()
    api.restore_backup.return_value = {"volume_id": "new-volume"}
    with pg_app.app_context(), patch("app.services.tasks.OpenStackClient", return_value=api):
        for expected_id in legacy:
            with db.worker_claim("restore") as task:
                assert task["id"] == expected_id
                process_task(pg_app, task)

        assert db.get_task(legacy[0])["stage"] == "unverified"
        assert db.get_task(legacy[1])["message"] == "Restore completed (volume accepted)"
        _assert_legacy_terminal_restores()
        assert db.get_task(legacy[2])["status"] == "succeeded"
    api.restore_backup.assert_called_once_with("backup", volume_id=None)
    assert [poll.args[0] for poll in api.wait_for_restore_status.call_args_list] == ["accepted", "new-volume"]


def test_legacy_sqlite_import_fences_attempted_restore(pg_app, tmp_path, monkeypatch):
    source_url = f"sqlite:///{tmp_path / 'old.sqlite3'}"
    monkeypatch.setenv("DATABASE_URL", source_url)
    command.upgrade(AlembicConfig("alembic.ini"), "20261224_05")
    source = create_engine(source_url)
    with source.begin() as conn:
        conn.execute(text("""
            INSERT INTO tasks (task_type, status, stage, attempts, error_code, idempotency_key)
            VALUES ('restore', 'queued', 'queued', 1, NULL, NULL),
                   ('restore', 'queued', 'queued', 0, NULL, NULL)
        """))
        conn.execute(LEGACY_TERMINAL_RESTORES)
    source.dispose()
    with pg_app.app_context(), db.db_cursor() as conn:
        conn.execute(text("DELETE FROM users"))
    monkeypatch.setattr("sys.argv", [
        "migrate_sqlite_to_postgres.py", "--source", source_url, "--target", pg_app.config["DATABASE_URL"],
    ])

    import_sqlite()

    with pg_app.app_context():
        assert db.get_task(1)["restore_submission_started"] is True
        assert db.get_task(2)["restore_submission_started"] is False
        _assert_legacy_terminal_restores()
