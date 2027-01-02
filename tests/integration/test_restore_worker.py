from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, call, patch

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError

from app import db
from app.services.openstack import OpenStackClient, OpenStackError
from app.services.tasks import _elapsed_seconds, _utcnow, process_task
from tests.conftest import csrf_token, set_task_fields


def _create_cluster(name):
    return db.create_cluster(
        name=name,
        auth_url=f"https://{name}.example/v3",
        auth_method="password",
        username="user",
        password="secret",
        project_name="project",
        project_id="",
        user_domain="Default",
        project_domain="Default",
        region="RegionOne",
        verify_ssl=True,
    )


def _find_audit_logs(action, task_id):
    return [
        log
        for log in db.list_audit_logs()
        if log["action"] == action
        and log["resource_type"] == "task"
        and log["resource_id"] == str(task_id)
    ]


def _make_client(cfg, timeout=30):
    client = OpenStackClient(cfg, timeout=timeout)
    client.export_record = Mock()
    client.import_record = Mock()
    client.restore_backup = Mock()
    client.get_volume = Mock()
    client.get_backup = Mock()
    return client


def _fake_clock():
    now = [0.0]

    def monotonic():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    return monotonic, sleep


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_same_cluster_restore_succeeds(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    observed_stages = []
    audit_during_poll = []

    def volume_poll(volume_id):
        assert volume_id == "vol-dest-1"
        with app.app_context():
            observed_stages.append(db.get_task(task_id)["stage"])
            audit_during_poll.append(len(_find_audit_logs("restore.succeeded", task_id)))
        return volumes.pop(0)

    volumes = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = volume_poll
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    openstack_client.assert_called_once()
    client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    client.export_record.assert_not_called()
    client.import_record.assert_not_called()
    assert observed_stages == ["waiting_restore", "waiting_restore", "waiting_restore"]
    assert audit_during_poll == [0, 0, 0]
    assert sleep.call_count == 2

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["dest_backup_id"] == "backup-src-1"
        assert updated["dest_volume_id"] == "vol-dest-1"
        assert updated["restore_requested_at"] is not None
        assert updated["status"] == "succeeded"
        assert updated["stage"] == "succeeded"
        assert updated["finished_at"] is not None
        assert updated["error_code"] is None
        assert updated["error_detail"] is None
        logs = _find_audit_logs("restore.succeeded", task_id)
        assert len(logs) == 1
        assert logs[0]["actor"] == "admin"


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_same_cluster_restore_new_volume_succeeds_after_polling(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id=None,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-new-1"}
    client.get_volume.side_effect = [
        {"id": "vol-new-1", "status": "creating"},
        {"id": "vol-new-1", "status": "restoring-backup"},
        {"id": "vol-new-1", "status": "available"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    client.restore_backup.assert_called_once_with("backup-src-1", volume_id=None)
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["dest_volume_id"] == "vol-new-1"
        assert updated["restore_requested_at"] is not None
        assert updated["status"] == "succeeded"
        assert updated["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_cross_cluster_restore_full_workflow(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        source_id = _create_cluster("source")
        dest_id = _create_cluster("dest")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=source_id,
            dest_cluster_id=dest_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        source_client = _make_client(db.get_cluster(source_id))
        dest_client = _make_client(db.get_cluster(dest_id))

    tracker = Mock()
    source_client.export_record.return_value = {
        "backup_service": "cinder.backup.drivers.ceph.CephBackupDriver",
        "backup_url": "encoded-backup-url",
    }
    dest_client.import_record.return_value = {"id": "backup-dest-1"}
    dest_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    dest_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    dest_client.get_backup.side_effect = [
        {"id": "backup-dest-1", "status": "restoring"},
        {"id": "backup-dest-1", "status": "restoring"},
        {"id": "backup-dest-1", "status": "available"},
    ]
    tracker.attach_mock(source_client.export_record, "source_export")
    tracker.attach_mock(dest_client.import_record, "dest_import")
    tracker.attach_mock(dest_client.restore_backup, "dest_restore")
    tracker.attach_mock(dest_client.get_volume, "dest_get_volume")
    tracker.attach_mock(dest_client.get_backup, "dest_get_backup")
    clients = {source_id: source_client, dest_id: dest_client}
    openstack_client.side_effect = lambda cfg, timeout=30: clients[cfg["id"]]

    process_task(app, task)

    assert tracker.mock_calls == [
        call.source_export("backup-src-1"),
        call.dest_import("cinder.backup.drivers.ceph.CephBackupDriver", "encoded-backup-url"),
        call.dest_restore("backup-dest-1", volume_id="vol-dest-1"),
        call.dest_get_volume("vol-dest-1"),
        call.dest_get_backup("backup-dest-1"),
        call.dest_get_volume("vol-dest-1"),
        call.dest_get_backup("backup-dest-1"),
        call.dest_get_volume("vol-dest-1"),
        call.dest_get_backup("backup-dest-1"),
    ]
    source_client.import_record.assert_not_called()
    source_client.restore_backup.assert_not_called()
    dest_client.export_record.assert_not_called()

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["dest_backup_id"] == "backup-dest-1"
        assert updated["dest_volume_id"] == "vol-dest-1"
        assert updated["restore_requested_at"] is not None
        assert updated["status"] == "succeeded"
        assert updated["stage"] == "succeeded"
        assert updated["finished_at"] is not None
        assert updated["error_code"] is None
        assert updated["error_detail"] is None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_cross_cluster_restore_idempotent_retry_and_resume(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        source_id = _create_cluster("source")
        dest_id = _create_cluster("dest")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=source_id,
            dest_cluster_id=dest_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        attempt_one = db.claim_next_task()
        assert attempt_one["attempts"] == 1
        source_client = _make_client(db.get_cluster(source_id))
        dest_client = _make_client(db.get_cluster(dest_id))

    source_client.export_record.return_value = {
        "backup_service": "cinder.backup.drivers.ceph.CephBackupDriver",
        "backup_url": "encoded-url",
    }
    dest_client.import_record.return_value = {"id": "backup-dest-1"}
    dest_client.restore_backup.side_effect = [
        OpenStackError("temporary outage", code="temp_error", http_status=429, retryable=True),
        {"volume_id": "vol-dest-1"},
    ]
    dest_client.get_backup.side_effect = [
        {"id": "backup-dest-1", "status": "restoring"},
        {"id": "backup-dest-1", "status": "available"},
    ]
    observed_polling_errors = []

    def volume_poll(volume_id):
        with app.app_context():
            row = db.get_task(task_id)
            observed_polling_errors.append((row["error_code"], row["error_detail"]))
        return volumes.pop(0)

    volumes = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    dest_client.get_volume.side_effect = volume_poll
    clients = {source_id: source_client, dest_id: dest_client}
    openstack_client.side_effect = lambda cfg, timeout=30: clients[cfg["id"]]

    process_task(app, attempt_one)

    with app.app_context():
        after_first = db.get_task(task_id)
        assert after_first["status"] == "queued"
        assert after_first["stage"] == "queued"
        assert after_first["error_code"] == "temp_error"
        assert "temporary outage" in after_first["error_detail"]
        assert after_first["dest_backup_id"] == "backup-dest-1"
        assert after_first["restore_requested_at"] is None
        assert after_first["finished_at"] is None
        assert not any(log["action"] == "task.failed" for log in db.list_audit_logs())

        source_client.export_record.reset_mock()
        dest_client.import_record.reset_mock()
        set_task_fields(task_id, available_at=db.text("CURRENT_TIMESTAMP"))
        attempt_two = db.claim_next_task()
        assert attempt_two["id"] == task_id
        assert attempt_two["attempts"] == 2
        assert attempt_two["dest_backup_id"] == "backup-dest-1"

    process_task(app, attempt_two)

    source_client.export_record.assert_not_called()
    dest_client.import_record.assert_not_called()
    assert dest_client.restore_backup.call_count == 2
    assert dest_client.restore_backup.call_args == call("backup-dest-1", volume_id="vol-dest-1")
    assert observed_polling_errors == [(None, None), (None, None)]

    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["dest_backup_id"] == "backup-dest-1"
        assert final["dest_volume_id"] == "vol-dest-1"
        assert final["restore_requested_at"] is not None
        assert final["finished_at"] is not None
        assert final["error_code"] is None
        assert final["error_detail"] is None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert not any(log["action"] == "task.failed" for log in db.list_audit_logs())


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_fails_when_volume_enters_error_restoring(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "error_restoring"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "restore_failed"
        assert "error_restoring" in updated["error_detail"]
        assert updated["attempts"] == 1
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.failed", task_id)) == 1
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_times_out_and_warns_to_check_openstack(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 15
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.return_value = {"id": "vol-dest-1", "status": "restoring-backup"}
    client.get_backup.return_value = {"id": "backup-src-1", "status": "restoring"}
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_timeout"
        assert "may still be running in OpenStack" in updated["error_detail"]
        assert "check" in updated["error_detail"].lower()
        assert updated["attempts"] == 1
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@pytest.mark.parametrize(
    ("volume_statuses", "backup_statuses", "expected_status", "expected_audit"),
    [
        (
            ["available", "restoring-backup", "available"],
            ["restoring", "restoring", "available"],
            "succeeded",
            "restore.succeeded",
        ),
        (
            ["available", "restoring-backup", "error_restoring"],
            ["available", "restoring", "available"],
            "failed",
            "task.failed",
        ),
    ],
)
@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_guards_against_stale_available_status(
    openstack_client, monotonic, sleep, app,
    volume_statuses, backup_statuses, expected_status, expected_audit,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = [{"id": "vol-dest-1", "status": s} for s in volume_statuses]
    client.get_backup.side_effect = [{"id": "backup-src-1", "status": s} for s in backup_statuses]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    assert client.get_volume.call_count == 3
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == expected_status
        assert len(_find_audit_logs(expected_audit, task_id)) == 1
        if expected_status == "failed":
            assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_transient_polling_error_retries_without_reposting(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        OpenStackError("network blip", code="cinder_network", retryable=True),
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["attempts"] == 1
        assert final["restore_requested_at"] is not None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_cross_cluster_transient_polling_error_resumes_without_reposting(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        source_id = _create_cluster("source")
        dest_id = _create_cluster("dest")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=source_id,
            dest_cluster_id=dest_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        source_client = _make_client(db.get_cluster(source_id))
        dest_client = _make_client(db.get_cluster(dest_id))

    source_client.export_record.return_value = {
        "backup_service": "cinder.backup.drivers.ceph.CephBackupDriver",
        "backup_url": "encoded-url",
    }
    dest_client.import_record.return_value = {"id": "backup-dest-1"}
    dest_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    dest_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        OpenStackError("temporary timeout", code="cinder_network", retryable=True),
        {"id": "vol-dest-1", "status": "available"},
    ]
    dest_client.get_backup.side_effect = [
        {"id": "backup-dest-1", "status": "restoring"},
        {"id": "backup-dest-1", "status": "available"},
    ]
    clients = {source_id: source_client, dest_id: dest_client}
    openstack_client.side_effect = lambda cfg, timeout=30: clients[cfg["id"]]

    process_task(app, task)

    source_client.export_record.assert_called_once_with("backup-src-1")
    dest_client.import_record.assert_called_once()
    dest_client.restore_backup.assert_called_once_with("backup-dest-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["attempts"] == 1
        assert final["dest_backup_id"] == "backup-dest-1"
        assert final["restore_requested_at"] is not None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_tolerates_more_than_max_attempts_transient_polling_errors(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 300
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        OpenStackError("net 1", code="cinder_network", retryable=True),
        OpenStackError("net 2", code="keystone_network", retryable=True),
        {"id": "vol-dest-1", "status": "restoring-backup"},
        OpenStackError("net 3", code="cinder_network", retryable=True),
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        OpenStackError("bkp 503", code="cinder_http", http_status=503, retryable=True),
        {"id": "backup-src-1", "status": "restoring"},
        OpenStackError("bkp net", code="cinder_network", retryable=True),
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["attempts"] == 1
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_at_max_attempts_tolerates_transient_polling_errors(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 300
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
            attempts=2,
        )
        task = db.claim_next_task()
        assert task["attempts"] == task["max_attempts"] == 3
        client = _make_client(db.get_cluster(cluster_id))

    client.get_volume.side_effect = [
        OpenStackError("net blip 1", code="cinder_network", retryable=True),
        OpenStackError("net blip 2", code="cinder_network", retryable=True),
        OpenStackError("net blip 3", code="keystone_network", retryable=True),
        OpenStackError("net blip 4", code="cinder_http", http_status=503, retryable=True),
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    client.restore_backup.assert_not_called()
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["attempts"] == 3
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_times_out_after_persistent_retryable_polling_errors(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 30
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = OpenStackError("connection timed out", code="cinder_network", retryable=True)
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_timeout"
        assert updated["attempts"] == 1
        assert "connection timed out" in updated["error_detail"]
        assert "may still be running in OpenStack" in updated["error_detail"]
        assert "check" in updated["error_detail"].lower()
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@pytest.mark.parametrize("status_code", [403, 404])
@patch("app.services.openstack.time.sleep")
@patch("app.services.tasks.OpenStackClient")
def test_restore_fails_immediately_on_non_retryable_polling_error(openstack_client, sleep, app, status_code):
    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    client.get_volume.side_effect = OpenStackError(
        f"HTTP {status_code}", code="cinder_http", http_status=status_code, retryable=False
    )
    openstack_client.side_effect = lambda cfg, timeout=30: client

    process_task(app, task)

    sleep.assert_not_called()
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "cinder_http"
        assert "already accepted" in updated["message"].lower()
        assert "OpenStack" in updated["message"]
        assert updated["attempts"] == 1
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_with_volume_in_use_marks_unverified_without_claiming_failure(
    openstack_client, monotonic, sleep, app, client,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=3,
            created_by="admin",
        )
        attempt_one = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        KeyboardInterrupt("worker restart"),
        {"id": "vol-dest-1", "status": "in-use"},
    ]
    os_client.get_backup.return_value = {"id": "backup-src-1", "status": "available"}
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    with pytest.raises(KeyboardInterrupt):
        process_task(app, attempt_one)

    with app.app_context():
        assert db.recover_interrupted_tasks() == 1
        attempt_two = db.claim_next_task()

    process_task(app, attempt_two)

    os_client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_volume_in_use"
        assert "in-use" in updated["message"]
        assert "OpenStack" in updated["message"]
        assert "failed" not in updated["message"].lower()
        assert "in-use" in updated["error_detail"]
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0

    token = csrf_token(client)
    client.post("/login", data={"username": "admin", "password": "test-password", "csrf_token": token})
    page = client.get("/tasks")
    assert page.status_code == 200
    assert b"unverified" in page.data
    assert b"restore_volume_in_use" in page.data


@pytest.mark.parametrize("backup_case", ["404", "deleting", "deleted"])
@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_backup_removed_when_volume_available_marks_unverified(
    openstack_client, monotonic, sleep, app, backup_case,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.get_volume.return_value = {"id": "vol-dest-1", "status": "available"}
    if backup_case == "404":
        os_client.get_backup.side_effect = OpenStackError(
            "not found", code="cinder_http", http_status=404, retryable=False
        )
    else:
        os_client.get_backup.return_value = {"id": "backup-src-1", "status": backup_case}
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_backup_missing"
        assert "already accepted" in updated["message"].lower()
        assert "OpenStack" in updated["message"]
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_past_timeout_gets_minimum_grace_window_and_succeeds(
    openstack_client, monotonic, sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 7200
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=9000),
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.get_volume.side_effect = [
        OpenStackError("temporary 503", code="cinder_http", http_status=503, retryable=True),
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.return_value = {"id": "backup-src-1", "status": "available"}
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    os_client.restore_backup.assert_not_called()
    assert os_client.get_volume.call_count == 2
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_honors_remaining_timeout_not_full_timeout(openstack_client, monotonic, sleep, app):
    now = [0.0]
    monotonic.side_effect = lambda: now[0]
    sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
    app.config["RESTORE_POLL_TIMEOUT"] = 200
    app.config["OPENSTACK_TIMEOUT"] = 30
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=120),
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.get_volume.return_value = {"id": "vol-dest-1", "status": "restoring-backup"}
    os_client.get_backup.return_value = {"id": "backup-src-1", "status": "restoring"}
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    assert 79.0 <= now[0] <= 81.0
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_timeout"
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_past_timeout_window_includes_openstack_timeout(openstack_client, monotonic, sleep, app):
    now = [0.0]
    monotonic.side_effect = lambda: now[0]
    sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
    app.config["RESTORE_POLL_TIMEOUT"] = 7200
    app.config["OPENSTACK_TIMEOUT"] = 30
    app.config["BACKUP_POLL_INTERVAL"] = 5

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=9000),
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    def slow_then_ok(volume_id):
        calls[0] += 1
        if calls[0] == 1:
            now[0] += 30
            raise OpenStackError("read timed out", code="cinder_network", retryable=True)
        if calls[0] == 2:
            return {"id": volume_id, "status": "restoring-backup"}
        return {"id": volume_id, "status": "available"}

    calls = [0]
    os_client.get_volume.side_effect = slow_then_ok
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    os_client.restore_backup.assert_not_called()
    assert calls[0] == 3
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.tasks.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_requeue_db_error_propagates_and_recovers_without_reposting(
    openstack_client, monotonic, sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        attempt_one = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
        {"id": "backup-src-1", "status": "available"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    with (
        patch("app.services.tasks.db.complete_task", side_effect=OperationalError("COMMIT", {}, Exception("db down"))),
        patch(
            "app.services.tasks.db.requeue_restore_monitoring",
            side_effect=OperationalError("UPDATE", {}, Exception("db still down")),
        ),
        pytest.raises(OperationalError),
    ):
        process_task(app, attempt_one)

    with app.app_context():
        stuck = db.get_task(task_id)
        assert stuck["status"] == "running"
        assert stuck["restore_requested_at"] is not None
        assert db.recover_interrupted_tasks() == 1
        recovered = db.get_task(task_id)
        assert recovered["status"] == "queued"
        attempt_two = db.claim_next_task()

    process_task(app, attempt_two)

    os_client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_stops_as_unverified_after_5_consecutive_401_errors(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep
    app.config["RESTORE_POLL_TIMEOUT"] = 7200

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = OpenStackError(
        "unauthorized", code="keystone_auth", http_status=401, retryable=False
    )
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    assert os_client.get_volume.call_count == 5
    assert sleep.call_count == 4
    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "restore_auth_failed"
        assert "already accepted" in updated["message"].lower()
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_succeeds_when_transient_401_errors_reset_after_successful_poll(
    openstack_client, monotonic, sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    auth_err = OpenStackError("unauthorized", code="keystone_auth", http_status=401, retryable=False)
    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        auth_err, auth_err, auth_err,
        {"id": "vol-dest-1", "status": "restoring-backup"},
        auth_err, auth_err, auth_err,
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    os_client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@pytest.mark.parametrize("audit_action", ["task.failed", "task.unverified"])
def test_fail_task_does_not_overwrite_succeeded_task_or_add_audit_log(app, audit_action):
    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            created_by="admin",
        )
        token = db.claim_next_task()["claim_token"]
        assert db.complete_task(task_id, "restore.succeeded", claim_token=token, actor="admin", message="done") is True
        assert db.fail_task(
            task_id,
            stage="unverified" if audit_action == "task.unverified" else "failed",
            message="late failure",
            claim_token=token,
            error_code="unexpected_error",
            error_detail="late failure",
            audit_action=audit_action,
            actor="admin",
        ) is False

        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["error_code"] is None
        assert final["error_detail"] is None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("task.unverified", task_id)) == 0


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_resumed_after_poll_interval_confirms_available_in_one_poll(
    openstack_client, monotonic, sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        set_task_fields(
            task_id,
            dest_backup_id="backup-src-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10),
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.get_volume.return_value = {"id": "vol-dest-1", "status": "available"}
    os_client.get_backup.return_value = {"id": "backup-src-1", "status": "available"}
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    process_task(app, task)

    assert os_client.get_volume.call_count == 1
    assert sleep.call_count == 0
    with app.app_context():
        assert db.get_task(task_id)["status"] == "succeeded"


def test_utcnow_uses_utc_timezone_and_elapsed_handles_non_utc_offset():
    fixed_utc = datetime(2026, 12, 22, 7, 0, 0, tzinfo=timezone.utc)
    with patch("app.services.tasks.datetime") as mock_dt:
        mock_dt.now.return_value = fixed_utc
        mock_dt.fromisoformat = datetime.fromisoformat
        assert _utcnow() == datetime(2026, 12, 22, 7, 0, 0)
        mock_dt.now.assert_called_once_with(timezone.utc)

        plus_seven = "2026-12-22T13:59:30+07:00"
        assert _elapsed_seconds(plus_seven) == pytest.approx(30.0)


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_continues_polling_when_progress_db_update_fails(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        OpenStackError("net blip", code="cinder_network", retryable=True),
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    real_update = db.update_task

    def flaky_update(tid, **fields):
        if fields.get("stage") == "waiting_restore" and "restore_requested_at" not in fields:
            raise OperationalError("UPDATE tasks", {}, Exception("db connection lost"))
        return real_update(tid, **fields)

    with patch("app.services.tasks.db.update_task", side_effect=flaky_update):
        process_task(app, task)

    os_client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.tasks.time.sleep")
@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_retries_transient_db_error_on_atomic_completion(
    openstack_client, monotonic, os_sleep, task_sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    os_sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    real_complete = db.complete_task
    attempts = [0]

    def flaky_complete(*args, **kwargs):
        attempts[0] += 1
        if attempts[0] < 3:
            raise OperationalError("COMMIT", {}, Exception("db restart"))
        return real_complete(*args, **kwargs)

    with patch("app.services.tasks.db.complete_task", side_effect=flaky_complete):
        process_task(app, task)

    assert attempts[0] == 3
    assert [c.args[0] for c in task_sleep.call_args_list] == [5, 1, 2]
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.tasks.time.sleep")
@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_requeues_monitoring_without_consuming_attempts_on_persistent_db_error(
    openstack_client, monotonic, os_sleep, task_sleep, app,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    os_sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            max_attempts=1,
            created_by="admin",
        )
        attempt_one = db.claim_next_task()
        assert attempt_one["attempts"] == 1
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
        {"id": "backup-src-1", "status": "available"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    with patch(
        "app.services.tasks.db.complete_task",
        side_effect=OperationalError("COMMIT", {}, Exception("db unavailable")),
    ):
        process_task(app, attempt_one)

    with app.app_context():
        queued = db.get_task(task_id)
        assert queued["status"] == "queued"
        assert queued["stage"] == "queued"
        assert queued["attempts"] == 0
        assert queued["restore_requested_at"] is not None
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("task.unverified", task_id)) == 0
        set_task_fields(task_id, available_at=db.text("CURRENT_TIMESTAMP"))
        attempt_two = db.claim_next_task()
        assert attempt_two["attempts"] == 1

    process_task(app, attempt_two)

    os_client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_db_error_never_overwrites_succeeded_task(openstack_client, monotonic, sleep, app):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="vol-dest-1",
            created_by="admin",
        )
        task = db.claim_next_task()
        os_client = _make_client(db.get_cluster(cluster_id))

    os_client.restore_backup.return_value = {"volume_id": "vol-dest-1"}
    os_client.get_volume.side_effect = [
        {"id": "vol-dest-1", "status": "restoring-backup"},
        {"id": "vol-dest-1", "status": "available"},
    ]
    os_client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: os_client

    real_complete = db.complete_task

    def complete_then_crash(*args, **kwargs):
        real_complete(*args, **kwargs)
        raise OperationalError("COMMIT ACK", {}, Exception("lost ack after commit"))

    with patch("app.services.tasks.db.complete_task", side_effect=complete_then_crash):
        process_task(app, task)

    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 0
        assert len(_find_audit_logs("task.unverified", task_id)) == 0


def test_cancel_rejected_when_restore_already_accepted_and_blocks_duplicates(client):
    token = csrf_token(client)
    client.post("/login", data={"username": "admin", "password": "test-password", "csrf_token": token})

    with client.application.app_context():
        cluster_id = _create_cluster("primary")
        idem_key = "restore:backup-src-1:1:new"
        task_id, created = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            idempotency_key=idem_key,
            created_by="admin",
        )
        assert created is True
        set_task_fields(
            task_id,
            status="queued",
            stage="queued",
            dest_backup_id="backup-src-1",
            dest_volume_id="vol-new-1",
            restore_requested_at=datetime.now(timezone.utc).replace(tzinfo=None),
        )
        assert db.cancel_task(task_id) is False
        assert db.get_task(task_id)["status"] == "queued"

    page = client.get("/tasks")
    assert page.status_code == 200
    assert b"Cancel queued task" not in page.data

    page_token = csrf_token(client, "/tasks")
    resp = client.post(f"/tasks/{task_id}/cancel", data={"csrf_token": page_token}, follow_redirects=True)
    assert resp.status_code == 200
    assert b"already accepted" in resp.data.lower()

    with client.application.app_context():
        assert db.get_task(task_id)["status"] == "queued"
        assert len(_find_audit_logs("task.cancelled", task_id)) == 0
        dup_id, dup_created = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            idempotency_key=idem_key,
            created_by="admin",
        )
        assert dup_created is False
        assert dup_id == task_id


@pytest.mark.parametrize("prefilled_volume_id", ["vol-dest-1", None])
@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("app.services.tasks.OpenStackClient")
def test_restore_worker_restart_during_polling_resumes_without_reposting(
    openstack_client, monotonic, sleep, app, prefilled_volume_id,
):
    fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id=prefilled_volume_id,
            max_attempts=3,
            created_by="admin",
        )
        attempt_one = db.claim_next_task()
        client = _make_client(db.get_cluster(cluster_id))

    resolved_volume_id = prefilled_volume_id or "vol-created-1"
    client.restore_backup.return_value = {"volume_id": resolved_volume_id}
    client.get_volume.side_effect = [
        {"id": resolved_volume_id, "status": "restoring-backup"},
        KeyboardInterrupt("worker SIGTERM"),
        {"id": resolved_volume_id, "status": "available"},
        {"id": resolved_volume_id, "status": "available"},
    ]
    client.get_backup.side_effect = [
        {"id": "backup-src-1", "status": "restoring"},
        {"id": "backup-src-1", "status": "available"},
        {"id": "backup-src-1", "status": "available"},
    ]
    openstack_client.side_effect = lambda cfg, timeout=30: client

    with pytest.raises(KeyboardInterrupt):
        process_task(app, attempt_one)

    with app.app_context():
        crashed = db.get_task(task_id)
        assert crashed["status"] == "running"
        assert crashed["stage"] == "waiting_restore"
        assert crashed["dest_volume_id"] == resolved_volume_id
        assert crashed["restore_requested_at"] is not None

        recovered = db.recover_interrupted_tasks()
        assert recovered == 1
        after_recover = db.get_task(task_id)
        assert after_recover["status"] == "queued"
        assert after_recover["stage"] == "queued"
        assert after_recover["restore_requested_at"] is not None
        # Age the timestamp beyond one poll interval to exercise the resumed fast-path.
        older = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=10)
        set_task_fields(task_id, restore_requested_at=older)
        attempt_two = db.claim_next_task()

    process_task(app, attempt_two)

    client.restore_backup.assert_called_once_with("backup-src-1", volume_id=prefilled_volume_id)
    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["dest_volume_id"] == resolved_volume_id
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


def test_waiting_restore_stage_visible_in_tasks_page_and_api(client):
    token = csrf_token(client)
    client.post("/login", data={"username": "admin", "password": "test-password", "csrf_token": token})
    with client.application.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            volume_name="db-data",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
        )
        set_task_fields(
            task_id,
            status="running",
            stage="waiting_restore",
            message="Waiting for restore of volume vol-dest-1 (volume=restoring-backup, backup=restoring)",
        )

    page = client.get("/tasks")
    assert page.status_code == 200
    assert b"waiting_restore" in page.data

    api = client.get("/api/tasks")
    assert api.status_code == 200
    payload = api.get_json()
    matched = [item for item in payload if item["id"] == task_id]
    assert len(matched) == 1
    assert matched[0]["stage"] == "waiting_restore"


def test_alembic_migration_upgrade_and_downgrade_restore_requested_at(tmp_path, monkeypatch):
    db_path = tmp_path / "migration.sqlite3"
    database_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    alembic = AlembicConfig("alembic.ini")
    alembic.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic, "20260731_03")

    engine = create_engine(database_url)
    try:
        cols_before = {col["name"] for col in inspect(engine).get_columns("tasks")}
        assert "restore_requested_at" not in cols_before

        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO tasks (task_type, volume_id, source_backup_id, status, stage) "
                "VALUES ('restore', 'vol-1', 'bkp-1', 'succeeded', 'succeeded')"
            ))

        command.upgrade(alembic, "head")
        cols_after = {col["name"]: col for col in inspect(engine).get_columns("tasks")}
        assert "restore_requested_at" in cols_after
        assert cols_after["restore_requested_at"]["nullable"] is True

        with engine.connect() as conn:
            row = conn.execute(text("SELECT volume_id, restore_requested_at FROM tasks")).one()
            assert row.volume_id == "vol-1"
            assert row.restore_requested_at is None

        command.downgrade(alembic, "20260731_03")
        cols_downgraded = {col["name"] for col in inspect(engine).get_columns("tasks")}
        assert "restore_requested_at" not in cols_downgraded

        command.upgrade(alembic, "head")
        assert "restore_requested_at" in {col["name"] for col in inspect(engine).get_columns("tasks")}
    finally:
        engine.dispose()


@pytest.mark.parametrize("missing_side", ["source", "dest"])
@patch("app.services.tasks.OpenStackClient")
def test_restore_fails_when_cluster_missing(openstack_client, app, missing_side):
    with app.app_context():
        source_id = _create_cluster("source")
        dest_id = _create_cluster("dest")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=source_id,
            dest_cluster_id=dest_id,
            max_attempts=3,
            created_by="admin",
        )
        missing_id = source_id if missing_side == "source" else dest_id
        # Remove the cluster row directly to simulate a vanished cluster on an already queued task.
        from app.db.schema import clusters
        with db.db_cursor() as conn:
            conn.execute(clusters.delete().where(clusters.c.id == missing_id))
        task = db.claim_next_task()

    process_task(app, task)

    openstack_client.assert_not_called()

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "cluster_missing"
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.failed", task_id)) == 1


@patch("app.services.tasks.OpenStackClient")
def test_restore_fails_when_retryable_attempts_exhausted(openstack_client, app):
    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            max_attempts=1,
            created_by="admin",
        )
        task = db.claim_next_task()
        assert task["attempts"] == 1
        assert task["attempts"] == task["max_attempts"]

    openstack_client.return_value.restore_backup.side_effect = OpenStackError(
        "rate limited", code="cinder_http", http_status=429, retryable=True
    )

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "cinder_http"
        assert "rate limited" in updated["error_detail"]
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.failed", task_id)) == 1


@patch("app.services.tasks.OpenStackClient")
def test_restore_fails_immediately_on_non_retryable_openstack_error(openstack_client, app):
    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            dest_volume_id="existing-volume",
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()
        assert task["attempts"] == 1
        assert task["attempts"] < task["max_attempts"]

    openstack_client.return_value.restore_backup.side_effect = OpenStackError(
        "invalid volume", code="cinder_http", http_status=400, retryable=False
    )

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "cinder_http"
        assert "invalid volume" in updated["error_detail"]
        assert updated["finished_at"] is not None
        assert updated["attempts"] == 1
        assert len(_find_audit_logs("task.failed", task_id)) == 1


@patch("app.services.tasks.OpenStackClient")
def test_restore_submission_is_unverified_on_unexpected_exception(openstack_client, app):
    with app.app_context():
        cluster_id = _create_cluster("primary")
        task_id, _ = db.create_task(
            "restore",
            volume_id="vol-src-1",
            source_backup_id="backup-src-1",
            source_cluster_id=cluster_id,
            dest_cluster_id=cluster_id,
            max_attempts=3,
            created_by="admin",
        )
        task = db.claim_next_task()

    openstack_client.return_value.restore_backup.side_effect = RuntimeError("unexpected crash")

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "unverified"
        assert updated["error_code"] == "unexpected_error"
        assert "unexpected crash" in updated["error_detail"]
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.unverified", task_id)) == 1
