from datetime import datetime
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect, text, update as sa_update

from app import db
from app.db.schema import tasks as tasks_table
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
    )
    assert resp.status_code == 302


def _session_csrf(client):
    with client.session_transaction() as sess:
        return sess.setdefault("csrf_token", "test-csrf-token")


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


def _add_task(task_type, volume_name, volume_id, src_id, status="succeeded", stage=None,
              dest_id=None, backup_id=None, dest_volume_id=None, dest_volume_name=None,
              message=None, error_code=None, error_detail=None, idempotency_key=None,
              started_at=None, finished_at=None, restore_requested_at=None, is_incremental=None):
    tid, _ = db.create_task(
        task_type,
        volume_id=volume_id,
        volume_name=volume_name,
        source_backup_id=backup_id,
        source_cluster_id=src_id,
        dest_cluster_id=dest_id,
        dest_volume_id=dest_volume_id,
        dest_volume_name=dest_volume_name,
        status=status,
        message=message or status,
        idempotency_key=idempotency_key,
    )
    updates = {"stage": stage or status}
    if error_code:
        updates["error_code"] = error_code
    if error_detail:
        updates["error_detail"] = error_detail
    if started_at:
        updates["started_at"] = started_at
    if finished_at:
        updates["finished_at"] = finished_at
    if restore_requested_at:
        updates["restore_requested_at"] = restore_requested_at
    if is_incremental is not None:
        updates["is_incremental"] = is_incremental
    set_task_fields(tid, **updates)
    return tid


def _create_user_client(app, username, role, password="long-test-password"):
    with app.app_context():
        db.create_user(username, password, role=role)
    c = app.test_client()
    _login(c, username=username, password=password)
    return c


def test_alembic_migration_upgrade_and_downgrade_dest_volume_name(tmp_path, monkeypatch):
    db_path = tmp_path / "dest_vol_name.sqlite3"
    database_url = f"sqlite:///{db_path}"
    monkeypatch.setenv("DATABASE_URL", database_url)

    alembic = AlembicConfig("alembic.ini")
    alembic.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(alembic, "20261222_04")

    engine = create_engine(database_url)
    try:
        cols_before = {c["name"] for c in inspect(engine).get_columns("tasks")}
        assert "dest_volume_name" not in cols_before

        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO tasks (task_type, status, stage, dest_volume_id) "
                    "VALUES ('restore', 'succeeded', 'succeeded', 'vol-legacy-1')"
                )
            )

        command.upgrade(alembic, "head")
        cols_after = {c["name"]: c for c in inspect(engine).get_columns("tasks")}
        assert "dest_volume_name" in cols_after
        assert cols_after["dest_volume_name"]["nullable"] is True

        with engine.connect() as conn:
            row = conn.execute(text("SELECT dest_volume_id, dest_volume_name FROM tasks")).one()
            assert row == ("vol-legacy-1", None)

        command.downgrade(alembic, "20261222_04")
        cols_down = {c["name"] for c in inspect(engine).get_columns("tasks")}
        assert "dest_volume_name" not in cols_down
        with engine.connect() as conn:
            assert conn.execute(text("SELECT dest_volume_id FROM tasks")).scalar_one() == "vol-legacy-1"

        command.upgrade(alembic, "head")
        assert "dest_volume_name" in {c["name"] for c in inspect(engine).get_columns("tasks")}
    finally:
        engine.dispose()


def test_superseded_failed_backup_moves_to_finished_but_restores_stay_in_attention(client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        # Superseded failed backup -> moves to Finished
        sup_fail = _add_task(
            "backup", "db-superseded", "vol-sup", c1, status="failed", stage="failed",
            message="old timeout", finished_at=datetime(2026, 12, 20, 10, 0),
        )
        _add_task(
            "backup", "db-superseded", "vol-sup", c1, status="succeeded", stage="succeeded",
            backup_id="bkp-sup-ok", finished_at=datetime(2026, 12, 21, 10, 0),
        )
        # Failed backup with newer success on DIFFERENT cluster -> stays in Needs attention
        other_cluster_fail = _add_task(
            "backup", "db-other-cluster", "vol-other", c1, status="failed", stage="failed",
            message="still failing on region-a", finished_at=datetime(2026, 12, 20, 10, 0),
        )
        _add_task(
            "backup", "db-other-cluster", "vol-other", c2, status="succeeded", stage="succeeded",
            backup_id="bkp-other-ok", finished_at=datetime(2026, 12, 21, 10, 0),
        )
        # Failed backup where succeeded backup is OLDER -> stays in Needs attention
        newer_fail = _add_task(
            "backup", "db-regressed", "vol-reg", c1, status="failed", stage="failed",
            message="newest attempt failed", finished_at=datetime(2026, 12, 22, 10, 0),
        )
        _add_task(
            "backup", "db-regressed", "vol-reg", c1, status="succeeded", stage="succeeded",
            backup_id="bkp-reg-old", finished_at=datetime(2026, 12, 21, 10, 0),
        )
        # Failed restore and unverified restore NEVER move out of Needs attention
        failed_restore = _add_task(
            "restore", "web-failed-r", "vol-wr", c1, status="failed", stage="failed",
            dest_id=c2, dest_volume_id="vol-wr-dst", dest_volume_name="web-target",
            message="restore failed",
        )
        unverified_restore = _add_task(
            "restore", "web-unv", "vol-wu", c1, status="failed", stage="unverified",
            dest_id=c2, dest_volume_id="vol-wu-dst", dest_volume_name="web-standby",
            message="OpenStack accepted restore; timed out polling.",
            error_code="restore_timeout", error_detail="restore_timeout detail",
            restore_requested_at=datetime(2026, 12, 22, 4, 40),
        )

        counts = db.task_tab_counts()
        assert counts["attention"] == 4
        assert counts["finished"] == 4
        att_ids = {t["id"] for t in db.list_attention_tasks(limit=20)}
        assert sup_fail not in att_ids
        assert {other_cluster_fail, newer_fail, failed_restore, unverified_restore} == att_ids

    att_html = client.get("/tasks?tab=attention").data.decode()
    assert "Result unknown" in att_html
    assert "Do not retry blindly" in att_html
    assert "web-standby" in att_html
    assert "overwriting web-target" in att_html
    assert "db-superseded" not in att_html
    assert f'action="/tasks/{failed_restore}/delete"' in att_html
    assert f'action="/tasks/{unverified_restore}/delete"' in att_html

    fin_html = client.get("/tasks?tab=finished&result=failed").data.decode()
    assert "db-superseded" in fin_html
    assert "Failed (superseded)" in fin_html


def test_tasks_tabs_legacy_filters_overview_caps_and_empty_search(client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        for i in range(7):
            _add_task("backup", f"fail-{i}", f"vol-f-{i}", c1, status="failed", stage="failed", message="boom")
        for i in range(6):
            _add_task("backup", f"queue-{i}", f"vol-q-{i}", c1, status="queued", stage="queued")
        for i in range(12):
            _add_task(
                "backup", f"ok-{i}", f"vol-o-{i}", c1, status="succeeded", stage="succeeded",
                backup_id=f"bkp-o-{i}",
                started_at=datetime(2026, 12, 21, 10, 0),
                finished_at=datetime(2026, 12, 21, 10, 4),
            )

    ov_html = client.get("/tasks").data.decode()
    assert "Needs attention (<span id=\"tab-count-attention\">7</span>)" in ov_html
    assert "In progress (<span id=\"tab-count-in-progress\">6</span>)" in ov_html
    assert "Finished (<span id=\"tab-count-finished\">12</span>)" in ov_html
    assert "View all 7" in ov_html
    assert "View all 6" in ov_html
    assert "View all 12 finished" in ov_html
    assert "4 min" in ov_html

    legacy_q = client.get("/tasks?status=queued&q=queue-3").data.decode()
    assert "queue-3" in legacy_q
    assert "queue-0" not in legacy_q

    legacy_s = client.get("/tasks?status=succeeded&type=backup&q=ok-5").data.decode()
    assert "ok-5" in legacy_s
    assert "ok-1" not in legacy_s

    empty = client.get("/tasks?tab=finished&q=does-not-exist").data.decode()
    assert "No matching tasks." in empty

    # Tasks link to Protection includes both recovery_q and select
    with client.application.app_context():
        ok_task = db.list_finished_tasks(limit=1, search="ok-5")[0]
    assert f'/protection?recovery_q=bkp-o-5&amp;select={ok_task["id"]}' in legacy_s


@patch("app.routes.backups.OpenStackClient")
def test_overwrite_restore_persists_dest_volume_name_and_legacy_falls_back_to_id(openstack_client, client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        bk = _add_task("backup", "db-primary", "vol-src", c1, status="succeeded", backup_id="bkp-1")
        _add_task(
            "restore", "legacy-vol", "vol-leg-src", c1, dest_id=c2,
            status="running", stage="restoring", dest_volume_id="vol-legacy-id",
            dest_volume_name=None, idempotency_key="restore:bkp-old:2:vol-legacy-id",
        )
        _add_task(
            "restore", "new-vol-restore", "vol-new-src", c1, dest_id=c2,
            status="running", stage="waiting_restore", dest_volume_id="vol-created-id",
            dest_volume_name=None, idempotency_key="restore:bkp-new:2:new",
        )

    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-dst-1", "name": "reports-archive", "status": "available", "size": 120,
    }
    openstack_client.return_value.get_backup.return_value = {
        "id": "bkp-1", "status": "available", "size": 80,
    }

    resp = client.post(
        f"/backups/{bk}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(c2),
            "target_mode": "existing",
            "dest_volume_id": "vol-dst-1",
            "confirm_overwrite_volume_id": "vol-dst-1",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    prog_html = client.get("/tasks?tab=in_progress").data.decode()
    assert "overwriting reports-archive" in prog_html
    assert "overwriting vol-legacy-id" in prog_html
    assert "overwriting vol-created-id" not in prog_html


def test_progress_steps_match_real_worker_stages(client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        _add_task("backup", "bk-vol", "vol-bk", c1, status="running", stage="waiting_backup")
        _add_task("restore", "same-vol", "vol-s", c1, dest_id=c1, status="running", stage="restoring")
        _add_task(
            "restore", "cross-vol", "vol-x", c1, dest_id=c2, status="running", stage="waiting_restore",
            restore_requested_at=datetime(2026, 12, 22, 6, 46),
        )
        # Keep IDs deterministic for step checks
        with db.db_cursor() as conn:
            conn.execute(sa_update(tasks_table).where(tasks_table.c.volume_name == "cross-vol").values(id=99))

    html = client.get("/tasks?tab=in_progress").data.decode()
    assert '<ol class="steps"' in html
    assert "Export record" in html
    assert "Import record" in html
    assert "Creating backup" in html
    assert 'aria-current="step">Waiting for backup</li>' in html
    assert 'aria-current="step">Triggering restore</li>' in html
    assert 'aria-current="step">Waiting for restore</li>' in html

    # Same-cluster restore must NOT include Export/Import record steps
    same_part = html.split("same-vol", 1)[1].split("</article>", 1)[0]
    assert "Export record" not in same_part
    assert "Import record" not in same_part


def test_fragment_endpoint_auth_and_api_tasks_preserved(client):
    unauth = client.get("/tasks/fragment")
    assert unauth.status_code == 401
    assert unauth.get_json()["error"] == "session_expired"

    unauth_legacy = client.get("/backups/fragment")
    assert unauth_legacy.status_code == 401
    assert unauth_legacy.get_json()["error"] == "session_expired"

    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        _add_task("backup", "frag-vol", "vol-fg", c1, status="queued", stage="queued")

    frag = client.get("/tasks/fragment?tab=in_progress")
    assert frag.status_code == 200
    assert frag.headers["Cache-Control"] == "no-store"
    assert b"tasks-fragment-data" in frag.data
    assert b"frag-vol" in frag.data

    frag_legacy = client.get("/backups/fragment?tab=in_progress")
    assert frag_legacy.status_code == 200
    assert frag_legacy.headers["Cache-Control"] == "no-store"
    assert b"tasks-fragment-data" in frag_legacy.data

    api = client.get("/api/tasks")
    assert api.status_code == 200
    assert isinstance(api.get_json(), list)
    assert api.get_json()[0]["volume_name"] == "frag-vol"


def test_tasks_role_controls_viewer_operator_admin(app):
    with app.app_context():
        c1 = _create_cluster("region-a")
        q_id = _add_task("backup", "q-vol", "vol-q", c1, status="queued", stage="queued")
        f_id = _add_task("backup", "f-vol", "vol-f", c1, status="failed", stage="failed")
        ok_id = _add_task("backup", "ok-vol", "vol-o", c1, status="succeeded", stage="succeeded", backup_id="bkp-role")

    viewer = _create_user_client(app, "t-viewer", "viewer")
    v_html = viewer.get("/tasks").data.decode()
    assert f'/tasks/{q_id}/cancel' not in v_html
    assert f'/tasks/{f_id}/delete' not in v_html
    assert "Restore in Protection" not in v_html

    op = _create_user_client(app, "t-op", "operator")
    o_html = op.get("/tasks").data.decode()
    assert f'/tasks/{q_id}/cancel' in o_html
    assert f'/tasks/{f_id}/delete' not in o_html
    assert f'/protection?recovery_q=bkp-role&amp;select={ok_id}' in o_html

    admin = app.test_client()
    _login(admin)
    a_html = admin.get("/tasks").data.decode()
    assert f'/tasks/{q_id}/cancel' in a_html
    assert f'/tasks/{f_id}/delete' in a_html
    assert f'/tasks/{ok_id}/delete' not in a_html


@patch("app.routes.backups.OpenStackClient")
def test_cleared_idempotency_key_new_volume_restore_not_labelled_overwriting(openstack_client, client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        bk = _add_task("backup", "db-anon-src", "vol-anon-src", c1, status="succeeded", backup_id="bkp-anon")
        # Legacy new-volume restore whose idempotency_key was cleared when another restore was queued
        _add_task(
            "restore", "old-new-vol", "vol-src-old", c1, dest_id=c2,
            status="succeeded", stage="succeeded", dest_volume_id="vol-created-old",
            dest_volume_name=None, idempotency_key=None,
        )

    # Unnamed overwrite restore stores dest_volume_id in dest_volume_name as the primary overwrite marker
    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-anon", "name": "", "status": "available", "size": 120,
    }
    openstack_client.return_value.get_backup.return_value = {
        "id": "bkp-anon", "status": "available", "size": 80,
    }

    resp = client.post(
        f"/backups/{bk}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(c2),
            "target_mode": "existing",
            "dest_volume_id": "vol-anon",
            "confirm_overwrite_volume_id": "vol-anon",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    with client.application.app_context():
        restores = [t for t in db.list_tasks(task_type="restore") if t["dest_volume_id"] == "vol-anon"]
        assert len(restores) == 1
        anon_tid = restores[0]["id"]
        assert restores[0]["dest_volume_name"] == "vol-anon"
        # Simulate a later equivalent restore clearing idempotency_key
        set_task_fields(anon_tid, idempotency_key=None)

    fin_html = client.get("/tasks?tab=finished").data.decode()
    assert "overwriting vol-created-old" not in fin_html
    assert "volume vol-created-old" in fin_html

    prog_html = client.get("/tasks?tab=in_progress").data.decode()
    assert "overwriting vol-anon" in prog_html


def test_result_unknown_without_dest_volume_id_does_not_name_source_volume(client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        _add_task(
            "restore", "src-only-db", "vol-src-only", c1, dest_id=c2,
            status="failed", stage="unverified", dest_volume_id=None, dest_volume_name=None,
            message="OpenStack accepted restore; timed out polling.",
            error_code="restore_timeout",
            restore_requested_at=datetime(2026, 12, 22, 4, 40),
        )

    att_html = client.get("/tasks?tab=attention").data.decode()
    assert "Result unknown" in att_html
    assert "Check volume <strong>src-only-db</strong>" not in att_html
    assert "has not been recorded yet" in att_html
    assert "newly created volume" in att_html
    assert "region-b" in att_html


def test_tasks_live_status_omits_aria_live_region(client):
    _login(client)
    html = client.get("/tasks").data.decode()
    tag = html.split('id="tasks-live-status"', 1)[1].split(">", 1)[0]
    lead = html.split('id="tasks-live-status"', 1)[0].rsplit("<", 1)[-1]
    full_tag = lead + 'id="tasks-live-status"' + tag
    assert "role=" not in full_tag
    assert "aria-live=" not in full_tag
