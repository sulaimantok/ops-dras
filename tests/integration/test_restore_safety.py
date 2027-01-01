import re
import socket
import threading
import time
from unittest.mock import Mock, patch

from app import db
from app.services.openstack import OpenStackError
from config import Config
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client)
    resp = client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
    )
    assert resp.status_code == 302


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


def _create_succeeded_backup(cluster_id, volume_name, backup_id=None, volume_id=None):
    bkp_id = backup_id or f"bkp-{volume_name}"
    vol_id = volume_id or f"vol-{volume_name}"
    task_id, _ = db.create_task(
        "backup",
        volume_id=vol_id,
        volume_name=volume_name,
        source_cluster_id=cluster_id,
    )
    set_task_fields(task_id, source_backup_id=bkp_id, status="succeeded", stage="succeeded")
    return task_id


def _create_user_client(app, username, role, password="long-test-password"):
    with app.app_context():
        db.create_user(username, password, role=role)
    c = app.test_client()
    _login(c, username=username, password=password)
    return c


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_without_confirmation_rejected_before_openstack(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    prot_client.return_value.get_backup.return_value = {"status": "available"}
    token = _session_csrf_token(client)
    resp = client.post(
        f"/backups/{backup_task_id}/restore",
        data={
            "csrf_token": token,
            "dest_cluster_id": str(cluster_id),
            "dest_volume_id": "vol-target",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert f"/protection?tab=restore&recovery_q=bkp-db-main&select={backup_task_id}" in resp.headers["Location"]
    followed = client.get(resp.headers["Location"])
    assert followed.status_code == 200
    assert b"confirmation" in followed.data.lower()
    openstack_client.assert_not_called()
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.protection.OpenStackClient")
@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_with_mismatched_confirmation_rejected_before_openstack(openstack_client, prot_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    prot_client.return_value.get_backup.return_value = {"status": "available"}
    for bad_confirm in ("vol-other", " vol-target "):
        token = _session_csrf_token(client)
        resp = client.post(
            f"/backups/{backup_task_id}/restore",
            data={
                "csrf_token": token,
                "dest_cluster_id": str(cluster_id),
                "dest_volume_id": "vol-target",
                "confirm_overwrite_volume_id": bad_confirm,
            },
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert f"/protection?tab=restore&recovery_q=bkp-db-main&select={backup_task_id}" in resp.headers["Location"]
        followed = client.get(resp.headers["Location"])
        assert followed.status_code == 200
        assert b"confirmation" in followed.data.lower()

    openstack_client.assert_not_called()
    with client.application.app_context():
        assert db.count_tasks(task_type="restore") == 0


@patch("app.routes.backups.OpenStackClient")
def test_restore_overwrite_with_exact_confirmation_succeeds_and_audits_volume_id(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    openstack_client.return_value.get_volume.return_value = {"id": "vol-target", "status": "available", "size": 80}
    openstack_client.return_value.get_backup.return_value = {"id": "bkp-db-main", "status": "available", "size": 80}
    token = _session_csrf_token(client)
    resp = client.post(
        f"/backups/{backup_task_id}/restore",
        data={
            "csrf_token": token,
            "dest_cluster_id": str(cluster_id),
            "dest_volume_id": "vol-target",
            "confirm_overwrite_volume_id": "vol-target",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/backups")
    openstack_client.return_value.get_volume.assert_called_once_with("vol-target")
    with client.application.app_context():
        restores = db.list_tasks(task_type="restore")
        assert len(restores) == 1
        assert restores[0]["dest_volume_id"] == "vol-target"
        audits = [
            log for log in db.list_audit_logs()
            if log["action"] == "restore.queued" and log["resource_id"] == str(restores[0]["id"])
        ]
        assert len(audits) == 1
        assert "vol-target" in (audits[0]["details"] or "")


@patch("app.routes.backups.OpenStackClient")
def test_restore_new_volume_does_not_require_overwrite_confirmation(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    token = _session_csrf_token(client)
    resp = client.post(
        f"/backups/{backup_task_id}/restore",
        data={
            "csrf_token": token,
            "dest_cluster_id": str(cluster_id),
            "dest_volume_id": "",
        },
        follow_redirects=False,
    )

    assert resp.status_code == 302
    openstack_client.return_value.get_volume.assert_not_called()
    with client.application.app_context():
        restores = db.list_tasks(task_type="restore")
        assert len(restores) == 1
        assert restores[0]["dest_volume_id"] is None


def _session_csrf_token(client):
    with client.session_transaction() as sess:
        return sess.setdefault("csrf_token", "test-csrf-token")


@patch("app.routes.backups.OpenStackClient")
def test_restore_role_enforcement_viewer_denied_operator_allowed(openstack_client, app):
    with app.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    viewer = _create_user_client(app, "viewer-user", "viewer")
    viewer_token = _session_csrf_token(viewer)
    viewer_resp = viewer.post(
        f"/backups/{backup_task_id}/restore",
        data={
            "csrf_token": viewer_token,
            "dest_cluster_id": str(cluster_id),
            "dest_volume_id": "vol-target",
            "confirm_overwrite_volume_id": "vol-target",
        },
    )
    assert viewer_resp.status_code == 403
    openstack_client.assert_not_called()
    with app.app_context():
        assert db.count_tasks(task_type="restore") == 0

    openstack_client.return_value.get_volume.return_value = {"id": "vol-target", "status": "available", "size": 80}
    openstack_client.return_value.get_backup.return_value = {"id": "bkp-db-main", "status": "available", "size": 80}
    operator = _create_user_client(app, "operator-user", "operator")
    op_token = _session_csrf_token(operator)
    op_resp = operator.post(
        f"/backups/{backup_task_id}/restore",
        data={
            "csrf_token": op_token,
            "dest_cluster_id": str(cluster_id),
            "dest_volume_id": "vol-target",
            "confirm_overwrite_volume_id": "vol-target",
        },
    )
    assert op_resp.status_code == 302
    assert op_resp.headers["Location"].endswith("/backups")
    with app.app_context():
        assert db.count_tasks(task_type="restore") == 1


def test_restore_and_delete_require_csrf_token(client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        backup_task_id = _create_succeeded_backup(cluster_id, "db-main")

    assert client.post(
        f"/backups/{backup_task_id}/restore",
        data={"dest_cluster_id": str(cluster_id)},
    ).status_code == 400
    assert client.post(f"/backups/{backup_task_id}/delete", data={}).status_code == 400


def test_tasks_page_removes_restore_form_and_links_to_protection_filtered_by_backup_id(app):
    with app.app_context():
        cluster_id = _create_cluster("prod")
        _create_succeeded_backup(cluster_id, "db-main", backup_id="bkp-unique-123")

    admin = app.test_client()
    _login(admin)
    resp = admin.get("/backups")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert not re.search(r'<form[^>]+action="/backups/\d+/restore"', html)
    assert "/protection?recovery_q=bkp-unique-123" in html

    viewer = _create_user_client(app, "viewer-ro", "viewer")
    viewer_html = viewer.get("/backups").data.decode()
    assert not re.search(r'<form[^>]+action="/backups/\d+/restore"', viewer_html)
    assert "/protection?recovery_q=bkp-unique-123" not in viewer_html


@patch("app.routes.protection.OpenStackClient")
def test_protection_restore_form_includes_empty_overwrite_confirmation_input(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        task_id = _create_succeeded_backup(cluster_id, "db-main")

    openstack_client.return_value.get_backup.return_value = {"status": "available"}
    empty = client.get("/protection")
    assert empty.status_code == 200
    assert b'id="restore-plan-form"' not in empty.data

    resp = client.get(f"/protection?select={task_id}")
    assert resp.status_code == 200
    assert b'name="confirm_overwrite_volume_id" value=""' in resp.data


def test_default_recovery_check_timeout_is_5():
    assert Config.RECOVERY_CHECK_TIMEOUT == 5


@patch("app.routes.protection.OpenStackClient")
def test_protection_paginates_and_searches_over_100_backups_in_db(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_a = _create_cluster("cluster-a")
        cluster_b = _create_cluster("cluster-b")
        _create_succeeded_backup(cluster_a, "vol-oldest-001", backup_id="bkp-oldest-001")
        for i in range(2, 106):
            cid = cluster_b if i % 5 == 0 else cluster_a
            _create_succeeded_backup(cid, f"vol-item-{i:03d}", backup_id=f"bkp-item-{i:03d}")

    openstack_client.return_value.get_backup.return_value = {"status": "available"}

    p1 = client.get("/protection")
    assert p1.status_code == 200
    assert b"105 recovery points" in p1.data
    assert b"Page 1 of 11" in p1.data
    assert openstack_client.return_value.get_backup.call_count == 10

    openstack_client.return_value.get_backup.reset_mock()
    p11 = client.get("/protection?recovery_page=11")
    assert p11.status_code == 200
    assert b"vol-oldest-001" in p11.data
    assert openstack_client.return_value.get_backup.call_count == 5

    openstack_client.return_value.get_backup.reset_mock()
    search = client.get("/protection?recovery_q=vol-oldest-001")
    assert search.status_code == 200
    assert b"1 recovery point" in search.data
    assert b"vol-oldest-001" in search.data
    assert openstack_client.return_value.get_backup.call_count == 1

    openstack_client.return_value.get_backup.reset_mock()
    by_cluster = client.get(f"/protection?recovery_cluster_id={cluster_b}")
    assert by_cluster.status_code == 200
    assert b"21 recovery points" in by_cluster.data
    assert openstack_client.return_value.get_backup.call_count == 10


@patch("app.routes.protection.OpenStackClient")
def test_protection_search_escapes_like_wildcards(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        for name in ("vol_100%_report", "volX100Xreport", "vol_alpha", "volXalpha"):
            _create_succeeded_backup(cluster_id, name, backup_id=f"bkp-{name}")

    openstack_client.return_value.get_backup.return_value = {"status": "available"}

    pct_resp = client.get("/protection?recovery_q=100%25")
    assert pct_resp.status_code == 200
    pct_html = pct_resp.data.decode()
    assert "vol_100%_report" in pct_html
    assert "volX100Xreport" not in pct_html

    us_resp = client.get("/protection?recovery_q=vol_alpha")
    assert us_resp.status_code == 200
    us_html = us_resp.data.decode()
    assert "vol_alpha" in us_html
    assert "volXalpha" not in us_html


def test_tasks_search_escapes_like_wildcards(client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        for name in ("vol_100%_report", "volX100Xreport", "vol_alpha", "volXalpha"):
            _create_succeeded_backup(cluster_id, name, backup_id=f"bkp-{name}")

        pct_names = [row["volume_name"] for row in db.list_tasks(search="100%")]
        assert pct_names == ["vol_100%_report"]
        assert db.count_tasks(search="100%") == 1

        us_names = [row["volume_name"] for row in db.list_tasks(search="vol_alpha")]
        assert us_names == ["vol_alpha"]
        assert db.count_tasks(search="vol_alpha") == 1


@patch("app.routes.protection.OpenStackClient")
def test_protection_dead_cluster_checked_once_and_healthy_cluster_still_checked(openstack_client, client):
    _login(client)
    with client.application.app_context():
        down_id = _create_cluster("region-down")
        healthy_id = _create_cluster("region-healthy")
        for i in range(4):
            _create_succeeded_backup(down_id, f"down-vol-{i}", backup_id=f"down-bkp-{i}")
        for i in range(3):
            _create_succeeded_backup(healthy_id, f"ok-vol-{i}", backup_id=f"ok-bkp-{i}")

    down_client = Mock()
    down_client.get_backup.side_effect = OpenStackError("timed out", code="keystone_network", retryable=True)
    healthy_client = Mock()
    healthy_client.get_backup.return_value = {"status": "available"}

    def make_client(cfg, **kwargs):
        return down_client if cfg["name"] == "region-down" else healthy_client

    openstack_client.side_effect = make_client

    resp = client.get("/protection")
    assert resp.status_code == 200
    html = resp.data.decode()

    assert down_client.get_backup.call_count == 1
    assert healthy_client.get_backup.call_count == 3
    assert html.count("flash-warning") == 1
    assert "region-down" in html
    assert html.count("Not checked") >= 4
    assert html.count('data-live-status="not_checked"') == 4
    assert html.count('data-live-status="available"') == 3
    assert "not verified" in html.lower() or "unverified" in html.lower()


def test_protection_hung_cluster_bounded_by_recovery_check_timeout(client):
    stop_event = threading.Event()
    accepted = []
    held_conns = []
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(10)
    server.settimeout(0.1)
    port = server.getsockname()[1]

    def accept_and_hold():
        while not stop_event.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            accepted.append(1)
            held_conns.append(conn)

    thread = threading.Thread(target=accept_and_hold, daemon=True)
    thread.start()
    try:
        client.application.config["RECOVERY_CHECK_TIMEOUT"] = 0.5
        _login(client)
        with client.application.app_context():
            hung_id = _create_cluster("hung-region", auth_url=f"http://127.0.0.1:{port}/v3")
            for i in range(4):
                _create_succeeded_backup(hung_id, f"hung-vol-{i}", backup_id=f"hung-bkp-{i}")

        t0 = time.monotonic()
        resp = client.get("/protection")
        elapsed = time.monotonic() - t0
    finally:
        stop_event.set()
        server.close()
        for conn in held_conns:
            conn.close()
        thread.join(timeout=2)

    assert resp.status_code == 200
    assert elapsed < 1.5
    assert len(accepted) == 1
    html = resp.data.decode()
    assert "hung-region" in html
    assert html.count('data-live-status="not_checked"') == 4


@patch("app.routes.protection.OpenStackClient")
def test_protection_keeps_404_and_non_available_backups_without_restore_button(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")
        _create_succeeded_backup(cluster_id, "older-vol-1", backup_id="bkp-older-1")
        _create_succeeded_backup(cluster_id, "older-vol-2", backup_id="bkp-older-2")
        for i in range(7):
            _create_succeeded_backup(cluster_id, f"ok-vol-{i}", backup_id=f"bkp-ok-{i}")
        err_task = _create_succeeded_backup(cluster_id, "err-vol", backup_id="bkp-err")
        del_task = _create_succeeded_backup(cluster_id, "del-vol", backup_id="bkp-del")
        gone_task = _create_succeeded_backup(cluster_id, "gone-vol", backup_id="bkp-gone")

    def fake_get_backup(backup_id):
        if backup_id == "bkp-gone":
            raise OpenStackError("not found", http_status=404)
        if backup_id == "bkp-del":
            return {"status": "deleting"}
        if backup_id == "bkp-err":
            return {"status": "error"}
        return {"status": "available"}

    openstack_client.return_value.get_backup.side_effect = fake_get_backup

    resp = client.get("/protection")
    assert resp.status_code == 200
    html = resp.data.decode()

    assert "12 recovery points" in html
    assert "Page 1 of 2" in html
    assert "gone-vol" in html
    assert "Not found" in html
    assert "del-vol" in html
    assert "deleting" in html
    assert "err-vol" in html
    assert f'action="/backups/{gone_task}/restore"' not in html
    assert f'action="/backups/{del_task}/restore"' not in html
    assert f'action="/backups/{err_task}/restore"' not in html
    assert f"select={gone_task}" not in html
    assert f"select={del_task}" not in html
    assert f"select={err_task}" not in html
    assert len(re.findall(r'class="btn btn-secondary select-recovery-btn"', html)) == 7
    assert re.findall(r'action="/backups/(\d+)/restore"', html) == []

    bad_sel = client.get(f"/protection?select={gone_task}")
    assert bad_sel.status_code == 200
    assert b'id="restore-plan-form"' not in bad_sel.data
    assert b"cannot be restored" in bad_sel.data.lower()


def test_delete_succeeded_backup_rejected_by_server_and_hidden_in_ui(app):
    with app.app_context():
        cluster_id = _create_cluster("prod")
        ok_backup = _create_succeeded_backup(cluster_id, "db-ok")
        failed_backup, _ = db.create_task("backup", volume_id="vol-f", volume_name="db-fail", source_cluster_id=cluster_id)
        set_task_fields(failed_backup, status="failed", stage="failed")
        cancelled_backup, _ = db.create_task("backup", volume_id="vol-c", volume_name="db-cancel", source_cluster_id=cluster_id)
        set_task_fields(cancelled_backup, status="cancelled", stage="cancelled")
        ok_restore, _ = db.create_task(
            "restore", volume_id="vol-r", volume_name="db-restored",
            source_backup_id="bkp-db-ok", source_cluster_id=cluster_id, dest_cluster_id=cluster_id,
        )
        set_task_fields(ok_restore, status="succeeded", stage="succeeded")

    admin = app.test_client()
    _login(admin)
    html = admin.get("/backups").data.decode()
    assert f'action="/backups/{ok_backup}/delete"' not in html
    assert f'action="/backups/{failed_backup}/delete"' in html
    assert f'action="/backups/{cancelled_backup}/delete"' in html
    assert f'action="/backups/{ok_restore}/delete"' in html

    token = csrf_token(admin, "/backups")
    reject_resp = admin.post(f"/backups/{ok_backup}/delete", data={"csrf_token": token}, follow_redirects=True)
    assert reject_resp.status_code == 200
    assert b"recovery point" in reject_resp.data.lower()
    with app.app_context():
        assert db.get_task(ok_backup) is not None
        assert db.delete_task(ok_backup) is False
        assert db.get_task(ok_backup) is not None
        assert not any(
            log["action"] == "task.deleted" and log["resource_id"] == str(ok_backup)
            for log in db.list_audit_logs()
        )

    for deletable_id in (failed_backup, cancelled_backup, ok_restore):
        t = csrf_token(admin, "/backups")
        r = admin.post(f"/backups/{deletable_id}/delete", data={"csrf_token": t}, follow_redirects=False)
        assert r.status_code == 302
        with app.app_context():
            assert db.get_task(deletable_id) is None

    with app.app_context():
        another_failed, _ = db.create_task("backup", volume_id="vol-f2", volume_name="db-fail-2", source_cluster_id=cluster_id)
        set_task_fields(another_failed, status="failed", stage="failed")

    for role, username in (("viewer", "del-viewer"), ("operator", "del-operator")):
        user_client = _create_user_client(app, username, role)
        ut = _session_csrf_token(user_client)
        assert user_client.post(f"/backups/{another_failed}/delete", data={"csrf_token": ut}).status_code == 403


@patch("app.routes.protection.OpenStackClient")
def test_protection_bootable_label_handles_strings_and_booleans(openstack_client, client):
    _login(client)
    with client.application.app_context():
        cluster_id = _create_cluster("prod")

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-str-false-0001", "name": "v-str-false", "size": 10, "status": "available", "bootable": "false"},
        {"id": "vol-str-true-00002", "name": "v-str-true", "size": 10, "status": "available", "bootable": "true"},
        {"id": "vol-bool-false-003", "name": "v-bool-false", "size": 10, "status": "available", "bootable": False},
        {"id": "vol-bool-true-0004", "name": "v-bool-true", "size": 10, "status": "available", "bootable": True},
    ]

    resp = client.get(f"/protection?cluster_id={cluster_id}")
    assert resp.status_code == 200
    html = resp.data.decode()

    rows = {}
    for match in re.finditer(r"<tr[^>]*>(.*?)</tr>", html, re.DOTALL):
        row_html = match.group(1)
        for name in ("v-str-false", "v-str-true", "v-bool-false", "v-bool-true"):
            if f"<strong>{name}</strong>" in row_html:
                rows[name] = row_html

    assert set(rows.keys()) == {"v-str-false", "v-str-true", "v-bool-false", "v-bool-true"}
    assert "bootable" not in rows["v-str-false"].lower()
    assert "bootable" not in rows["v-bool-false"].lower()
    assert "bootable" in rows["v-str-true"].lower()
    assert "bootable" in rows["v-bool-true"].lower()
