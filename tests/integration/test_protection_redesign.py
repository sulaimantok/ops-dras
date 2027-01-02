from datetime import datetime
import socket
import threading
import time
from unittest.mock import patch

import pytest

from app import db
from app.services.openstack import OpenStackError
from config import Config
from tests.conftest import csrf_token, set_task_fields


class _FixedClockMeta(type):
    # Plain datetimes from the database must still pass isinstance checks.
    def __instancecheck__(cls, instance):
        return isinstance(instance, datetime)


class _FixedClock(datetime, metaclass=_FixedClockMeta):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 24, tzinfo=tz)


@pytest.fixture()
def display_clock_2026(monkeypatch):
    monkeypatch.setattr("app.formatting.datetime", _FixedClock)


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


def _create_cluster(name, auth_url=None):
    return db.create_cluster(
        name=name,
        auth_url=auth_url or f"https://{name}.example/v3",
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


def _create_backup(cluster_id, volume_name, backup_id=None, volume_id=None, status="succeeded",
                   is_incremental=False, finished_at=None):
    bkp_id = backup_id or f"bkp-{volume_name}"
    vol_id = volume_id or f"vol-{volume_name}"
    task_id, _ = db.create_task(
        "backup",
        volume_id=vol_id,
        volume_name=volume_name,
        source_cluster_id=cluster_id,
    )
    fields = {"status": status, "stage": status, "is_incremental": is_incremental}
    if status == "succeeded":
        fields["source_backup_id"] = bkp_id
    if finished_at is not None:
        fields["finished_at"] = finished_at
    set_task_fields(task_id, **fields)
    if finished_at is not None:
        from sqlalchemy import update as sa_update
        from app.db.schema import tasks as tasks_table
        with db.db_cursor() as conn:
            conn.execute(sa_update(tasks_table).where(tasks_table.c.id == task_id).values(updated_at=finished_at))
    return task_id


def _create_user_client(app, username, role, password="long-test-password"):
    with app.app_context():
        db.create_user(username, password, role=role)
    c = app.test_client()
    _login(c, username=username, password=password)
    return c


def test_default_volume_list_timeout_is_12():
    assert Config.VOLUME_LIST_TIMEOUT == 12


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_rejects_smaller_destination_volume(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        task_id = _create_backup(src_id, "db-big", backup_id="bkp-big")

    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-small", "name": "small-target", "status": "available", "size": 20,
    }
    openstack_client.return_value.get_backup.return_value = {
        "id": "bkp-big", "status": "available", "size": 80,
    }
    prot_client.return_value.get_backup.return_value = {"status": "available", "size": 80}

    resp = client.post(
        f"/backups/{task_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "dest_volume_id": "vol-small",
            "confirm_overwrite_volume_id": "vol-small",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert f"/protection?tab=restore&recovery_q=bkp-big&select={task_id}" in resp.headers["Location"]
    followed = client.get(resp.headers["Location"])
    text = followed.data.decode()
    assert followed.status_code == 200
    assert "too small" in text.lower()
    assert "20 GiB" in text
    assert "80 GiB" in text
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_accepts_destination_equal_or_larger(openstack_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        task_id = _create_backup(src_id, "db-ok", backup_id="bkp-ok")

    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-fit", "name": "fit-target", "status": "available", "size": 120,
    }
    openstack_client.return_value.get_backup.return_value = {
        "id": "bkp-ok", "status": "available", "size": 80,
    }

    resp = client.post(
        f"/backups/{task_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "dest_volume_id": "vol-fit",
            "confirm_overwrite_volume_id": "vol-fit",
        },
        follow_redirects=True,
    )

    assert resp.status_code == 200
    assert "could not be verified" not in resp.data.decode().lower()
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 1


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_unknown_source_size_is_blocked(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-down")
        dst_id = _create_cluster("region-b")
        task_id = _create_backup(src_id, "db-unk", backup_id="bkp-unk")

    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-dest", "name": "dest-vol", "status": "available", "size": 40,
    }
    openstack_client.return_value.get_backup.side_effect = OpenStackError(
        "cluster down", code="keystone_network", retryable=True,
    )
    prot_client.return_value.get_backup.side_effect = OpenStackError(
        "cluster down", code="keystone_network", retryable=True,
    )

    resp = client.post(
        f"/backups/{task_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "target_mode": "existing",
            "dest_volume_id": "vol-dest",
            "confirm_overwrite_volume_id": "vol-dest",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert f"/protection?tab=restore&recovery_q=bkp-unk&select={task_id}" in resp.headers["Location"]
    followed = client.get(resp.headers["Location"])
    assert followed.status_code == 200
    text = followed.data.decode()
    assert "overwrite blocked" in text.lower()
    assert "source backup capacity is unknown" in text.lower()
    assert 'role="alert"' in text
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_unknown_dest_size_is_blocked(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        task_id = _create_backup(src_id, "db-ok", backup_id="bkp-ok-src")

    openstack_client.return_value.get_volume.return_value = {
        "id": "vol-mystery", "name": "mystery-vol", "status": "available", "size": None,
    }
    prot_client.return_value.get_backup.return_value = {"status": "available", "size": 80}

    resp = client.post(
        f"/backups/{task_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "target_mode": "existing",
            "dest_volume_id": "vol-mystery",
            "confirm_overwrite_volume_id": "vol-mystery",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    followed = client.get(resp.headers["Location"])
    assert followed.status_code == 200
    text = followed.data.decode()
    assert "overwrite blocked" in text.lower()
    assert "destination volume capacity is unknown" in text.lower()
    assert 'role="alert"' in text
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_confirmation_still_checked_before_size_validation(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        task_id = _create_backup(src_id, "db-guard", backup_id="bkp-guard")

    prot_client.return_value.get_backup.return_value = {"status": "available", "size": 80}
    resp = client.post(
        f"/backups/{task_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "dest_volume_id": "vol-dest",
            "confirm_overwrite_volume_id": "vol-name-not-id",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert f"/protection?tab=restore&recovery_q=bkp-guard&select={task_id}" in resp.headers["Location"]
    followed = client.get(resp.headers["Location"])
    assert followed.status_code == 200
    assert "confirmation" in followed.data.decode().lower()
    openstack_client.assert_not_called()
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.api.OpenStackClient")
def test_api_cluster_volumes_includes_last_backup_metadata_and_handles_missing(
    openstack_client, client, display_clock_2026,
):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("region-b")
        _create_backup(
            cluster_id,
            "db-standby",
            backup_id="bkp-old",
            volume_id="vol-with-bk",
            is_incremental=False,
            finished_at=datetime(2026, 12, 20, 10, 0),
        )
        _create_backup(
            cluster_id,
            "db-standby",
            backup_id="bkp-latest",
            volume_id="vol-with-bk",
            is_incremental=True,
            finished_at=datetime(2026, 12, 21, 23, 15, 30, 500000),
        )
        _create_backup(
            cluster_id,
            "db-standby",
            backup_id="bkp-failed",
            volume_id="vol-with-bk",
            status="failed",
            finished_at=datetime(2026, 12, 22, 1, 0),
        )
        _create_backup(
            cluster_id,
            "db-archive",
            backup_id="bkp-last-year",
            volume_id="vol-last-year",
            finished_at=datetime(2025, 12, 21, 23, 15),
        )

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-with-bk", "name": "db-standby", "size": 120, "status": "available"},
        {"id": "vol-last-year", "name": "db-archive", "size": 40, "status": "available"},
        {"id": "vol-no-bk", "name": "reports-archive", "size": "80", "status": "available"},
        {"id": "vol-unnamed", "name": "", "size": None, "status": "available"},
    ]

    resp = client.get(f"/api/clusters/{cluster_id}/volumes")
    assert resp.status_code == 200
    data = resp.get_json()
    by_id = {v["id"]: v for v in data}

    assert by_id["vol-with-bk"]["last_backup_id"] == "bkp-latest"
    assert by_id["vol-with-bk"]["last_backup_at"] == "21 Dec 23:15 UTC"
    assert by_id["vol-with-bk"]["last_backup_type"] == "Incremental"
    assert by_id["vol-with-bk"]["size"] == 120
    assert by_id["vol-with-bk"]["raw_name"] == "db-standby"

    assert by_id["vol-last-year"]["last_backup_at"] == "21 Dec 2025 23:15 UTC"

    assert by_id["vol-no-bk"]["last_backup_id"] is None
    assert by_id["vol-no-bk"]["last_backup_at"] is None
    assert by_id["vol-no-bk"]["last_backup_type"] is None
    assert by_id["vol-no-bk"]["size"] == 80

    assert by_id["vol-unnamed"]["name"] == "vol-unnamed"
    assert by_id["vol-unnamed"]["raw_name"] == ""
    assert by_id["vol-unnamed"]["size"] is None


@patch("app.routes.api.OpenStackClient")
def test_api_cluster_volumes_returns_friendly_502_on_error(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("region-down")

    openstack_client.return_value.list_volumes.side_effect = OpenStackError(
        "[region-down] keystone timed out", code="keystone_network", retryable=True,
    )

    resp = client.get(f"/api/clusters/{cluster_id}/volumes")
    assert resp.status_code == 502
    payload = resp.get_json()
    assert "region-down is not responding" in payload["error"]
    assert payload["detail"] == "[region-down] keystone timed out"
    assert payload["code"] == "keystone_network"


def _run_hung_server():
    stop_event = threading.Event()
    held = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(5)
    server.settimeout(0.1)
    port = server.getsockname()[1]

    def loop():
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            held.append(conn)

    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return port, stop_event, server, held, t


def test_backup_tab_and_api_bound_hung_source_cluster(client):
    port, stop_event, server, held, thread = _run_hung_server()
    try:
        client.application.config["OPENSTACK_TIMEOUT"] = 30
        client.application.config["RECOVERY_CHECK_TIMEOUT"] = 0.5
        client.application.config["VOLUME_LIST_TIMEOUT"] = 1.0
        _login(client)
        with client.application.app_context():
            hung_id = _create_cluster("region-hung", auth_url=f"http://127.0.0.1:{port}/v3")

        t0 = time.monotonic()
        page = client.get(f"/protection?tab=backup&cluster_id={hung_id}")
        page_elapsed = time.monotonic() - t0

        t1 = time.monotonic()
        api = client.get(f"/api/clusters/{hung_id}/volumes")
        api_elapsed = time.monotonic() - t1
    finally:
        stop_event.set()
        server.close()
        for conn in held:
            conn.close()
        thread.join(timeout=2)

    assert page.status_code == 200
    assert page_elapsed < 1.5
    html = page.data.decode()
    assert "region-hung is not responding" in html
    assert "Try again" in html
    assert "Technical details" in html
    assert 'role="alert"' in html

    assert api.status_code == 502
    assert api_elapsed < 1.5
    assert "region-hung is not responding" in api.get_json()["error"]


@patch("app.routes.protection.OpenStackClient")
def test_protection_tabs_no_js_and_removes_decorative_chrome(openstack_client, client, display_clock_2026):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        t1 = _create_backup(
            src_id, "db-primary", backup_id="bkp-1", finished_at=datetime(2026, 12, 21, 23, 15),
        )
        _create_backup(
            src_id, "web-root", backup_id="bkp-2", finished_at=datetime(2026, 12, 21, 21, 5),
        )

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}
    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-small", "name": "small-vol", "size": 20, "status": "available", "bootable": "false"},
        {"id": "vol-ok", "name": "reports-archive", "size": 120, "status": "available", "bootable": "false"},
        {"id": "vol-busy", "name": "busy-vol", "size": 120, "status": "in-use", "bootable": "false"},
        {"id": "vol-mystery", "name": "mystery-vol", "size": None, "status": "available", "bootable": "false"},
    ]

    restore = client.get("/protection")
    r_html = restore.data.decode()
    assert restore.status_code == 200
    assert "21 Dec 23:15 UTC" in r_html
    assert "01 / Create" not in r_html
    assert "RECOVERY POINTS" not in r_html
    assert "CINDER" not in r_html
    assert 'href="/protection?tab=backup"' in r_html
    assert 'href="/protection?tab=restore"' in r_html

    nojs_unselected = client.get(f"/protection?tab=restore&select={t1}&target=existing&dest_cluster_id={dst_id}")
    nu_html = nojs_unselected.data.decode()
    assert nojs_unselected.status_code == 200
    assert "small-vol · 20 GiB &lt; 80 GiB (blocked)" in nu_html
    assert "busy-vol · in-use (blocked)" in nu_html
    assert "mystery-vol · Size unknown (blocked)" in nu_html
    assert "reports-archive · Available · 120 GiB" in nu_html
    assert '<option value="" selected>Select a volume</option>' in nu_html
    assert 'class="lose" id="plan-overwrite-box" hidden' in nu_html

    nojs_blocked = client.get(
        f"/protection?tab=restore&select={t1}&target=existing&dest_cluster_id={dst_id}&dest_volume_id=vol-mystery"
        f"&month=2026-12&day=2026-12-21&recovery_q=db-primary&recovery_cluster_id={src_id}"
    )
    nb_html = nojs_blocked.data.decode()
    assert nojs_blocked.status_code == 200
    assert "Capacity check blocked: target size unknown" in nb_html
    assert 'id="plan-submit-btn" disabled>Overwrite blocked</button>' in nb_html
    assert 'class="lose" id="plan-overwrite-box" hidden' in nb_html
    assert "Switch to create a new volume" in nb_html
    assert "target_mode=new" in nb_html
    assert "month=2026-12" in nb_html
    assert "day=2026-12-21" in nb_html
    assert "recovery_q=db-primary" in nb_html

    # Following the No-JS escape link clears the blocked target, preserves context, and enables submit
    escaped = client.get(
        f"/protection?tab=restore&select={t1}&dest_cluster_id={dst_id}&target_mode=new"
        f"&month=2026-12&day=2026-12-21&recovery_q=db-primary&recovery_cluster_id={src_id}"
    )
    esc_html = escaped.data.decode()
    assert escaped.status_code == 200
    assert "Overwrite blocked" not in esc_html
    assert 'id="plan-target-new" type="radio" name="target_mode" value="new" checked' in esc_html
    assert 'id="plan-submit-btn">Restore to a new volume</button>' in esc_html
    assert 'name="month" value="2026-12"' in esc_html
    assert 'name="day" value="2026-12-21"' in esc_html
    assert 'name="recovery_q" value="db-primary"' in esc_html
    assert f'name="recovery_cluster_id" value="{src_id}"' in esc_html

    nojs = client.get(
        f"/protection?tab=restore&select={t1}&target=existing&dest_cluster_id={dst_id}&dest_volume_id=vol-ok"
    )
    n_html = nojs.data.decode()
    assert nojs.status_code == 200
    assert "reports-archive" in n_html
    assert "None found in ops-dras" in n_html
    assert "Type volume ID vol-ok to continue" in n_html
    assert 'action="/tasks/' in n_html

    backup = client.get(f"/protection?tab=backup&cluster_id={src_id}")
    b_html = backup.data.decode()
    assert backup.status_code == 200
    assert "Last action" not in b_html
    assert "Use latest available" not in b_html
    assert "small-vol" in b_html
    assert 'class="btn btn-secondary"' in b_html
    assert 'class="btn btn-primary"' not in b_html

    legacy_backup = client.get(f"/protection?cluster_id={src_id}")
    assert legacy_backup.status_code == 200
    assert b'id="protection-volume-table"' in legacy_backup.data


@patch("app.routes.protection.OpenStackClient")
def test_protection_roles_viewer_read_only_operator_can_act(openstack_client, app):
    with app.app_context():
        cluster_id = _create_cluster("region-a")
        _create_backup(cluster_id, "db-primary", backup_id="bkp-role")

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}
    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-1", "name": "db-primary", "size": 80, "status": "available", "bootable": "false"},
    ]

    viewer = _create_user_client(app, "viewer-p", "viewer")
    v_restore = viewer.get("/protection").data.decode()
    assert "restore-plan-form" not in v_restore
    assert "Read-only access" in v_restore
    v_backup = viewer.get(f"/protection?tab=backup&cluster_id={cluster_id}").data.decode()
    assert "Read only" in v_backup
    assert "/volumes/backup" not in v_backup

    operator = _create_user_client(app, "operator-p", "operator")
    o_empty = operator.get("/protection").data.decode()
    assert 'id="restore-plan-form"' not in o_empty
    with app.app_context():
        tid = db.list_recovery_points(limit=1)[0]["id"]
    o_restore = operator.get(f"/protection?select={tid}").data.decode()
    assert 'id="restore-plan-form"' in o_restore
    o_backup = operator.get(f"/protection?tab=backup&cluster_id={cluster_id}").data.decode()
    assert "/volumes/backup" in o_backup


@patch("app.routes.volumes.OpenStackClient")
def test_shared_p2_active_nav_utc_filter_default_backup_mode_and_flash_roles(
    openstack_client, client, display_clock_2026,
):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("region-a")
        bk_id = _create_backup(
            cluster_id, "db-primary", backup_id="bkp-ts", finished_at=datetime(2026, 12, 21, 23, 15),
        )

    nav_checks = [
        ("/dashboard", 'href="/dashboard" aria-current="page"'),
        ("/volumes", 'href="/volumes" aria-current="page"'),
        ("/backups", 'href="/backups" aria-current="page"'),
        ("/protection?tab=backup", 'href="/protection?tab=backup" aria-current="page"'),
        ("/protection?tab=restore", 'href="/protection?tab=restore" aria-current="page"'),
        ("/backup-policies", 'href="/backup-policies" aria-current="page"'),
        ("/topology", 'href="/topology" aria-current="page"'),
        ("/tasks", 'href="/tasks" aria-current="page"'),
        ("/clusters", 'href="/clusters" aria-current="page"'),
        ("/admin", 'href="/admin" aria-current="page"'),
    ]
    for path, expected in nav_checks:
        resp = client.get(path)
        assert resp.status_code == 200
        assert expected in resp.data.decode()

    assert "21 Dec 23:15 UTC" in client.get("/dashboard").data.decode()
    assert "21 Dec 23:15 UTC" in client.get("/tasks").data.decode()
    assert "21 Dec 23:15 UTC" in client.get(f"/backups?detail={bk_id}").data.decode()
    assert "UTC" in client.get("/admin").data.decode()

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-1", "name": "db-primary", "size": 80, "status": "available", "bootable": "false"},
    ]
    vol_html = client.get(f"/volumes?cluster_id={cluster_id}").data.decode()
    assert '<option value="automatic" selected>Automatic</option>' in vol_html

    post_default = client.post(
        "/volumes/backup",
        data={
            "csrf_token": _session_csrf(client),
            "cluster_id": str(cluster_id),
            "volume_id": "vol-1",
            "volume_name": "db-primary",
        },
        follow_redirects=True,
    )
    assert post_default.status_code == 200
    assert 'role="status"' in post_default.data.decode()
    with client.application.app_context():
        latest = db.list_tasks(task_type="backup", limit=1)[0]
        assert latest["backup_mode"] == "automatic"

    err_flash = client.post(
        "/volumes/backup",
        data={"csrf_token": _session_csrf(client), "cluster_id": str(cluster_id)},
        follow_redirects=True,
    )
    assert err_flash.status_code == 200
    assert 'role="alert"' in err_flash.data.decode()
    assert 'aria-live="assertive"' in err_flash.data.decode()


@patch("app.routes.protection.OpenStackClient")
def test_stage2_no_auto_select_and_missing_or_unavailable_select(openstack_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        _create_cluster("region-b")
        ok_id = _create_backup(src_id, "db-primary", backup_id="bkp-ok")
        gone_id = _create_backup(src_id, "db-gone", backup_id="bkp-gone")

    def fake_get_backup(bid):
        if bid == "bkp-gone":
            raise OpenStackError("missing", http_status=404)
        return {"status": "available", "size": 80}

    openstack_client.return_value.get_backup.side_effect = fake_get_backup

    default_html = client.get("/protection").data.decode()
    assert 'id="restore-plan-form"' not in default_html
    assert "Choose a backup from the list to set up a restore." in default_html
    assert "plan-empty" in default_html

    missing_html = client.get("/protection?select=999999").data.decode()
    assert 'id="restore-plan-form"' not in missing_html
    assert "not on this page or cannot be restored" in missing_html.lower()

    gone_html = client.get(f"/protection?select={gone_id}").data.decode()
    assert 'id="restore-plan-form"' not in gone_html
    assert "cannot be restored" in gone_html.lower()

    selected_html = client.get(f"/protection?select={ok_id}").data.decode()
    assert 'id="restore-plan-form"' in selected_html
    assert '<option value="">Select a cluster...</option>' in selected_html
    assert 'option value="' in selected_html


@patch("app.routes.backups.OpenStackClient")
def test_stage2_target_mode_validation_and_redirects_to_protection(openstack_client, client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("region-a")
        c2 = _create_cluster("region-b")
        tid = _create_backup(c1, "db-primary", backup_id="bkp-tm")

    cases = [
        {"target_mode": "new", "dest_volume_id": "vol-existing"},
        {"target_mode": "existing", "dest_volume_id": ""},
        {"target_mode": "bogus", "dest_volume_id": ""},
    ]
    for extra in cases:
        payload = {"csrf_token": _session_csrf(client), "dest_cluster_id": str(c2), **extra}
        resp = client.post(f"/backups/{tid}/restore", data=payload, follow_redirects=False)
        assert resp.status_code == 302
        assert f"/protection?tab=restore&recovery_q=bkp-tm&select={tid}" in resp.headers["Location"]
    openstack_client.assert_not_called()

    # Omitting target_mode retains existing new-volume behavior.
    ok_resp = client.post(
        f"/backups/{tid}/restore",
        data={"csrf_token": _session_csrf(client), "dest_cluster_id": str(c2), "dest_volume_id": ""},
        follow_redirects=False,
    )
    assert ok_resp.status_code == 302
    assert ok_resp.headers["Location"].endswith("/tasks")


@patch("app.routes.protection.OpenStackClient")
def test_stage2_cluster_error_uses_real_reason_not_not_responding(openstack_client, client):
    _login(client)
    with client.application.app_context():
        c_auth = _create_cluster("region-auth")
        c_http = _create_cluster("region-cinder")
        _create_backup(c_auth, "vol-auth", backup_id="bkp-auth")
        _create_backup(c_http, "vol-http", backup_id="bkp-http")

    class FakeAuthClient:
        def get_backup(self, _bid):
            raise OpenStackError("401 unauthorized", code="keystone_auth", http_status=401)

    class FakeHttpClient:
        def get_backup(self, _bid):
            raise OpenStackError("503 unavailable", code="cinder_http", http_status=503)

    openstack_client.side_effect = lambda cfg, **kw: FakeAuthClient() if cfg["name"] == "region-auth" else FakeHttpClient()

    html = client.get("/protection").data.decode()
    assert "Authentication failed on region-auth" in html
    assert "region-cinder returned a temporary Cinder error (HTTP 503)" in html
    assert "is not responding" not in html


@patch("app.routes.protection.OpenStackClient")
def test_stage2_single_cluster_is_preselected_as_destination(openstack_client, client):
    _login(client)
    with client.application.app_context():
        c1 = _create_cluster("only-region")
        tid = _create_backup(c1, "db-only", backup_id="bkp-only")

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 40}
    html = client.get(f"/protection?select={tid}").data.decode()
    assert f'<option value="{c1}" selected>only-region</option>' in html
    assert "Select a cluster..." not in html


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_rejection_on_page_two_backup_keeps_selection_via_recovery_q(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        src_id = _create_cluster("region-a")
        dst_id = _create_cluster("region-b")
        oldest_id = _create_backup(
            src_id, "oldest-page2-vol", backup_id="bkp-oldest-page2",
            finished_at=datetime(2026, 12, 1, 10, 0),
        )
        for i in range(11):
            _create_backup(
                src_id, f"newer-vol-{i:02d}", backup_id=f"bkp-newer-{i:02d}",
                finished_at=datetime(2026, 12, 2 + i, 10, 0),
            )

    prot_client.return_value.get_backup.return_value = {"status": "available", "size": 40}

    resp = client.post(
        f"/backups/{oldest_id}/restore",
        data={
            "csrf_token": _session_csrf(client),
            "dest_cluster_id": str(dst_id),
            "target_mode": "new",
            "dest_volume_id": "vol-conflict",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    location = resp.headers["Location"]
    assert "recovery_q=bkp-oldest-page2" in location
    assert f"select={oldest_id}" in location
    openstack_client.assert_not_called()

    followed = client.get(location)
    assert followed.status_code == 200
    html = followed.data.decode()
    assert 'id="restore-plan-form"' in html
    assert "oldest-page2-vol" in html
    assert "not on this page" not in html.lower()
