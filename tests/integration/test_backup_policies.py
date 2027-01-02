from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import secrets
from threading import Barrier, Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from werkzeug.exceptions import Conflict

from app import db
from app.db.schema import (
    backup_schedules, notification_channels, notification_deliveries, retention_deletions, retention_policies, tasks,
)
from app.services.backup_retention import RECONCILE_DELAY, inspect_cluster, run_retention
from app.services.backup_scheduler import enqueue_due, utcnow
from app.services.failure_notifications import deliver_next
from app.services.openstack import OpenStackError

NOW = datetime(2027, 1, 1, 12, 24, 37)
VOLUME = "498913d3-e092-44f2-84bc-93d40fda8892"


def _schedule(*, age=3, copies=2):
    cluster_id = db.create_cluster(name="Example")
    with db.db_cursor() as conn:
        policy = conn.scalar(retention_policies.insert().values(
            name="Policy", max_age_days=age, max_copies=copies,
        ).returning(retention_policies.c.id))
        schedule = conn.scalar(backup_schedules.insert().values(
            name="Hourly", cluster_id=cluster_id, volume_id=VOLUME, volume_name="Example disk",
            cron_utc="0 * * * *", enabled=True, next_run_at=NOW - timedelta(days=2), backup_mode="automatic",
            retention_policy_id=policy,
        ).returning(backup_schedules.c.id))
    return cluster_id, schedule


def _completed(cluster, backup_id, age, schedule=None, parent=None):
    with db.db_cursor() as conn:
        return conn.scalar(tasks.insert().values(
            task_type="backup", status="succeeded", stage="succeeded", source_cluster_id=cluster,
            volume_id=VOLUME, source_backup_id=backup_id, schedule_id=schedule, parent_backup_id=parent,
            finished_at=NOW - timedelta(days=age),
        ).returning(tasks.c.id))


def _channel(kind, enabled=True):
    with db.db_cursor() as conn:
        return conn.scalar(notification_channels.insert().values(
            name=kind, kind=kind, enabled=enabled, encrypted_config=db._credential_cipher(True).encrypt("{}"),
        ).returning(notification_channels.c.id))


class FakeCinder:
    def __init__(self, parents, *, hold=None, statuses=None, scope=("https://cinder.example/v3/proj-a", "proj-a")):
        self.parents = parents.copy()
        self.hold = hold
        self.statuses = (statuses or {}).copy()
        self.scope = scope
        self.deletes = []

    def get_scope(self):
        return self.scope

    def list_backups(self, volume_id):
        assert volume_id == VOLUME
        return [self.get_backup(backup) for backup in self.parents]

    def list_backups_strict(self, volume_id):
        return self.list_backups(volume_id)

    def get_backup(self, backup):
        if self.hold:
            entered, released = self.hold
            entered.set()
            assert released.wait(10)
        if backup not in self.parents:
            raise OpenStackError("Missing backup", code="cinder_http", http_status=404)
        return {
            "id": backup, "volume_id": VOLUME, "status": self.statuses.get(backup, "available"),
            "has_dependent_backups": backup in self.parents.values(),
        }

    def delete_backup(self, backup):
        assert backup not in self.parents.values()
        self.deletes.append(backup)
        del self.parents[backup]

    def restore(self, backup):
        chain = [backup]
        while self.parents[backup] is not None:
            backup = self.parents[backup]
            chain.append(backup)
        return chain


def test_scheduler_admits_one_slot_with_two_workers_and_restarts(pg_app):
    with pg_app.app_context():
        _, schedule = _schedule()
    barrier = Barrier(2)

    def tick():
        with pg_app.app_context():
            barrier.wait(timeout=10)
            return enqueue_due(now=NOW)

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(lambda _: tick(), range(2))) == [0, 1]
    with pg_app.app_context():
        slot = NOW.replace(minute=0, second=0, microsecond=0)
        with db.db_cursor() as conn:
            row = conn.execute(select(tasks).where(tasks.c.schedule_id == schedule)).mappings().one()
            assert row["scheduled_for_utc"] == slot
            assert row["volume_id"] == VOLUME
            assert row["status"] == "queued"
            conn.execute(tasks.update().where(tasks.c.id == row["id"]).values(status="cancelled"))
            conn.execute(backup_schedules.update().values(next_run_at=slot))
        assert enqueue_due(now=NOW) == 0
        assert enqueue_due(now=NOW + timedelta(hours=1)) == 1


def test_retention_holds_chain_and_manual_backups(pg_app, caplog):
    caplog.set_level("INFO", logger="app.services.backup_retention")
    with pg_app.app_context():
        cluster, schedule = _schedule()
        parent_task = _completed(cluster, "parent", 8, schedule)
        child_task = _completed(cluster, "child", 1, schedule, "parent")
        _completed(cluster, "manual", 9)
        cinder = FakeCinder({"parent": None, "child": "parent", "manual": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        assert cinder.restore("child") == ["child", "parent"]
        when = NOW + timedelta(days=5)
        with db.db_cursor() as conn:
            conn.execute(backup_schedules.update().values(enabled=False))
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 0
        assert cinder.restore("child") == ["child", "parent"]
        _completed(cluster, "newest", 0, schedule)
        cinder.parents["newest"] = None
        assert inspect_cluster(cluster, now=when, client=cinder) == 1
        assert f"task {child_task} backup child" in caplog.text
        assert cinder.deletes == []
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 1
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 0
        assert cinder.deletes == ["child"]
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 1
        assert cinder.deletes == ["child"]
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 0
        assert cinder.deletes == ["child", "parent"]
        assert inspect_cluster(cluster, now=when, apply=True, client=cinder) == 0
        assert cinder.deletes == ["child", "parent"]
        assert "manual" in cinder.parents
        assert db.get_task(parent_task)["status"] == "succeeded"
        assert [point["source_backup_id"] for point in db.list_recovery_points()] == ["newest", "manual"]


def test_retention_count_and_policy_change_before_expiry(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule(age=None, copies=1)
        _completed(cluster, "new", 1, schedule)
        _completed(cluster, "old", 2, schedule)
        cinder = FakeCinder({"new": None, "old": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        with db.db_cursor() as conn:
            conn.execute(retention_policies.update().values(max_copies=2))
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        assert cinder.deletes == []
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None


def test_restore_admission_and_retention_intent_serialize(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        restore, _ = db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")
        cinder = FakeCinder({"old": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        assert db.cancel_task(restore)

    entered, released = Event(), Event()
    cinder.hold = entered, released

    def retention():
        with pg_app.app_context():
            return inspect_cluster(cluster, now=NOW, apply=True, client=cinder)

    def admit_restore():
        with pg_app.app_context():
            return db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")

    with ThreadPoolExecutor(2) as workers:
        purge = workers.submit(retention)
        try:
            assert entered.wait(5)
            restore, created = workers.submit(admit_restore).result(timeout=3)
            assert created
        finally:
            released.set()
        assert purge.result(timeout=10) == 0

    with pg_app.app_context():
        assert db.cancel_task(restore)
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        withdrawn_restore, created = admit_restore()
        assert created
        assert db.cancel_task(withdrawn_restore)
        assert "retention.skipped" in {row["action"] for row in db.list_audit_logs()}
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        cinder.delete_backup = Mock(side_effect=OpenStackError("Unknown", code="cinder_network"))
        inspect_cluster(cluster, now=NOW, apply=True, client=cinder)
        with pytest.raises(Conflict):
            admit_restore()
    assert cinder.deletes == []


def test_retention_fails_closed_and_recovers_after_delete_response_is_lost(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        cinder = FakeCinder({"old": None, "new": None})
        details = cinder.get_backup("old")
        del details["has_dependent_backups"]
        cinder.list_backups = Mock(return_value=[details, cinder.get_backup("new")])
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        assert cinder.deletes == []
        del cinder.list_backups

        restore, _ = db.create_task(
            "restore", source_cluster_id=cluster, source_backup_id="old", idempotency_key="restore:old",
        )
        with db.worker_claim("restore") as claim:
            assert db.fail_task(restore, "unverified", "Result unknown", claim_token=claim["claim_token"])
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        with db.db_cursor() as conn:
            conn.execute(tasks.update().where(tasks.c.id == restore).values(idempotency_key=None))

        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        delete = cinder.delete_backup

        def lose_response(backup_id):
            delete(backup_id)
            raise OpenStackError("Connection lost", code="cinder_network", retryable=True)

        cinder.delete_backup = lose_response
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        with pytest.raises(Conflict):
            db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")
        assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
        assert cinder.deletes == ["old"]
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) == NOW


@pytest.mark.parametrize(
    "outcome", ["preview", "rejected", "catalog_missing", "tls_ambiguous", "ambiguous", "http_500"],
)
def test_intent_releases_restore_when_backup_is_available(pg_app, outcome):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        cinder = FakeCinder({"old": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        error = {
            "preview": AssertionError("preview cannot send DELETE"),
            "rejected": OpenStackError("Rejected", code="cinder_http", http_status=403),
            "catalog_missing": OpenStackError("No catalog", code="cinder_catalog_missing"),
            "tls_ambiguous": OpenStackError("TLS failed", code="tls_verification_failed"),
            "ambiguous": OpenStackError("Unknown", code="cinder_network"),
            "http_500": OpenStackError("Server error", code="cinder_http", http_status=500),
        }[outcome]
        delete = Mock(side_effect=error)
        cinder.delete_backup = delete
        inspect_cluster(cluster, now=NOW, apply=outcome != "preview", client=cinder)
        if outcome in {"tls_ambiguous", "ambiguous", "http_500"}:
            inspect_cluster(cluster, now=NOW, apply=False, client=cinder)
            with pytest.raises(Conflict):
                db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")
            inspect_cluster(cluster, now=NOW + RECONCILE_DELAY, apply=False, client=cinder)
            assert delete.call_count == 1
            with db.db_cursor() as conn:
                row = conn.execute(select(retention_deletions)).mappings().first()
                assert row is not None
                assert row["deleted_at"] is None
            with pytest.raises(Conflict):
                db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")
            return
        assert delete.call_count == int(outcome != "preview")
        assert db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")[1]
        action = {
            "preview": "skipped", "rejected": "rejected", "catalog_missing": "rejected",
        }[outcome]
        assert f"retention.{action}" in {row["action"] for row in db.list_audit_logs()}


def test_unsent_intent_allows_restore_while_cluster_busy(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        old_task = _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        cinder = FakeCinder({"old": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        busy_id, _ = db.create_task("backup", volume_id=VOLUME, source_cluster_id=cluster)
        assert busy_id
        restore_id, created = db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")
        assert created and restore_id
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None
        assert any(
            row["action"] == "retention.skipped" and row["resource_id"] == str(old_task)
            for row in db.list_audit_logs()
        )


def test_delete_commits_attempted_at_on_unexpected_exception(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        cinder = FakeCinder({"old": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        cinder.delete_backup = Mock(side_effect=RuntimeError("boom"))
        with pytest.raises(RuntimeError, match="boom"):
            inspect_cluster(cluster, now=NOW, apply=True, client=cinder)
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.attempted_at)) == NOW
        with pytest.raises(Conflict):
            db.create_task("restore", source_cluster_id=cluster, source_backup_id="old")


def test_404_requires_inventory_confirmation_and_warns_on_error_states(pg_app, caplog):
    caplog.set_level("WARNING", logger="app.services.backup_retention")
    with pg_app.app_context():
        cluster, schedule = _schedule()
        old_task = _completed(cluster, "old", 8, schedule)
        _completed(cluster, "new", 1, schedule)
        cinder = FakeCinder({"old": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1

        # DELETE returns 404 while volume inventory still fails: keep marker indeterminate.
        cinder.delete_backup = Mock(side_effect=OpenStackError("Not found", code="cinder_http", http_status=404))
        cinder.list_backups = Mock(side_effect=[
            [cinder.get_backup("old"), cinder.get_backup("new")],
            OpenStackError("Inventory down", code="cinder_network"),
        ])
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None

        # get_backup returns 404 while list_backups fails or still contains backup: do not mark deleted.
        real_get = cinder.get_backup
        cinder.get_backup = Mock(side_effect=OpenStackError("Not found", code="cinder_http", http_status=404))
        cinder.list_backups = Mock(side_effect=OpenStackError("Inventory down", code="cinder_network"))
        assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
        cinder.list_backups = Mock(return_value=[{"id": "old", "volume_id": VOLUME, "status": "available"}])
        assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None

        # deleting, error, and error_deleting leave the marker intact; error states emit safe warning.
        cinder.get_backup = real_get
        cinder.list_backups = Mock(return_value=[{"id": "old", "volume_id": VOLUME, "status": "deleting"}])
        cinder.statuses["old"] = "deleting"
        assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
        for bad_state in ("error", "error_deleting"):
            caplog.clear()
            cinder.statuses["old"] = bad_state
            cinder.list_backups = Mock(return_value=[{"id": "old", "volume_id": VOLUME, "status": bad_state}])
            assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
            assert f"in {bad_state} state for task {old_task} backup old" in caplog.text
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None

        # Once get_backup returns 404 AND list_backups succeeds without backup ID, finalize deleted_at.
        del cinder.parents["old"]
        del cinder.list_backups
        assert inspect_cluster(cluster, now=NOW, apply=False, client=cinder) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) == NOW


def test_ambiguous_delete_does_not_block_another_expiration(pg_app):
    with pg_app.app_context():
        cluster, schedule = _schedule()
        for backup, age in (("new", 1), ("middle", 5), ("old", 8)):
            _completed(cluster, backup, age, schedule)
        cinder = FakeCinder({"old": None, "middle": None, "new": None})
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        delete = cinder.delete_backup
        cinder.delete_backup = Mock(side_effect=OpenStackError("Unknown", code="cinder_network"))
        inspect_cluster(cluster, now=NOW, apply=True, client=cinder)
        cinder.delete_backup = delete
        assert inspect_cluster(cluster, now=NOW, apply=True, client=cinder) == 1
        inspect_cluster(cluster, now=NOW, apply=True, client=cinder)
        assert cinder.deletes == ["old"]


def test_scheduler_skips_active_manual_backup_and_slow_previous_slot(pg_app, caplog):
    caplog.set_level("INFO", logger="app.services.backup_scheduler")
    with pg_app.app_context():
        cluster, schedule = _schedule()
        key = f"backup:{cluster}:{VOLUME}"
        manual_id, _ = db.create_task("backup", volume_id=VOLUME, source_cluster_id=cluster, idempotency_key=key)
        assert enqueue_due(now=NOW) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(backup_schedules.c.next_run_at)) == NOW - timedelta(days=2)
        assert db.cancel_task(manual_id)
        # Deferred schedule runs its newest due slot once the manual backup finishes.
        assert enqueue_due(now=NOW) == 1
        with db.worker_claim("backup") as claimed:
            assert claimed["schedule_id"] == schedule
            caplog.clear()
            assert enqueue_due(now=NOW + timedelta(hours=1)) == 0
            assert f"Backup schedule {schedule} skipped" in caplog.text
            assert db.create_task(
                "backup", volume_id=VOLUME, source_cluster_id=cluster, idempotency_key=key,
            ) == (claimed["id"], False)
        with db.db_cursor() as conn:
            assert conn.scalar(select(backup_schedules.c.next_run_at)) == NOW.replace(
                minute=0, second=0, microsecond=0,
            ) + timedelta(hours=2)


def test_scheduler_defers_colliding_schedule_and_avoids_limit_50_starvation(pg_app, caplog):
    caplog.set_level("INFO", logger="app.services.backup_scheduler")
    sunday = datetime(2027, 1, 3, 0, 0, 5)
    with pg_app.app_context():
        cluster_id = db.create_cluster(name="Collision cluster")
        with db.db_cursor() as conn:
            daily_id = conn.scalar(backup_schedules.insert().values(
                name="Daily", cluster_id=cluster_id, volume_id=VOLUME, volume_name="Disk",
                cron_utc="0 0 * * *", enabled=True, next_run_at=sunday, backup_mode="incremental",
            ).returning(backup_schedules.c.id))
            weekly_id = conn.scalar(backup_schedules.insert().values(
                name="Weekly", cluster_id=cluster_id, volume_id=VOLUME, volume_name="Disk",
                cron_utc="0 0 * * 0", enabled=True, next_run_at=sunday, backup_mode="full",
            ).returning(backup_schedules.c.id))
        # Daily runs first; weekly sees daily active, keeps next_run_at, and logs deferral.
        assert enqueue_due(now=sunday) == 1
        assert f"Backup schedule {weekly_id} deferred" in caplog.text
        with db.db_cursor() as conn:
            rows = {
                row["id"]: row for row in conn.execute(select(backup_schedules)).mappings()
            }
            assert rows[daily_id]["next_run_at"] == datetime(2027, 1, 4, 0, 0)
            assert rows[weekly_id]["next_run_at"] == sunday
        # While daily is still running 30 minutes later, weekly stays deferred (single newest slot waits).
        later = sunday + timedelta(minutes=30)
        assert enqueue_due(now=later) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(backup_schedules.c.next_run_at).where(backup_schedules.c.id == weekly_id)) == sunday
        with db.worker_claim("backup") as daily_task:
            assert daily_task["schedule_id"] == daily_id
            assert db.complete_task(daily_task["id"], "backup.succeeded", claim_token=daily_task["claim_token"])
        # Once daily finishes, weekly queues its single Sunday 00:00 slot and advances to next Sunday.
        assert enqueue_due(now=later) == 1
        with db.db_cursor() as conn:
            weekly_task = conn.execute(select(tasks).where(tasks.c.schedule_id == weekly_id)).mappings().one()
            assert weekly_task["scheduled_for_utc"] == datetime(2027, 1, 3, 0, 0)
            assert conn.scalar(select(backup_schedules.c.next_run_at).where(backup_schedules.c.id == weekly_id)) == (
                datetime(2027, 1, 10, 0, 0)
            )
        assert db.cancel_task(weekly_task["id"])

        # 55 deferred schedules blocked by a manual backup must not starve a schedule on another volume.
        other_vol = str(uuid4())
        db.create_task("backup", volume_id=VOLUME, source_cluster_id=cluster_id)
        with db.db_cursor() as conn:
            for idx in range(55):
                conn.execute(backup_schedules.insert().values(
                    name=f"Blocked-{idx}", cluster_id=cluster_id, volume_id=VOLUME, volume_name="Blocked",
                    cron_utc="0 * * * *", enabled=True, next_run_at=sunday - timedelta(hours=1), backup_mode="full",
                ))
            free_id = conn.scalar(backup_schedules.insert().values(
                name="Free", cluster_id=cluster_id, volume_id=other_vol, volume_name="Free disk",
                cron_utc="0 * * * *", enabled=True, next_run_at=sunday, backup_mode="full",
            ).returning(backup_schedules.c.id))
        assert enqueue_due(now=later) == 1
        with db.db_cursor() as conn:
            assert conn.scalar(select(tasks.c.schedule_id).where(tasks.c.volume_id == other_vol)) == free_id


def test_retention_isolates_clusters(pg_app, monkeypatch, caplog):
    with pg_app.app_context():
        cluster, _ = _schedule()
        other = db.create_cluster(name="Other")
        with db.db_cursor() as conn:
            policy_id = conn.scalar(select(retention_policies.c.id))
            conn.execute(backup_schedules.insert().values(
                name="Other schedule", cluster_id=other, volume_id=VOLUME, volume_name="Other disk",
                cron_utc="0 * * * *", backup_mode="full", next_run_at=NOW, retention_policy_id=policy_id,
            ))
        visit = Mock(side_effect=[ValueError("fixture-secret"), 0])
        with monkeypatch.context() as patch:
            patch.setattr("app.services.backup_retention.inspect_cluster", visit)
            run_retention()
        assert {call.args[0] for call in visit.call_args_list} == {cluster, other}
        assert "ValueError" in caplog.text
        assert "fixture-secret" not in caplog.text


def test_sqlite_policy_screen_is_read_only(app):
    client = app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, role="admin", username="admin", csrf_token="test-token")
    page = client.get("/backup-policies")
    assert b"Backup policies require PostgreSQL" in page.data
    assert b"Create policy" not in page.data
    assert client.post("/backup-policies/retention", data={"csrf_token": "test-token"}).status_code == 409
    with app.app_context(), db.db_cursor() as conn:
        assert conn.execute(select(retention_policies)).first() is None


def test_volume_coverage_and_latest_exclude_retained_points(pg_app, monkeypatch):
    client = pg_app.test_client()
    with client.session_transaction() as session:
        session.update(user_id=1, role="admin", username="admin")
    with pg_app.app_context():
        cluster, schedule = _schedule()
        older_id = _completed(cluster, "older-copy", 2, schedule)
        latest_id = _completed(cluster, "latest-copy", 1, schedule)
        fake = Mock()
        fake.list_volumes.return_value = [{"id": VOLUME, "name": "Coverage fixture", "size": 1, "status": "available"}]
        monkeypatch.setattr("app.routes.volumes.OpenStackClient", Mock(return_value=fake))
        with_backup = f"/volumes?cluster_id={cluster}&coverage=with_backup"
        without_backup = f"/volumes?cluster_id={cluster}&coverage=without_backup"
        assert b"Coverage fixture" in client.get(with_backup).data
        assert b"Coverage fixture" not in client.get(without_backup).data
        assert db.latest_backups_for_volumes(cluster, [VOLUME])[VOLUME]["id"] == latest_id
        assert db.backup_stats_for_volumes(cluster, [VOLUME])[VOLUME]["count"] == 2
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster, backup_id="latest-copy", task_id=latest_id, deleted_at=NOW,
            ))
        assert db.latest_backups_for_volumes(cluster, [VOLUME])[VOLUME]["id"] == older_id
        assert db.backup_stats_for_volumes(cluster, [VOLUME])[VOLUME]["count"] == 1
        assert b"Coverage fixture" in client.get(with_backup).data
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster, backup_id="older-copy", task_id=older_id, deleted_at=NOW,
            ))
        assert db.latest_backups_for_volumes(cluster, [VOLUME]) == {}
        assert db.backup_stats_for_volumes(cluster, [VOLUME]) == {}
        assert b"Coverage fixture" not in client.get(with_backup).data
        assert b"Coverage fixture" in client.get(without_backup).data


def test_sqlite_migration_warns_and_refuses_policy_rows(pg_app, tmp_path, monkeypatch):
    import subprocess
    import sys
    from alembic import command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import create_engine
    from sqlalchemy.engine import make_url

    sqlite_url = f"sqlite:///{tmp_path / 'source.sqlite3'}"
    monkeypatch.setenv("DATABASE_URL", sqlite_url)
    command.upgrade(AlembicConfig("alembic.ini"), "head")
    source_engine = create_engine(sqlite_url)

    base_url = make_url(pg_app.config["DATABASE_URL"]).update_query_dict({})
    target_schema = f"ops_dras_mig_{uuid4().hex}"
    admin_engine = create_engine(base_url.set(query={}))
    target_url = base_url.update_query_dict({"options": f"-csearch_path={target_schema}"}).render_as_string(
        hide_password=False,
    )
    with admin_engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {target_schema}")
    try:
        monkeypatch.setenv("DATABASE_URL", target_url)
        command.upgrade(AlembicConfig("alembic.ini"), "head")
        with source_engine.begin() as conn:
            conn.execute(retention_policies.insert().values(name="Local policy", max_age_days=7))
        blocked = subprocess.run(
            [sys.executable, "scripts/migrate_sqlite_to_postgres.py", "--source", sqlite_url, "--target", target_url],
            capture_output=True, text=True, check=False,
        )
        assert blocked.returncode != 0
        assert "backup policy records" in blocked.stderr
        with source_engine.begin() as conn:
            conn.execute(retention_policies.delete())
            conn.execute(tasks.insert().values(
                task_type="backup", status="succeeded", stage="succeeded",
                volume_id=VOLUME, schedule_id=7, scheduled_for_utc=NOW,
            ))
        allowed = subprocess.run(
            [sys.executable, "scripts/migrate_sqlite_to_postgres.py", "--source", sqlite_url, "--target", target_url],
            capture_output=True, text=True, check=False,
        )
        assert allowed.returncode == 0, allowed.stderr
        assert "Backup policy tables are not copied" in allowed.stderr
        target_engine = create_engine(target_url)
        try:
            with target_engine.connect() as conn:
                migrated = conn.execute(select(tasks.c.schedule_id, tasks.c.scheduled_for_utc)).one()
                assert migrated == (None, None)
        finally:
            target_engine.dispose()
    finally:
        with admin_engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {target_schema} CASCADE")
        admin_engine.dispose()
        source_engine.dispose()


def test_failure_and_outbox_commit_or_roll_back_together(pg_app, monkeypatch):
    with pg_app.app_context():
        _channel("webhook")
        task_id, _ = db.create_task("backup")
        with db.worker_claim("backup") as claim:
            values = {"claim_token": claim["claim_token"], "stage": "failed", "message": "password=sensitive"}
            with monkeypatch.context() as patch:
                from app.services import failure_notifications

                patch.setattr(failure_notifications, "enqueue_failure", Mock(side_effect=RuntimeError("outbox broke")))
                with pytest.raises(RuntimeError, match="outbox broke"):
                    db.fail_task(task_id, **values)
            assert db.get_task(task_id)["status"] == "running"
            assert db.list_audit_logs() == []
            assert db.fail_task(task_id, **values)
            assert not db.fail_task(task_id, **values)
        with db.db_cursor() as conn:
            row = conn.execute(select(notification_deliveries)).mappings().one()
            assert json.loads(row["payload"])["task_id"] == task_id
        assert "sensitive" not in db.list_audit_logs()[0]["details"]


def test_notifications_use_all_enabled_channels_and_retry_independently(pg_app):
    with pg_app.app_context():
        for channel in ("webhook", "slack", "email"):
            _channel(channel)
        task_id, _ = db.create_task("restore", volume_name="Fixture disk token=secret-token")
        with db.worker_claim("restore") as claim:
            assert db.fail_task(
                task_id, "unverified", "Keystone auth failed (401) at https://suspect.invalid: leaked",
                claim_token=claim["claim_token"], error_code="keystone_auth", audit_action="task.unverified",
            )
        seen = []

        def send(kind, config, payload):
            seen.append((kind, payload))
            assert config == {}
            assert set(payload) == {"task_id", "operation", "resource_name", "timestamp_utc", "failure_summary"}
            assert payload["operation"] == "restore"
            assert payload["timestamp_utc"].endswith("Z")
            assert "Fixture disk" in payload["resource_name"]
            assert "secret-token" not in repr(payload)
            assert "could not be verified" in payload["failure_summary"]
            if kind == "email":
                raise OSError("password=mail-secret")

        for _ in range(5):
            assert deliver_next(now=utcnow() + timedelta(minutes=1), send=send)
        assert not deliver_next(now=utcnow() + timedelta(hours=1), send=send)
        assert [kind for kind, _ in seen].count("email") == 3
        with db.db_cursor() as conn:
            rows = conn.execute(select(notification_deliveries)).mappings().all()
        assert sorted(row["status"] for row in rows) == ["failed", "sent", "sent"]
        assert "mail-secret" not in repr(rows)
        assert db.get_task(task_id)["stage"] == "unverified"


def test_policy_blueprint_roles_and_secret_storage(pg_app):
    app = pg_app
    app.config["NOTIFICATION_WEBHOOK_HOSTS"] = "alerts.example"
    client = app.test_client()
    with app.app_context():
        cluster = db.create_cluster(name="Example")
        user_ids = {
            "viewer": db.create_user("viewer", secrets.token_urlsafe(16), "viewer"),
            "operator": db.create_user("operator", secrets.token_urlsafe(16), "operator"),
            "admin": db.get_user_by_username("admin")["id"],
        }
    for role in ("viewer", "operator", "admin"):
        with client.session_transaction() as session:
            session.update(user_id=user_ids[role], csrf_token="test-token")
        page = client.get("/backup-policies")
        assert page.status_code == 200
        assert b'href="/backup-policies" aria-current="page"' in page.data
        assert b'href="/topology"' in page.data
        data = {"csrf_token": "test-token", "name": role, "volume_name": "Disk", "volume_id": VOLUME,
                "cluster_id": cluster, "cron_utc": "5 * * * *", "backup_mode": "automatic"}
        assert client.post("/backup-policies/schedules", data=data).status_code == (403 if role == "viewer" else 302)
        channel = {"csrf_token": "test-token", "name": role, "kind": "webhook",
                   "url": f"https://alerts.example/{uuid4().hex}"}
        assert client.post("/backup-policies/channels", data=channel).status_code == (302 if role == "admin" else 403)
        assert channel["url"].encode() not in client.get("/backup-policies").data
    with app.app_context(), db.db_cursor() as conn:
        row = conn.execute(select(notification_channels)).mappings().one()
        assert row["encrypted_config"].startswith("enc:v1:")
        assert channel["url"] not in row["encrypted_config"]
        assert row["enabled"] is False
    assert client.post("/backup-policies/channels/1/state", data={"enabled": 1}).status_code == 400
    assert client.post("/backup-policies/schedules/1/state", data={"csrf_token": "test-token"}).status_code == 400
    assert client.post(
        "/backup-policies/schedules/1/state", data={"csrf_token": "test-token", "enabled": "1"},
    ).status_code == 302
    assert b"Pause operator" in client.get("/backup-policies").data
    assert client.post(
        "/backup-policies/channels/1/state", data={"csrf_token": "test-token", "enabled": "1"},
    ).status_code == 302
    assert b"Disable admin" in client.get("/backup-policies").data


def test_notification_workers_do_not_send_same_live_claim(pg_app):
    with pg_app.app_context():
        _channel("webhook")
        task_id, _ = db.create_task("backup")
        with db.worker_claim("backup") as claim:
            assert db.fail_task(task_id, "failed", "Failed", claim_token=claim["claim_token"])
    start, finish = Event(), Event()

    def send(*args):
        start.set()
        assert finish.wait(10)

    def tick():
        with pg_app.app_context():
            return deliver_next(send=send)

    with ThreadPoolExecutor(2) as workers:
        first = workers.submit(tick)
        try:
            assert start.wait(5)
            assert workers.submit(tick).result(timeout=5) is False
        finally:
            finish.set()
        assert first.result(timeout=5) is True
