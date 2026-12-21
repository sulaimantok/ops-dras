from unittest.mock import Mock, call, patch

import pytest

from app import db
from app.services.openstack import OpenStackError
from app.services.tasks import process_task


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


@patch("app.services.tasks.OpenStackClient")
def test_same_cluster_restore_succeeds(openstack_client, app):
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

    client = openstack_client.return_value
    client.restore_backup.return_value = {"volume_id": "vol-dest-1"}

    process_task(app, task)

    openstack_client.assert_called_once()
    client.restore_backup.assert_called_once_with("backup-src-1", volume_id="vol-dest-1")
    client.export_record.assert_not_called()
    client.import_record.assert_not_called()

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["dest_backup_id"] == "backup-src-1"
        assert updated["dest_volume_id"] == "vol-dest-1"
        assert updated["status"] == "succeeded"
        assert updated["stage"] == "succeeded"
        assert updated["finished_at"] is not None
        assert updated["error_code"] is None
        assert updated["error_detail"] is None
        logs = _find_audit_logs("restore.succeeded", task_id)
        assert len(logs) == 1
        assert logs[0]["actor"] == "admin"


@patch("app.services.tasks.OpenStackClient")
def test_cross_cluster_restore_full_workflow(openstack_client, app):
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

    tracker = Mock()
    source_client = Mock()
    dest_client = Mock()
    source_client.export_record.return_value = {
        "backup_service": "cinder.backup.drivers.ceph.CephBackupDriver",
        "backup_url": "encoded-backup-url",
    }
    dest_client.import_record.return_value = {"id": "backup-dest-1"}
    dest_client.restore_backup.return_value = {"volume_id": "vol-restored-1"}
    tracker.attach_mock(source_client, "source")
    tracker.attach_mock(dest_client, "dest")
    clients = {source_id: source_client, dest_id: dest_client}
    openstack_client.side_effect = lambda cfg, timeout=30: clients[cfg["id"]]

    process_task(app, task)

    assert tracker.mock_calls == [
        call.source.export_record("backup-src-1"),
        call.dest.import_record("cinder.backup.drivers.ceph.CephBackupDriver", "encoded-backup-url"),
        call.dest.restore_backup("backup-dest-1", volume_id="vol-dest-1"),
    ]
    source_client.import_record.assert_not_called()
    source_client.restore_backup.assert_not_called()
    dest_client.export_record.assert_not_called()

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["dest_backup_id"] == "backup-dest-1"
        assert updated["dest_volume_id"] == "vol-restored-1"
        assert updated["status"] == "succeeded"
        assert updated["stage"] == "succeeded"
        assert updated["finished_at"] is not None
        assert updated["error_code"] is None
        assert updated["error_detail"] is None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1


@patch("app.services.tasks.OpenStackClient")
def test_cross_cluster_restore_idempotent_retry_and_resume(openstack_client, app):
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

    source_client = Mock()
    dest_client = Mock()
    source_client.export_record.return_value = {
        "backup_service": "cinder.backup.drivers.ceph.CephBackupDriver",
        "backup_url": "encoded-url",
    }
    dest_client.import_record.return_value = {"id": "backup-dest-1"}
    dest_client.restore_backup.side_effect = [
        OpenStackError("temporary outage", code="temp_error", http_status=503, retryable=True),
        {"volume_id": "vol-dest-1"},
    ]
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
        assert after_first["finished_at"] is None
        assert not any(log["action"] == "task.failed" for log in db.list_audit_logs())

        source_client.export_record.reset_mock()
        dest_client.import_record.reset_mock()
        # Bypass the backoff window so the second attempt can be claimed immediately.
        db.update_task(task_id, available_at=db.text("CURRENT_TIMESTAMP"))
        attempt_two = db.claim_next_task()
        assert attempt_two["id"] == task_id
        assert attempt_two["attempts"] == 2
        assert attempt_two["dest_backup_id"] == "backup-dest-1"

    process_task(app, attempt_two)

    source_client.export_record.assert_not_called()
    dest_client.import_record.assert_not_called()
    assert dest_client.restore_backup.call_count == 2
    assert dest_client.restore_backup.call_args == call("backup-dest-1", volume_id="vol-dest-1")

    with app.app_context():
        final = db.get_task(task_id)
        assert final["status"] == "succeeded"
        assert final["stage"] == "succeeded"
        assert final["dest_backup_id"] == "backup-dest-1"
        assert final["dest_volume_id"] == "vol-dest-1"
        assert final["finished_at"] is not None
        assert final["error_code"] is None
        assert final["error_detail"] is None
        assert len(_find_audit_logs("restore.succeeded", task_id)) == 1
        assert not any(log["action"] == "task.failed" for log in db.list_audit_logs())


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
        db.delete_cluster(source_id if missing_side == "source" else dest_id)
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
        "gateway timeout", code="cinder_http", http_status=504, retryable=True
    )

    process_task(app, task)

    with app.app_context():
        updated = db.get_task(task_id)
        assert updated["status"] == "failed"
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "cinder_http"
        assert "gateway timeout" in updated["error_detail"]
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
def test_restore_fails_on_unexpected_exception(openstack_client, app):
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
        assert updated["stage"] == "failed"
        assert updated["error_code"] == "unexpected_error"
        assert "unexpected crash" in updated["error_detail"]
        assert updated["finished_at"] is not None
        assert len(_find_audit_logs("task.failed", task_id)) == 1
