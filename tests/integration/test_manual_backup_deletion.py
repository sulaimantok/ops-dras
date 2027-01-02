from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import secrets
from threading import Barrier, Event
from unittest.mock import Mock, patch
from uuid import uuid4

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import inspect, select, update
from werkzeug.exceptions import Conflict

from app import db
from app.db.schema import audit_logs, backup_schedules, retention_deletions, retention_policies, tasks, users
from app.services.backup_deletion import delete_backup as service_delete_backup
from app.services.backup_retention import inspect_cluster
from app.services.backup_safety import lock_cluster_operations
from app.services.openstack import OpenStackError
from tests.conftest import csrf_token

NOW = datetime(2027, 1, 2, 12, 0, 0)
VOLUME = "498913d3-e092-44f2-84bc-93d40fda8892"
OTHER_VOLUME = "6d7f2a0e-65d9-4d40-b297-c1d1f21d58c1"


def _login(client, username, password):
    token = csrf_token(client, "/login")
    response = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 302
    with client.session_transaction() as sess:
        return sess.setdefault("csrf_token", secrets.token_urlsafe(16))


def _cluster(name="cluster-a"):
    return db.create_cluster(
        name=name,
        auth_url=f"https://{name}.example/v3",
        auth_method="password",
        username="user",
        password=secrets.token_urlsafe(12),
        project_name="project",
        project_id="",
        user_domain="Default",
        project_domain="Default",
        region="RegionOne",
        verify_ssl=True,
    )


def _backup_task(cluster_id, backup_id, *, volume_id=VOLUME, status="succeeded", stage="succeeded",
                 parent_backup_id=None, schedule_id=None, age_days=1):
    with db.db_cursor() as conn:
        return conn.scalar(tasks.insert().values(
            task_type="backup",
            source_cluster_id=cluster_id,
            volume_id=volume_id,
            volume_name="db-data",
            source_backup_id=backup_id,
            parent_backup_id=parent_backup_id,
            schedule_id=schedule_id,
            status=status,
            stage=stage,
            finished_at=NOW - timedelta(days=age_days) if status == "succeeded" else None,
        ).returning(tasks.c.id))


def _restore_task(source_cluster_id, backup_id, *, dest_cluster_id=None, status="queued", stage="queued"):
    with db.db_cursor() as conn:
        return conn.scalar(tasks.insert().values(
            task_type="restore",
            source_cluster_id=source_cluster_id,
            dest_cluster_id=dest_cluster_id or source_cluster_id,
            volume_id=VOLUME,
            source_backup_id=backup_id,
            status=status,
            stage=stage,
            idempotency_key=f"restore:{uuid4().hex}",
        ).returning(tasks.c.id))


def _audits(action_prefix="backup.delete."):
    with db.db_cursor() as conn:
        return conn.execute(
            select(audit_logs).where(audit_logs.c.action.like(f"{action_prefix}%")).order_by(audit_logs.c.id)
        ).mappings().all()


class FakeManualCinder:
    def __init__(self, backups, *, delete_mode="immediate", delete_error=None):
        self.backups = {key: dict(value) for key, value in backups.items()}
        self.delete_mode = delete_mode
        self.delete_error = delete_error
        self.deletes = []
        self._deadline = None

    def get_backup(self, backup_id):
        if backup_id not in self.backups:
            raise OpenStackError("Missing backup", code="cinder_http", http_status=404)
        return dict(self.backups[backup_id])

    def list_backups(self, volume_id=None):
        items = list(self.backups.values())
        if volume_id:
            items = [item for item in items if item.get("volume_id") == volume_id]
        return [dict(item) for item in items]

    def delete_backup(self, backup_id):
        self.deletes.append(backup_id)
        if self.delete_error is not None:
            raise self.delete_error
        if self.delete_mode == "immediate":
            self.backups.pop(backup_id, None)
        elif self.delete_mode == "async":
            self.backups[backup_id]["status"] = "deleting"
        elif self.delete_mode == "keep_available":
            pass


def _make_backup(backup_id, *, volume_id=VOLUME, status="available", has_dependent_backups=False):
    return {
        "id": backup_id,
        "volume_id": volume_id,
        "status": status,
        "has_dependent_backups": has_dependent_backups,
    }


def test_sqlite_endpoint_fails_closed_with_503_and_validates_csrf_and_access(app):
    viewer_password = secrets.token_urlsafe(16)
    operator_password = secrets.token_urlsafe(16)
    admin2_password = secrets.token_urlsafe(16)
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        db.create_user("viewer1", viewer_password, "viewer")
        db.create_user("op1", operator_password, "operator")
        db.create_user("admin2", admin2_password, "admin")

    url = f"/backups/{cluster_id}/{backup_id}/delete"

    anon = app.test_client()
    with anon.session_transaction() as sess:
        anon_csrf = sess.setdefault("csrf_token", secrets.token_urlsafe(16))
    resp = anon.post(url, json={"confirm_backup_id": backup_id}, headers={"X-CSRF-Token": anon_csrf})
    assert resp.status_code == 401
    assert resp.get_json() == {"error": "session_expired"}

    viewer = app.test_client()
    viewer_csrf = _login(viewer, "viewer1", viewer_password)
    resp = viewer.post(url, json={"confirm_backup_id": backup_id}, headers={"X-CSRF-Token": viewer_csrf})
    assert resp.status_code == 403
    assert resp.get_json() == {"status": "blocked", "reason": "admin_required"}

    op = app.test_client()
    op_csrf = _login(op, "op1", operator_password)
    resp = op.post(url, data={"confirm_backup_id": backup_id, "csrf_token": op_csrf})
    assert resp.status_code == 403
    assert resp.get_json() == {"status": "blocked", "reason": "admin_required"}

    stale_admin = app.test_client()
    stale_csrf = _login(stale_admin, "admin2", admin2_password)
    with stale_admin.session_transaction() as sess:
        sess["role"] = "admin"
    with app.app_context():
        db.update_user_role("admin2", "viewer")
    resp = stale_admin.post(url, json={"confirm_backup_id": backup_id}, headers={"X-CSRF-Token": stale_csrf})
    assert resp.status_code == 403
    assert resp.get_json() == {"status": "blocked", "reason": "admin_required"}

    admin = app.test_client()
    admin_csrf = _login(admin, "admin", "test-password")

    # CSRF edge cases
    assert admin.post(url, json={"confirm_backup_id": backup_id}).status_code == 400
    assert admin.post(
        url,
        json={"confirm_backup_id": backup_id},
        headers={"X-CSRF-Token": "café"},
    ).get_json() == {"status": "blocked", "reason": "invalid_csrf"}
    assert admin.post(
        url,
        data={"confirm_backup_id": backup_id, "csrf_token": admin_csrf},
        headers={"X-CSRF-Token": "wrong-token"},
    ).status_code == 400
    assert admin.post(
        url,
        json={"confirm_backup_id": backup_id},
        headers=[("X-CSRF-Token", admin_csrf), ("X-CSRF-Token", admin_csrf)],
    ).status_code == 400

    # Input validation
    assert admin.post(
        url,
        data="{invalid-json",
        content_type="application/json",
        headers={"X-CSRF-Token": admin_csrf},
    ).get_json() == {"status": "blocked", "reason": "invalid_json"}
    assert admin.post(
        url,
        json={"confirm_backup_id": 123},
        headers={"X-CSRF-Token": admin_csrf},
    ).get_json() == {"status": "blocked", "reason": "confirmation_mismatch"}
    assert admin.post(
        url,
        json={"confirm_backup_id": backup_id.upper()},
        headers={"X-CSRF-Token": admin_csrf},
    ).status_code == 400

    # SQLite must fail closed rather than pretend advisory locking works
    with patch("app.services.backup_deletion.OpenStackClient") as openstack_cls:
        resp_form = admin.post(url, data={"confirm_backup_id": backup_id, "csrf_token": admin_csrf})
        resp_json = admin.post(url, json={"confirm_backup_id": backup_id}, headers={"X-CSRF-Token": admin_csrf})
    assert resp_form.status_code == 503
    assert resp_form.get_json() == {"status": "blocked", "reason": "locking_unavailable"}
    assert resp_json.status_code == 503
    assert resp_json.get_json() == {"status": "blocked", "reason": "locking_unavailable"}
    openstack_cls.assert_not_called()

    with app.app_context():
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None


def test_migration_upgrade_downgrade_round_trip(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'mig.sqlite3'}"
    monkeypatch.setenv("DATABASE_URL", url)
    alembic = AlembicConfig("alembic.ini")
    command.upgrade(alembic, "20270101_08")

    from sqlalchemy import create_engine
    engine = create_engine(url)
    try:
        cols_before = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert "origin" not in cols_before
        assert "actor" not in cols_before

        command.upgrade(alembic, "20270102_5b_delete_intent")
        cols_after = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert {"origin", "actor"}.issubset(cols_after)

        command.downgrade(alembic, "20270101_08")
        cols_down = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert "origin" not in cols_down
        assert "actor" not in cols_down
    finally:
        engine.dispose()


def test_pg_manual_delete_endpoint_verified_gone_and_idempotent_retry(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        task_id = _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)

    cinder = FakeManualCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })
    admin = pg_app.test_client()
    csrf = _login(admin, "admin", "test-password")

    with patch("app.services.backup_deletion.OpenStackClient", return_value=cinder):
        resp = admin.post(
            f"/backups/{cluster_id}/{backup_id}/delete",
            json={"confirm_backup_id": backup_id},
            headers={"X-CSRF-Token": csrf},
        )
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "deleted", "reason": "verified_absent"}
    assert cinder.deletes == [backup_id]

    with pg_app.app_context():
        with db.db_cursor() as conn:
            marker = conn.execute(select(retention_deletions)).mappings().one()
            assert marker["cluster_id"] == cluster_id
            assert marker["backup_id"] == backup_id
            assert marker["task_id"] == task_id
            assert marker["origin"] == "manual"
            assert marker["actor"] == "admin"
            assert marker["attempted_at"] is not None
            assert marker["deleted_at"] is not None
        assert [row["action"] for row in _audits()] == ["backup.delete.requested", "backup.delete.succeeded"]

    # Retry is idempotent and does not resend DELETE
    with patch("app.services.backup_deletion.OpenStackClient", return_value=cinder):
        retry = admin.post(
            f"/backups/{cluster_id}/{backup_id}/delete",
            data={"confirm_backup_id": backup_id, "csrf_token": csrf},
        )
    assert retry.status_code == 200
    assert retry.get_json() == {"status": "deleted", "reason": "verified_absent"}
    assert cinder.deletes == [backup_id]


def test_pg_async_delete_and_uncertain_outcomes_remain_unverified_until_reconciled(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder(
            {backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)},
            delete_mode="async",
        )
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("unverified", "result_unknown", 202)
        assert cinder.deletes == [backup_id]

        with db.db_cursor() as conn:
            marker = conn.execute(select(retention_deletions)).mappings().one()
            assert marker["origin"] == "manual"
            assert marker["deleted_at"] is None

        # Retry while still deleting never resends DELETE
        retry = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (retry.status, retry.reason, retry.http_status) == ("unverified", "result_unknown", 202)
        assert cinder.deletes == [backup_id]

        # Once Cinder finishes deleting, retention reconciliation marks it deleted without resending DELETE
        del cinder.backups[backup_id]
        assert inspect_cluster(cluster_id, now=NOW, apply=False, client=cinder) == 0
        with db.db_cursor() as conn:
            marker = conn.execute(select(retention_deletions)).mappings().one()
            assert marker["deleted_at"] is not None
        assert cinder.deletes == [backup_id]
        assert [row["action"] for row in _audits()] == [
            "backup.delete.requested",
            "backup.delete.unverified",
            "backup.delete.succeeded",
        ]


@pytest.mark.parametrize("error", [
    OpenStackError("timeout", code="timeout"),
    OpenStackError("network", code="cinder_network"),
    OpenStackError("500", code="cinder_http", http_status=500),
    OpenStackError("503", code="cinder_http", http_status=503),
    OpenStackError("redirect", code="retention_delete_unknown"),
    RuntimeError("boom"),
])
def test_pg_ambiguous_delete_errors_retain_intent_and_never_mark_deleted(pg_app, error):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder(
            {backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)},
            delete_error=error,
        )
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("unverified", "result_unknown", 202)
        with db.db_cursor() as conn:
            marker = conn.execute(select(retention_deletions)).mappings().one()
            assert marker["origin"] == "manual"
            assert marker["deleted_at"] is None
        assert [row["action"] for row in _audits()] == ["backup.delete.requested", "backup.delete.unverified"]


@pytest.mark.parametrize("http_status", [400, 401, 403, 405, 409, 413, 415, 422, 429])
def test_pg_definitive_rejections_clear_intent_and_audit_rejected(pg_app, http_status):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder(
            {backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)},
            delete_error=OpenStackError("rejected", code="cinder_http", http_status=http_status),
        )
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("rejected", "remote_rejected", 409)
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None
        audits = _audits()
        assert [row["action"] for row in audits] == ["backup.delete.requested", "backup.delete.rejected"]
        assert audits[1]["details"] == f"http_{http_status}"


def test_pg_404_delete_requires_inventory_confirmation(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder(
            {backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)},
            delete_error=OpenStackError("not found", code="cinder_http", http_status=404),
        )
        cinder.get_backup = Mock(side_effect=[
            _make_backup(backup_id),
            OpenStackError("not found", code="cinder_http", http_status=404),
        ])
        cinder.list_backups = Mock(side_effect=OpenStackError("down", code="cinder_network"))
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("unverified", "result_unknown", 202)
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None


def test_pg_guards_block_cross_cluster_protected_last_copy_restore_and_dependents(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    child_id = str(uuid4())
    with pg_app.app_context():
        cluster_a = _cluster("cluster-a")
        cluster_b = _cluster("cluster-b")
        admin_id = db.get_user_by_username("admin")["id"]
        cinder = FakeManualCinder({
            backup_id: _make_backup(backup_id),
            sibling_id: _make_backup(sibling_id),
        })

        # Cross-cluster scoping: backup not recorded in cluster_b
        _backup_task(cluster_a, backup_id, age_days=2)
        res = service_delete_backup(cluster_b, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("backup_not_recorded", 409)

        # Last copy for (cluster_a, VOLUME)
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("last_copy", 409)

        # Add sibling copy on same cluster/volume
        sibling_task = _backup_task(cluster_a, sibling_id, age_days=1)

        # Active/unverified restore targeting the backup blocks deletion even when destination is cluster_b
        restore_id = _restore_task(cluster_a, backup_id, dest_cluster_id=cluster_b, status="failed", stage="unverified")
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("restore_in_progress", 409)
        with db.db_cursor() as conn:
            conn.execute(update(tasks).where(tasks.c.id == restore_id).values(status="succeeded", stage="succeeded"))

        # Active schedule or retention policy protects every copy of that volume, including manual copies
        with db.db_cursor() as conn:
            policy_id = conn.scalar(retention_policies.insert().values(
                name="pol", max_copies=2,
            ).returning(retention_policies.c.id))
            sched_id = conn.scalar(backup_schedules.insert().values(
                name="sched", cluster_id=cluster_a, volume_id=VOLUME, volume_name="db-data",
                cron_utc="0 * * * *", backup_mode="automatic", enabled=True, next_run_at=NOW,
                retention_policy_id=None,
            ).returning(backup_schedules.c.id))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("policy_protected", 409)

        with db.db_cursor() as conn:
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == sched_id).values(
                enabled=False, retention_policy_id=policy_id,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("policy_protected", 409)

        with db.db_cursor() as conn:
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == sched_id).values(
                enabled=False, retention_policy_id=None,
            ))

        # Pending child deletion (deleted_at IS NULL) must STILL block deleting its parent
        child_task = _backup_task(cluster_a, child_id, parent_backup_id=backup_id, age_days=0)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=child_id, task_id=child_task, origin="manual", actor="admin",
                requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("deletion_pending", 409)

        # Even if child marker has deleted_at set on another backup, wait — test direct dependent_backup guard:
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.delete().where(retention_deletions.c.backup_id == child_id))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("dependent_backup", 409)

        # Mark child deleted_at -> DB dependent check passes; live has_dependent_backups must still be False
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=child_id, task_id=child_task, origin="manual", actor="admin",
                requested_at=NOW, attempted_at=NOW, deleted_at=NOW,
            ))
        # Live malformed/missing dependency flag still blocks
        cinder.backups[backup_id].pop("has_dependent_backups")
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("live_backup_not_safe", 409)

        # Wrong ID returned by Cinder blocks
        cinder.backups[backup_id] = _make_backup(backup_id)
        cinder.backups[backup_id]["id"] = sibling_id
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("live_backup_not_safe", 409)

        # Pending sibling deletion means target is treated as last copy
        cinder.backups[backup_id] = _make_backup(backup_id)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=sibling_id, task_id=sibling_task, origin="retention", actor="retention",
                requested_at=NOW, attempted_at=NOW, deleted_at=NOW,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, client=cinder)
        assert (res.reason, res.http_status) == ("last_copy", 409)

        assert cinder.deletes == []


def test_pg_advisory_lock_serializes_delete_and_blocks_task_admission(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    entered = Event()
    released = Event()

    with pg_app.app_context():
        cluster_id = _cluster()
        task_id = _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

    def hold_lock():
        with pg_app.app_context():
            with db.db_cursor() as conn:
                assert lock_cluster_operations(conn, cluster_id, wait=False) is True
                entered.set()
                assert released.wait(10)

    cinder = FakeManualCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })

    with ThreadPoolExecutor(2) as pool:
        holder = pool.submit(hold_lock)
        assert entered.wait(10)
        try:
            with pg_app.app_context():
                res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=cinder)
                assert (res.status, res.reason, res.http_status) == ("blocked", "cluster_busy", 409)
        finally:
            released.set()
        holder.result()
    assert cinder.deletes == []

    # Concurrent manual delete requests serialize so only one sends DELETE
    delete_entered = Event()
    delete_release = Event()

    class BlockingCinder(FakeManualCinder):
        def delete_backup(self, target_id):
            delete_entered.set()
            assert delete_release.wait(10)
            super().delete_backup(target_id)

    blocking = BlockingCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })
    barrier = Barrier(2)

    def attempt():
        with pg_app.app_context():
            barrier.wait(timeout=10)
            return service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, client=blocking)

    with ThreadPoolExecutor(2) as pool:
        f1 = pool.submit(attempt)
        f2 = pool.submit(attempt)
        assert delete_entered.wait(10)
        delete_release.set()
        results = sorted((r.http_status, r.reason) for r in (f1.result(), f2.result()))

    assert results == [(200, "verified_absent"), (409, "cluster_busy")]
    assert blocking.deletes == [backup_id]

    # Manual marker blocks both restore admission (even if attempted_at were NULL) and backup creation
    with pg_app.app_context():
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.update().where(
                retention_deletions.c.task_id == task_id,
            ).values(attempted_at=None, deleted_at=None))
        with pytest.raises(Conflict, match="deleted"):
            db.create_task(
                task_type="restore", volume_id=VOLUME, source_backup_id=backup_id,
                source_cluster_id=cluster_id, dest_cluster_id=cluster_id,
                created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
            )
        with pytest.raises(Conflict, match="deletion is pending"):
            db.create_task(
                task_type="backup", volume_id=OTHER_VOLUME,
                source_cluster_id=cluster_id, created_by="admin", status="queued",
                idempotency_key=f"backup:{uuid4().hex}",
            )
        with db.db_cursor() as conn:
            marker = conn.execute(select(retention_deletions)).mappings().one()
            assert marker["origin"] == "manual"
            assert marker["deleted_at"] is None


def test_pg_role_downgrade_while_locked_blocks_manual_delete(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    locked = Event()
    release = Event()

    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin2_id = db.create_user("admin2", secrets.token_urlsafe(16), "admin")

    def downgrade_and_hold():
        with pg_app.app_context():
            with db.db_cursor() as conn:
                conn.execute(update(users).where(users.c.id == admin2_id).values(role="viewer"))
                locked.set()
                assert release.wait(10)

    cinder = FakeManualCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })
    with ThreadPoolExecutor(2) as pool:
        downgrader = pool.submit(downgrade_and_hold)
        assert locked.wait(10)
        deleter = pool.submit(
            lambda: _call_delete(pg_app, cluster_id, backup_id, admin2_id, cinder),
        )
        release.set()
        downgrader.result()
        result = deleter.result()

    assert (result.status, result.reason, result.http_status) == ("blocked", "admin_required", 403)
    assert cinder.deletes == []


def _call_delete(app, cluster_id, backup_id, actor_id, client):
    with app.app_context():
        return service_delete_backup(cluster_id, backup_id, backup_id, actor_id=actor_id, client=client)
