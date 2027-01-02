from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import secrets
from threading import Event
import time
from unittest.mock import Mock, patch
from uuid import uuid4

from alembic import command
from alembic.config import Config as AlembicConfig
import pytest
from sqlalchemy import create_engine, inspect, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from werkzeug.exceptions import Conflict

from app import db
from app.db.schema import audit_logs, backup_schedules, clusters, retention_deletions, retention_policies, tasks, users
from app.services.backup_deletion import (
    MANUAL_DELETE_SETTLE,
    _mark_unverified,
    delete_backup as service_delete_backup,
)
from app.services.backup_retention import RECONCILE_DELAY, inspect_cluster
from app.services.backup_safety import find_deletion_marker
from app.services.backup_scheduler import enqueue_due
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
        project_id="proj-a",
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


def _wait_for_lock_waiter(engine, *, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with engine.connect() as conn:
            found = conn.scalar(text(
                "SELECT 1 FROM pg_stat_activity WHERE wait_event_type = 'Lock' LIMIT 1"
            ))
            if found:
                return True
        time.sleep(0.05)
    return False


class FakeManualCinder:
    def __init__(self, backups, *, delete_mode="immediate", delete_error=None, scope=("https://cinder.example/v3/proj-a", "proj-a")):
        self.backups = {key: dict(value) for key, value in backups.items()}
        self.delete_mode = delete_mode
        self.delete_error = delete_error
        self.scope = scope
        self.deletes = []
        self._deadline = None
        self.strict_error = None

    def get_scope(self):
        return self.scope

    def get_backup(self, backup_id):
        if backup_id not in self.backups:
            raise OpenStackError("Missing backup", code="cinder_http", http_status=404)
        return dict(self.backups[backup_id])

    def list_backups(self, volume_id=None):
        items = list(self.backups.values())
        if volume_id:
            items = [item for item in items if item.get("volume_id") == volume_id]
        return [dict(item) for item in items]

    def list_backups_strict(self, volume_id):
        if self.strict_error is not None:
            raise self.strict_error
        return self.list_backups(volume_id)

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


SCOPE_A = ("https://cinder.example/v3/proj-a", "proj-a")
SCOPE_B = ("https://cinder.example/v3/proj-b", "proj-b")


def _call_delete(app, cluster_id, backup_id, actor_id, client, *, expected_session_version=1):
    with app.app_context():
        return service_delete_backup(
            cluster_id, backup_id, backup_id, actor_id=actor_id,
            expected_session_version=expected_session_version, client=client,
        )


def test_sqlite_endpoint_fails_closed_with_503_and_validates_auth_csrf_and_audit(app):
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

    # Expired or unauthenticated session returns JSON 401 before CSRF validation
    anon = app.test_client()
    assert anon.post(url, json={"confirm_backup_id": backup_id}).status_code == 401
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

    # CSRF edge cases return JSON 400 and emit blocked audit entries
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

    # Malformed UUID path and invalid cluster path contract
    bad_path = admin.post(
        f"/backups/{cluster_id}/not-a-uuid/delete",
        json={"confirm_backup_id": "not-a-uuid"},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert bad_path.status_code == 400
    assert bad_path.get_json() == {"status": "blocked", "reason": "invalid_backup_id"}

    zero_cluster = admin.post(
        f"/backups/0/{backup_id}/delete",
        json={"confirm_backup_id": backup_id},
        headers={"X-CSRF-Token": admin_csrf},
    )
    assert zero_cluster.status_code == 400
    assert zero_cluster.get_json() == {"status": "blocked", "reason": "invalid_cluster_id"}

    assert admin.post(
        f"/backups/-1/{backup_id}/delete",
        json={"confirm_backup_id": backup_id},
        headers={"X-CSRF-Token": admin_csrf},
    ).status_code == 404
    assert admin.post(
        f"/backups/abc/{backup_id}/delete",
        json={"confirm_backup_id": backup_id},
        headers={"X-CSRF-Token": admin_csrf},
    ).status_code == 404
    assert admin.post(
        f"/backups/{cluster_id}/{backup_id}/delete/clear",
        json={"confirm_backup_id": backup_id},
        headers={"X-CSRF-Token": admin_csrf},
    ).status_code == 404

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
        reasons = [row["details"] for row in _audits("backup.delete.blocked")]
        assert "admin_required" in reasons
        assert "invalid_csrf" in reasons
        assert "invalid_backup_id" in reasons
        assert "invalid_json" in reasons
        assert all("not-a-uuid" not in (row["resource_id"] or "") for row in _audits("backup.delete.blocked"))
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None


def test_migration_downgrade_refused_with_pending_manual_intent(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'mig.sqlite3'}"
    monkeypatch.setenv("DATABASE_URL", url)
    alembic = AlembicConfig("alembic.ini")
    command.upgrade(alembic, "20270101_08")

    engine = create_engine(url)
    try:
        cols_before = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert "origin" not in cols_before
        assert "actor" not in cols_before

        command.upgrade(alembic, "20270102_4b_user_account_center")
        assert "session_version" in {col["name"] for col in inspect(engine).get_columns("users")}

        command.upgrade(alembic, "20270102_5b_delete_intent")
        cols_after = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert {"origin", "actor", "cinder_endpoint", "project_id"}.issubset(cols_after)

        with engine.begin() as conn:
            cluster_id = conn.execute(clusters.insert().values(name="c1")).inserted_primary_key[0]
            task_id = conn.execute(tasks.insert().values(
                task_type="backup", source_cluster_id=cluster_id, volume_id=VOLUME,
                source_backup_id=str(uuid4()), status="succeeded", stage="succeeded",
            )).inserted_primary_key[0]
            backup_id = str(uuid4())
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=backup_id, task_id=task_id,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))

        with pytest.raises(RuntimeError, match="pending manual deletion intents"):
            command.downgrade(alembic, "20270102_4b_user_account_center")

        with engine.begin() as conn:
            conn.execute(retention_deletions.update().where(
                retention_deletions.c.backup_id == backup_id,
            ).values(deleted_at=NOW))

        command.downgrade(alembic, "20270102_4b_user_account_center")
        cols_down = {col["name"] for col in inspect(engine).get_columns("retention_deletions")}
        assert not ({"origin", "actor", "cinder_endpoint", "project_id"} & cols_down)
        assert "session_version" in {col["name"] for col in inspect(engine).get_columns("users")}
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
            assert marker["cinder_endpoint"] == SCOPE_A[0]
            assert marker["project_id"] == SCOPE_A[1]
            assert marker["attempted_at"] is not None
            assert marker["deleted_at"] is not None
        assert [row["action"] for row in _audits()] == ["backup.delete.requested", "backup.delete.succeeded"]

    with patch("app.services.backup_deletion.OpenStackClient", return_value=cinder):
        retry = admin.post(
            f"/backups/{cluster_id}/{backup_id}/delete",
            data={"confirm_backup_id": backup_id, "csrf_token": csrf},
        )
    assert retry.status_code == 200
    assert retry.get_json() == {"status": "deleted", "reason": "verified_absent"}
    assert cinder.deletes == [backup_id]


def test_pg_stale_sibling_and_incomplete_inventory_fail_closed(pg_app):
    backup_id = str(uuid4())
    stale_sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, stale_sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        # Only target remains in Cinder while DB still lists stale_sibling_id as succeeded
        cinder = FakeManualCinder({backup_id: _make_backup(backup_id)})
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.status, res.reason, res.http_status) == ("blocked", "last_copy", 409)
        assert cinder.deletes == []

        # Non-available sibling also cannot prove recoverability
        cinder.backups[stale_sibling_id] = _make_backup(stale_sibling_id, status="error")
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.status, res.reason, res.http_status) == ("blocked", "last_copy", 409)
        assert cinder.deletes == []

        # Incomplete/paginated inventory during preflight blocks deletion
        cinder.backups[stale_sibling_id] = _make_backup(stale_sibling_id)
        cinder.strict_error = OpenStackError("incomplete", code="incomplete_inventory")
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.status, res.reason, res.http_status) == ("blocked", "live_status_unknown", 409)
        assert cinder.deletes == []


def test_pg_async_delete_ambiguous_503_and_aborted_intent_audit(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        task_id = _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        # Ambiguous 503 on DELETE returns 202 even if target vanishes immediately afterward
        class VanishOn503Cinder(FakeManualCinder):
            def delete_backup(self, target_id):
                self.deletes.append(target_id)
                self.backups.pop(target_id, None)
                raise OpenStackError("unavailable", code="cinder_http", http_status=503)

        vanish = VanishOn503Cinder({
            backup_id: _make_backup(backup_id),
            sibling_id: _make_backup(sibling_id),
        })
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=vanish)
        assert (res.status, res.reason, res.http_status) == ("unverified", "result_unknown", 202)
        assert vanish.deletes == [backup_id]
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None

        # Follow-up retry reconciles absence without resending DELETE
        reconciled = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=vanish)
        assert (reconciled.status, reconciled.reason, reconciled.http_status) == ("deleted", "verified_absent", 200)
        assert vanish.deletes == [backup_id]

        # Simulate process abort after requested intent commit (no prior unverified audit row)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.delete())
            conn.execute(audit_logs.delete())
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=backup_id, task_id=task_id,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))
        still_present = FakeManualCinder({
            backup_id: _make_backup(backup_id, status="deleting"),
            sibling_id: _make_backup(sibling_id),
        })
        # Worker reconciliation records unverified exactly once even without endpoint retry
        assert inspect_cluster(cluster_id, now=NOW, apply=False, client=still_present) == 0
        assert inspect_cluster(cluster_id, now=NOW, apply=False, client=still_present) == 0
        first_check = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=still_present)
        assert first_check.http_status == 202
        assert still_present.deletes == []
        assert [row["action"] for row in _audits("backup.delete.unverified")] == ["backup.delete.unverified"]

        # Worker reconciliation marks deleted once Cinder removes the backup; late unverified is ignored
        del still_present.backups[backup_id]
        assert inspect_cluster(cluster_id, now=NOW, apply=False, client=still_present) == 0
        assert inspect_cluster(cluster_id, now=NOW, apply=False, client=still_present) == 0
        _mark_unverified(cluster_id, backup_id, task_id)
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is not None
        assert still_present.deletes == []
        assert [row["action"] for row in _audits("backup.delete.succeeded")] == ["backup.delete.succeeded"]
        assert [row["action"] for row in _audits("backup.delete.unverified")] == ["backup.delete.unverified"]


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
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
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
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("rejected", "remote_rejected", 409)
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None
        audits = _audits()
        assert [row["action"] for row in audits] == ["backup.delete.requested", "backup.delete.rejected"]
        assert audits[1]["details"] == f"http_{http_status}"


def test_pg_404_delete_requires_strict_inventory_confirmation(pg_app):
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
        cinder.strict_error = OpenStackError("incomplete", code="incomplete_inventory")
        # Pass preflight with valid inventory first by clearing strict_error only after preflight
        calls = {"count": 0}
        orig_strict = cinder.list_backups_strict

        def strict_after_first(volume_id):
            calls["count"] += 1
            if calls["count"] > 1:
                raise OpenStackError("incomplete", code="incomplete_inventory")
            return [cinder.backups[backup_id], cinder.backups[sibling_id]]

        cinder.list_backups_strict = strict_after_first
        cinder.get_backup = Mock(side_effect=[
            _make_backup(backup_id),
            OpenStackError("not found", code="cinder_http", http_status=404),
        ])
        result = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (result.status, result.reason, result.http_status) == ("unverified", "result_unknown", 202)
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is None
        cinder.list_backups_strict = orig_strict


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

        _backup_task(cluster_a, backup_id, age_days=2)
        res = service_delete_backup(cluster_b, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("backup_not_recorded", 409)

        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("last_copy", 409)

        sibling_task = _backup_task(cluster_a, sibling_id, age_days=1)

        restore_id = _restore_task(cluster_a, backup_id, dest_cluster_id=cluster_b, status="failed", stage="unverified")
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("restore_in_progress", 409)
        with db.db_cursor() as conn:
            conn.execute(update(tasks).where(tasks.c.id == restore_id).values(status="succeeded", stage="succeeded"))

        with db.db_cursor() as conn:
            policy_id = conn.scalar(retention_policies.insert().values(
                name="pol", max_copies=2,
            ).returning(retention_policies.c.id))
            sched_id = conn.scalar(backup_schedules.insert().values(
                name="sched", cluster_id=cluster_a, volume_id=VOLUME, volume_name="db-data",
                cron_utc="0 * * * *", backup_mode="automatic", enabled=True, next_run_at=NOW,
                retention_policy_id=None,
            ).returning(backup_schedules.c.id))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("policy_protected", 409)

        with db.db_cursor() as conn:
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == sched_id).values(
                enabled=False, retention_policy_id=policy_id,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("policy_protected", 409)

        with db.db_cursor() as conn:
            conn.execute(backup_schedules.update().where(backup_schedules.c.id == sched_id).values(
                enabled=False, retention_policy_id=None,
            ))

        # Pending child deletion marker blocks the cluster before the dependent check
        child_task = _backup_task(cluster_a, child_id, parent_backup_id=backup_id, age_days=0)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=child_id, task_id=child_task, origin="manual", actor="admin",
                requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("deletion_pending", 409)

        # Removing the child marker exercises the direct DB dependent_backup guard
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.delete().where(retention_deletions.c.backup_id == child_id))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("dependent_backup", 409)

        # Inserting a confirmed deleted_at marker clears the DB dependency check so live flags run
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=child_id, task_id=child_task, origin="manual", actor="admin",
                requested_at=NOW, attempted_at=NOW, deleted_at=NOW,
            ))
        cinder.backups[backup_id].pop("has_dependent_backups")
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("live_backup_not_safe", 409)

        cinder.backups[backup_id] = _make_backup(backup_id)
        cinder.backups[backup_id]["id"] = sibling_id
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("live_backup_not_safe", 409)

        # A confirmed deleted sibling marker leaves the target as the last copy in DB
        cinder.backups[backup_id] = _make_backup(backup_id)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=sibling_id, task_id=sibling_task, origin="retention", actor="retention",
                requested_at=NOW, attempted_at=NOW, deleted_at=NOW,
            ))
        res = service_delete_backup(cluster_a, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.reason, res.http_status) == ("last_copy", 409)

        assert cinder.deletes == []


def test_pg_schedule_activation_and_policy_attach_serialize_with_manual_delete(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    preflight_entered = Event()
    preflight_release = Event()

    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]
        with db.db_cursor() as conn:
            policy_id = conn.scalar(retention_policies.insert().values(
                name="pol", max_copies=2,
            ).returning(retention_policies.c.id))
            sched_id = conn.scalar(backup_schedules.insert().values(
                name="sched", cluster_id=cluster_id, volume_id=VOLUME, volume_name="db-data",
                cron_utc="0 * * * *", backup_mode="automatic", enabled=False, next_run_at=NOW,
                retention_policy_id=None,
            ).returning(backup_schedules.c.id))

    class SlowPreflightCinder(FakeManualCinder):
        def get_backup(self, target_id):
            if not preflight_entered.is_set():
                preflight_entered.set()
                assert preflight_release.wait(10)
            return super().get_backup(target_id)

    cinder = SlowPreflightCinder(
        {backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)},
        delete_mode="async",
    )
    engine = pg_app.extensions["ops_dras_db_engine"]

    def activate_schedule():
        client = pg_app.test_client()
        csrf = _login(client, "admin", "test-password")
        return client.post(
            f"/backup-policies/schedules/{sched_id}/state",
            data={"enabled": "1", "csrf_token": csrf},
            follow_redirects=True,
        )

    def attach_policy():
        client = pg_app.test_client()
        csrf = _login(client, "admin", "test-password")
        return client.post(
            f"/backup-policies/schedules/{sched_id}/retention",
            data={"policy_id": str(policy_id), "csrf_token": csrf},
            follow_redirects=True,
        )

    with ThreadPoolExecutor(3) as pool:
        deleter = pool.submit(_call_delete, pg_app, cluster_id, backup_id, admin_id, cinder)
        assert preflight_entered.wait(10)
        activator = pool.submit(activate_schedule)
        attacher = pool.submit(attach_policy)
        assert _wait_for_lock_waiter(engine)
        preflight_release.set()
        del_result = deleter.result()
        act_resp = activator.result()
        pol_resp = attacher.result()

    assert del_result.http_status == 202
    assert b"pending manual backup deletion" in act_resp.data
    assert b"pending manual backup deletion" in pol_resp.data
    with pg_app.app_context():
        with db.db_cursor() as conn:
            sched = conn.execute(select(backup_schedules).where(backup_schedules.c.id == sched_id)).mappings().one()
            assert sched["enabled"] is False
            assert sched["retention_policy_id"] is None


def test_pg_cluster_delete_and_scope_update_blocked_while_deletion_pending(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        task_id = _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=backup_id, task_id=task_id,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))

        with pytest.raises(Conflict, match="pending"):
            db.delete_cluster(cluster_id)
        with pytest.raises(Conflict, match="endpoint, project, region"):
            db.update_cluster(cluster_id, project_id="proj-b")
        with pytest.raises(Conflict, match="endpoint, project, region"):
            db.update_cluster(cluster_id, auth_url="https://other.example/v3")
        with pytest.raises(Conflict, match="endpoint, project, region"):
            db.update_cluster(cluster_id, region="RegionTwo")

        # Non-scope metadata updates remain allowed so operators can rotate credentials
        db.update_cluster(cluster_id, name="cluster-a-renamed", password=secrets.token_urlsafe(12))
        assert db.get_cluster(cluster_id)["name"] == "cluster-a-renamed"

    admin = pg_app.test_client()
    csrf = _login(admin, "admin", "test-password")
    del_resp = admin.post(f"/clusters/{cluster_id}/delete", data={"csrf_token": csrf}, follow_redirects=True)
    assert b"pending reconciliation" in del_resp.data
    with pg_app.app_context():
        assert db.get_cluster(cluster_id) is not None
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.backup_id)) == backup_id


def test_pg_session_drop_before_intent_commit_sends_no_delete(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

    engine = pg_app.extensions["ops_dras_db_engine"]

    terminated = []

    class KillSessionCinder(FakeManualCinder):
        def list_backups_strict(self, volume_id):
            with engine.begin() as killer:
                rows = killer.execute(text(
                    "SELECT pg_terminate_backend(l.pid) "
                    "FROM pg_locks l "
                    "WHERE l.locktype = 'advisory' "
                    "AND l.classid = :lock_key "
                    "AND l.objid = :cluster_id "
                    "AND l.pid <> pg_backend_pid()"
                ), {"lock_key": 0x4F445250, "cluster_id": cluster_id}).scalars().all()
                terminated.extend(rows)
            return super().list_backups_strict(volume_id)

    cinder = KillSessionCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })

    with pg_app.app_context():
        with pytest.raises(SQLAlchemyError):
            service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert terminated == [True]
        assert cinder.deletes == []
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None
        # Restore admission succeeds because no intent was committed
        restore_id, created = db.create_task(
            task_type="restore", volume_id=VOLUME, source_backup_id=backup_id,
            source_cluster_id=cluster_id, dest_cluster_id=cluster_id,
            created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
        )
        assert created is True
        assert restore_id is not None


def test_pg_scheduler_limit_50_not_starved_and_pending_manual_persists(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        blocked_cluster = _cluster("blocked-cluster")
        healthy_cluster = _cluster("healthy-cluster")
        task_id = _backup_task(blocked_cluster, backup_id, age_days=2)
        _backup_task(blocked_cluster, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=blocked_cluster, backup_id=backup_id, task_id=task_id,
                origin="manual", actor="admin",
                requested_at=NOW - MANUAL_DELETE_SETTLE * 5,
                attempted_at=NOW - MANUAL_DELETE_SETTLE * 5,
                deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))
            for idx in range(55):
                conn.execute(backup_schedules.insert().values(
                    name=f"blocked-{idx}", cluster_id=blocked_cluster, volume_id=VOLUME, volume_name="vol",
                    cron_utc="0 * * * *", backup_mode="automatic", enabled=True,
                    next_run_at=NOW - timedelta(hours=2),
                ))
            conn.execute(backup_schedules.insert().values(
                name="healthy-1", cluster_id=healthy_cluster, volume_id=OTHER_VOLUME, volume_name="vol-ok",
                cron_utc="0 * * * *", backup_mode="automatic", enabled=True,
                next_run_at=NOW - timedelta(minutes=10),
            ))

        assert enqueue_due(now=NOW) == 1
        with db.db_cursor() as conn:
            queued = conn.execute(select(tasks).where(tasks.c.status == "queued")).mappings().all()
            assert [row["source_cluster_id"] for row in queued] == [healthy_cluster]

        # Delayed DELETE: even past settle window with GET available, marker MUST stay pending
        cinder = FakeManualCinder({backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)})
        assert inspect_cluster(blocked_cluster, now=NOW, apply=False, client=cinder) == 0
        retry = service_delete_backup(blocked_cluster, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (retry.status, retry.reason, retry.http_status) == ("unverified", "result_unknown", 202)
        assert cinder.deletes == []
        with pytest.raises(Conflict, match="deleted"):
            db.create_task(
                task_type="restore", volume_id=VOLUME, source_backup_id=backup_id,
                source_cluster_id=blocked_cluster, dest_cluster_id=blocked_cluster,
                created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
            )
        # Once the delayed DELETE finally removes the backup from Cinder, reconciliation marks it deleted
        del cinder.backups[backup_id]
        assert inspect_cluster(blocked_cluster, now=NOW, apply=False, client=cinder) == 0
        with db.db_cursor() as conn:
            assert conn.scalar(select(retention_deletions.c.deleted_at)) is not None


def test_pg_scope_change_and_unknown_scope_stay_pending(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    ret_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        task_id = _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        # Create manual intent bound to SCOPE_A
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=backup_id, task_id=task_id,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))

        # Keystone catalog switches to SCOPE_B returning 404 + empty list: MUST stay pending
        wrong_scope = FakeManualCinder({}, scope=SCOPE_B)
        res = service_delete_backup(
            cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=wrong_scope,
        )
        assert (res.status, res.reason, res.http_status) == ("unverified", "result_unknown", 202)
        assert inspect_cluster(cluster_id, now=NOW + RECONCILE_DELAY * 5, apply=False, client=wrong_scope) == 0
        with db.db_cursor() as conn:
            row = conn.execute(select(retention_deletions).where(
                retention_deletions.c.backup_id == backup_id,
            )).mappings().first()
            assert row is not None and row["deleted_at"] is None

        # Unknown (NULL) scope on manual intent MUST stay pending even when SCOPE_A returns 404
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.update().where(
                retention_deletions.c.backup_id == backup_id,
            ).values(cinder_endpoint=None, project_id=None))
        right_scope_absent = FakeManualCinder({}, scope=SCOPE_A)
        assert inspect_cluster(cluster_id, now=NOW + RECONCILE_DELAY * 5, apply=False, client=right_scope_absent) == 0
        res = service_delete_backup(
            cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=right_scope_absent,
        )
        assert res.http_status == 202
        with db.db_cursor() as conn:
            row = conn.execute(select(retention_deletions).where(
                retention_deletions.c.backup_id == backup_id,
            )).mappings().first()
            assert row is not None and row["deleted_at"] is None

        # Attempted retention rows MUST stay pending on GET available past settle time
        # across matching scope, changed scope, and NULL scope with zero re-DELETE.
        ret_task = _backup_task(cluster_id, ret_id, volume_id=OTHER_VOLUME, age_days=2)
        for label, stored_scope, client_scope in (
            ("matching", SCOPE_A, SCOPE_A),
            ("changed", SCOPE_A, SCOPE_B),
            ("null", (None, None), SCOPE_A),
        ):
            with db.db_cursor() as conn:
                conn.execute(retention_deletions.delete())
                conn.execute(retention_deletions.insert().values(
                    cluster_id=cluster_id, backup_id=ret_id, task_id=ret_task,
                    origin="retention", actor="retention",
                    requested_at=NOW - RECONCILE_DELAY * 5,
                    attempted_at=NOW - RECONCILE_DELAY * 5,
                    deleted_at=None,
                    cinder_endpoint=stored_scope[0], project_id=stored_scope[1],
                ))
            ret_client = FakeManualCinder(
                {ret_id: _make_backup(ret_id, volume_id=OTHER_VOLUME)},
                scope=client_scope,
            )
            assert inspect_cluster(cluster_id, now=NOW, apply=True, client=ret_client) == 0
            assert ret_client.deletes == [], f"re-DELETE sent for {label} scope"
            with db.db_cursor() as conn:
                row = conn.execute(select(retention_deletions).where(
                    retention_deletions.c.backup_id == ret_id,
                )).mappings().first()
                assert row is not None, f"row withdrawn for {label} scope"
                assert row["deleted_at"] is None, f"row finalized for {label} scope"
            with pytest.raises(Conflict):
                db.create_task(
                    task_type="restore", volume_id=OTHER_VOLUME, source_backup_id=ret_id,
                    source_cluster_id=cluster_id, dest_cluster_id=cluster_id,
                    created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
                )

        # Attempted retention row with changed or NULL scope MUST also stay pending on 404
        for stored_scope, client_scope in ((SCOPE_A, SCOPE_B), ((None, None), SCOPE_A)):
            with db.db_cursor() as conn:
                conn.execute(retention_deletions.delete())
                conn.execute(retention_deletions.insert().values(
                    cluster_id=cluster_id, backup_id=ret_id, task_id=ret_task,
                    origin="retention", actor="retention", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                    cinder_endpoint=stored_scope[0], project_id=stored_scope[1],
                ))
            absent_client = FakeManualCinder({}, scope=client_scope)
            assert inspect_cluster(cluster_id, now=NOW, apply=False, client=absent_client) == 0
            with db.db_cursor() as conn:
                row = conn.execute(select(retention_deletions).where(
                    retention_deletions.c.backup_id == ret_id,
                )).mappings().first()
                assert row is not None and row["deleted_at"] is None


def test_pg_mixed_case_uuid_duplicate_and_child_fail_closed(pg_app):
    backup_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        # Same UUID stored in uppercase must NOT count as an alternative copy
        _backup_task(cluster_id, backup_id.upper(), age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder({backup_id: _make_backup(backup_id)})
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.status, res.reason, res.http_status) == ("blocked", "last_copy", 409)
        assert cinder.deletes == []

        # Mixed-case parent_backup_id on a child task still blocks deletion
        sibling_id = str(uuid4())
        child_id = str(uuid4())
        _backup_task(cluster_id, sibling_id, age_days=1)
        _backup_task(cluster_id, child_id, parent_backup_id=backup_id.upper(), age_days=0)
        cinder.backups[sibling_id] = _make_backup(sibling_id)
        res = service_delete_backup(cluster_id, backup_id, backup_id, actor_id=admin_id, expected_session_version=1, client=cinder)
        assert (res.status, res.reason, res.http_status) == ("blocked", "dependent_backup", 409)
        assert cinder.deletes == []


def test_pg_session_revocation_under_share_lock_blocks_delete(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    locked = Event()
    release = Event()
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin2_id = db.create_user("admin-sv", secrets.token_urlsafe(16), "admin")

    engine = pg_app.extensions["ops_dras_db_engine"]

    def rotate_and_hold():
        with pg_app.app_context():
            with db.db_cursor() as conn:
                conn.execute(update(users).where(users.c.id == admin2_id).values(session_version=2))
                locked.set()
                assert release.wait(10)

    cinder = FakeManualCinder({backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)})
    with ThreadPoolExecutor(2) as pool:
        rotator = pool.submit(rotate_and_hold)
        assert locked.wait(10)
        deleter = pool.submit(
            _call_delete, pg_app, cluster_id, backup_id, admin2_id, cinder, expected_session_version=1,
        )
        assert _wait_for_lock_waiter(engine)
        release.set()
        rotator.result()
        result = deleter.result()

    assert (result.status, result.reason, result.http_status) == ("blocked", "session_expired", 401)
    assert cinder.deletes == []
    with pg_app.app_context():
        assert any(row["details"] == "session_expired" for row in _audits("backup.delete.blocked"))


def test_pg_retention_marker_does_not_block_manual_backup_admission(pg_app):
    retention_backup_id = str(uuid4())
    manual_backup_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        ret_task_id = _backup_task(cluster_id, retention_backup_id, age_days=2)
        man_task_id = _backup_task(cluster_id, manual_backup_id, volume_id=OTHER_VOLUME, age_days=1)

        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=retention_backup_id, task_id=ret_task_id,
                origin="retention", actor="retention", requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))

        # Old retention marker must not block new manual backups on unrelated volumes
        queued_id, created = db.create_task(
            task_type="backup", volume_id=OTHER_VOLUME,
            source_cluster_id=cluster_id, created_by="admin", status="queued",
            idempotency_key=f"backup:{uuid4().hex}",
        )
        assert created is True
        assert queued_id is not None

        # Manual marker blocks POST /volumes/backup via flash redirect instead of unhandled 409
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_id, backup_id=manual_backup_id, task_id=man_task_id,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))
    admin = pg_app.test_client()
    csrf = _login(admin, "admin", "test-password")
    with patch("app.routes.volumes.OpenStackClient") as client_cls:
        client_cls.return_value.list_volumes.return_value = []
        resp = admin.post(
            "/volumes/backup",
            data={"cluster_id": str(cluster_id), "volume_id": OTHER_VOLUME, "csrf_token": csrf},
            follow_redirects=True,
        )
    assert resp.status_code == 200
    assert b"backup deletion is pending" in resp.data


def test_pg_deterministic_contention_and_role_downgrade(pg_app):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    delete_entered = Event()
    delete_release = Event()
    marker_visible_during_delete = Event()

    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

    engine = pg_app.extensions["ops_dras_db_engine"]

    class HoldingDeleteCinder(FakeManualCinder):
        def delete_backup(self, target_id):
            delete_entered.set()
            assert delete_release.wait(10)
            super().delete_backup(target_id)

    cinder = HoldingDeleteCinder({
        backup_id: _make_backup(backup_id),
        sibling_id: _make_backup(sibling_id),
    })

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(_call_delete, pg_app, cluster_id, backup_id, admin_id, cinder)
        assert delete_entered.wait(10)
        # Verify committed manual marker is visible while DELETE is still in flight
        with pg_app.app_context():
            with db.db_cursor() as conn:
                marker = conn.execute(select(retention_deletions)).mappings().first()
                assert marker is not None and marker["origin"] == "manual" and marker["deleted_at"] is None
                marker_visible_during_delete.set()
        second = pool.submit(_call_delete, pg_app, cluster_id, backup_id, admin_id, cinder)
        second_res = second.result()
        assert second_res.http_status == 202
        assert cinder.deletes == [] or cinder.deletes == [backup_id]
        delete_release.set()
        first_res = first.result()

    assert marker_visible_during_delete.is_set()
    assert first_res.http_status == 200
    assert cinder.deletes == [backup_id]

    # Deterministic role downgrade lock-wait proof using pg_stat_activity
    backup_id2 = str(uuid4())
    sibling_id2 = str(uuid4())
    locked = Event()
    release = Event()
    with pg_app.app_context():
        cluster2 = _cluster("cluster-role")
        _backup_task(cluster2, backup_id2, age_days=2)
        _backup_task(cluster2, sibling_id2, age_days=1)
        admin2_id = db.create_user("admin2", secrets.token_urlsafe(16), "admin")

    def downgrade_and_hold():
        with pg_app.app_context():
            with db.db_cursor() as conn:
                conn.execute(update(users).where(users.c.id == admin2_id).values(role="viewer"))
                locked.set()
                assert release.wait(10)

    cinder2 = FakeManualCinder({
        backup_id2: _make_backup(backup_id2),
        sibling_id2: _make_backup(sibling_id2),
    })
    with ThreadPoolExecutor(2) as pool:
        downgrader = pool.submit(downgrade_and_hold)
        assert locked.wait(10)
        deleter = pool.submit(_call_delete, pg_app, cluster2, backup_id2, admin2_id, cinder2)
        assert _wait_for_lock_waiter(engine)
        release.set()
        downgrader.result()
        result = deleter.result()

    assert (result.status, result.reason, result.http_status) == ("blocked", "admin_required", 403)
    assert cinder2.deletes == []


@pytest.mark.parametrize("bad_version", [None, False, 0, -1, "1"])
def test_pg_delete_backup_requires_valid_expected_session_version(pg_app, bad_version):
    backup_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        _backup_task(cluster_id, backup_id, age_days=2)
        _backup_task(cluster_id, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        cinder = FakeManualCinder({backup_id: _make_backup(backup_id), sibling_id: _make_backup(sibling_id)})
        res = service_delete_backup(
            cluster_id, backup_id, backup_id,
            actor_id=admin_id, expected_session_version=bad_version, client=cinder,
        )
        assert (res.status, res.reason, res.http_status) == ("blocked", "session_expired", 401)
        assert cinder.deletes == []
        with db.db_cursor() as conn:
            assert conn.execute(select(retention_deletions)).first() is None


def test_pg_retention_scope_drift_across_inventory_detail_and_send_fails_closed(pg_app):
    ret_id = str(uuid4())
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_id = _cluster()
        with db.db_cursor() as conn:
            policy_id = conn.scalar(retention_policies.insert().values(
                name="drift-pol", max_age_days=1, max_copies=1,
            ).returning(retention_policies.c.id))
            sched_id = conn.scalar(backup_schedules.insert().values(
                name="drift-sched", cluster_id=cluster_id, volume_id=VOLUME, volume_name="db-data",
                cron_utc="0 * * * *", backup_mode="automatic", enabled=True,
                next_run_at=NOW, retention_policy_id=policy_id,
            ).returning(backup_schedules.c.id))
        ret_task = _backup_task(cluster_id, ret_id, schedule_id=sched_id, age_days=5)
        _backup_task(cluster_id, sibling_id, schedule_id=sched_id, age_days=0)

        def _reset_intent(*, attempted):
            with db.db_cursor() as conn:
                conn.execute(retention_deletions.delete())
                conn.execute(retention_deletions.insert().values(
                    cluster_id=cluster_id, backup_id=ret_id, task_id=ret_task,
                    origin="retention", actor="retention", requested_at=NOW,
                    attempted_at=NOW if attempted else None, deleted_at=None,
                    cinder_endpoint=SCOPE_A[0] if attempted else None,
                    project_id=SCOPE_A[1] if attempted else None,
                ))

        # 1. Drift before detail GET: detail GET is skipped and marker remains pending.
        _reset_intent(attempted=True)
        class DriftBeforeDetailCinder(FakeManualCinder):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.detail_calls = 0
                self._scope_reads = 0

            def get_scope(self):
                self._scope_reads += 1
                # Return SCOPE_A right after inventory, then drift to SCOPE_B before detail GET.
                return SCOPE_A if self._scope_reads == 1 else SCOPE_B

            def get_backup(self, backup_id):
                self.detail_calls += 1
                return super().get_backup(backup_id)

        drift1 = DriftBeforeDetailCinder({ret_id: _make_backup(ret_id), sibling_id: _make_backup(sibling_id)})
        assert inspect_cluster(cluster_id, now=NOW, apply=True, client=drift1) == 0
        assert drift1.detail_calls == 0
        assert drift1.deletes == []
        with db.db_cursor() as conn:
            row = conn.execute(select(retention_deletions)).mappings().first()
            assert row is not None and row["deleted_at"] is None

        # 2. Drift during detail GET: un-attempted intent is not deleted or stamped.
        _reset_intent(attempted=False)
        class DriftDuringDetailCinder(FakeManualCinder):
            def get_backup(self, backup_id):
                result = super().get_backup(backup_id)
                self.scope = SCOPE_B
                return result

        drift2 = DriftDuringDetailCinder({ret_id: _make_backup(ret_id), sibling_id: _make_backup(sibling_id)})
        assert inspect_cluster(cluster_id, now=NOW, apply=True, client=drift2) == 0
        assert drift2.deletes == []
        with db.db_cursor() as conn:
            row = conn.execute(select(retention_deletions)).mappings().first()
            assert row is not None and row["attempted_at"] is None and row["deleted_at"] is None

        # 3. Drift between detail GET and pre-DELETE send: zero DELETE and attempted_at stays NULL.
        _reset_intent(attempted=False)
        class DriftBeforeDeleteCinder(FakeManualCinder):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self._scope_reads = 0

            def get_scope(self):
                self._scope_reads += 1
                # inventory read (1), pre-detail read (2), post-detail read (3), then drift before _delete (4).
                return SCOPE_B if self._scope_reads >= 4 else SCOPE_A

        drift3 = DriftBeforeDeleteCinder({ret_id: _make_backup(ret_id), sibling_id: _make_backup(sibling_id)})
        assert inspect_cluster(cluster_id, now=NOW, apply=True, client=drift3) == 0
        assert drift3.deletes == []
        with db.db_cursor() as conn:
            row = conn.execute(select(retention_deletions)).mappings().first()
            assert row is not None and row["attempted_at"] is None and row["deleted_at"] is None


def test_sqlite_legacy_mixed_case_backup_id_blocks_restore_and_matches_lookup(app):
    raw_uuid = str(uuid4())
    upper_uuid = raw_uuid.upper()
    with app.app_context():
        cluster_a = _cluster("cluster-a")
        cluster_b = _cluster("cluster-b")
        task_a = _backup_task(cluster_a, upper_uuid, age_days=2)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=upper_uuid, task_id=task_a,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
            ))
            assert find_deletion_marker(conn, cluster_a, raw_uuid.lower()) is not None
            assert find_deletion_marker(conn, cluster_b, raw_uuid.lower()) is None

        with pytest.raises(Conflict, match="deleted"):
            db.create_task(
                task_type="restore", volume_id=VOLUME, source_backup_id=raw_uuid.lower(),
                source_cluster_id=cluster_a, dest_cluster_id=cluster_a,
                created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
            )

        # Unrelated cluster remains isolated even with the same backup UUID.
        restore_id, created = db.create_task(
            task_type="restore", volume_id=VOLUME, source_backup_id=upper_uuid,
            source_cluster_id=cluster_b, dest_cluster_id=cluster_b,
            created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
        )
        assert created is True
        assert db.get_task(restore_id)["source_backup_id"] == raw_uuid.lower()


def test_pg_legacy_mixed_case_backup_id_blocks_restore_and_matches_lookup(pg_app):
    raw_uuid = str(uuid4())
    upper_uuid = raw_uuid.upper()
    sibling_id = str(uuid4())
    with pg_app.app_context():
        cluster_a = _cluster("cluster-a")
        cluster_b = _cluster("cluster-b")
        task_a = _backup_task(cluster_a, upper_uuid, age_days=2)
        _backup_task(cluster_a, sibling_id, age_days=1)
        admin_id = db.get_user_by_username("admin")["id"]

        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=upper_uuid, task_id=task_a,
                origin="manual", actor="admin", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))
            assert find_deletion_marker(conn, cluster_a, raw_uuid.lower()) is not None
            assert find_deletion_marker(conn, cluster_b, raw_uuid.lower()) is None

        # Restore admission blocks lowercase lookup against legacy uppercase marker.
        with pytest.raises(Conflict, match="deleted"):
            db.create_task(
                task_type="restore", volume_id=VOLUME, source_backup_id=raw_uuid.lower(),
                source_cluster_id=cluster_a, dest_cluster_id=cluster_a,
                created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
            )

        # Initial delete lookup matches the legacy uppercase row and reconciles without DELETE.
        cinder = FakeManualCinder({raw_uuid: _make_backup(raw_uuid), sibling_id: _make_backup(sibling_id)})
        res = service_delete_backup(
            cluster_a, raw_uuid.lower(), raw_uuid.lower(),
            actor_id=admin_id, expected_session_version=1, client=cinder,
        )
        assert (res.status, res.reason, res.http_status) == ("unverified", "result_unknown", 202)
        assert cinder.deletes == []

        # Attempted uppercase retention marker also blocks restore on cluster A only.
        ret_uuid = str(uuid4())
        ret_task = _backup_task(cluster_a, ret_uuid.upper(), volume_id=OTHER_VOLUME, age_days=2)
        with db.db_cursor() as conn:
            conn.execute(retention_deletions.insert().values(
                cluster_id=cluster_a, backup_id=ret_uuid.upper(), task_id=ret_task,
                origin="retention", actor="retention", requested_at=NOW, attempted_at=NOW, deleted_at=None,
                cinder_endpoint=SCOPE_A[0], project_id=SCOPE_A[1],
            ))
        with pytest.raises(Conflict, match="expired"):
            db.create_task(
                task_type="restore", volume_id=OTHER_VOLUME, source_backup_id=ret_uuid.lower(),
                source_cluster_id=cluster_a, dest_cluster_id=cluster_a,
                created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
            )

        # Unrelated cluster remains isolated and stores canonical lowercase UUID.
        restore_id, created = db.create_task(
            task_type="restore", volume_id=VOLUME, source_backup_id=upper_uuid,
            source_cluster_id=cluster_b, dest_cluster_id=cluster_b,
            created_by="admin", status="queued", idempotency_key=f"restore:{uuid4().hex}",
        )
        assert created is True
        assert db.get_task(restore_id)["source_backup_id"] == raw_uuid.lower()

    # HTTP POST /backups/<task_id>/restore normalizes legacy uppercase source_backup_id.
    admin = pg_app.test_client()
    csrf = _login(admin, "admin", "test-password")
    with pg_app.app_context():
        task_b = _backup_task(cluster_b, upper_uuid, volume_id=OTHER_VOLUME, age_days=1)
    with patch("app.routes.backups.OpenStackClient") as client_cls:
        client_cls.return_value.get_backup.return_value = _make_backup(raw_uuid, volume_id=OTHER_VOLUME)
        resp = admin.post(
            f"/backups/{task_b}/restore",
            data={"dest_cluster_id": str(cluster_b), "csrf_token": csrf},
            follow_redirects=False,
        )
    assert resp.status_code == 302
    with pg_app.app_context():
        with db.db_cursor() as conn:
            restored = conn.execute(select(tasks).where(
                tasks.c.task_type == "restore",
                tasks.c.source_cluster_id == cluster_b,
                tasks.c.volume_id == OTHER_VOLUME,
            )).mappings().first()
            assert restored is not None
            assert restored["source_backup_id"] == raw_uuid.lower()
            assert raw_uuid.lower() in restored["idempotency_key"]
