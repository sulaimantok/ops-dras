from datetime import datetime
from unittest.mock import patch

from app import db
from app.services.openstack import OpenStackError
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _create_cluster(name):
    return db.create_cluster(
        name=name,
        auth_url=f"https://{name}.example.com:5000/v3",
        auth_method="password",
        username="u",
        password="p",
        user_domain="Default",
        project_name="proj",
        project_domain="Default",
        region="RegionOne",
        verify_ssl=True,
    )


@patch("app.routes.protection.OpenStackClient")
def test_protection_calendar_checks_only_selected_day_and_navigates_months(openstack_client, app, client):
    _login(client)
    with app.app_context():
        cid = _create_cluster("east-prod")
        for day, name in ((10, "vol-dec-10"), (30, "vol-dec-30-a"), (30, "vol-dec-30-b")):
            tid, _ = db.create_task(
                task_type="backup",
                volume_id=f"id-{name}",
                volume_name=name,
                source_cluster_id=cid,
                created_by="admin",
            )
            dt = datetime(2026, 12, day, 9, 10)
            set_task_fields(
                tid,
                status="succeeded",
                stage="succeeded",
                source_backup_id=f"bkp-{name}",
                finished_at=dt,
                updated_at=dt,
            )

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}

    # Filter to 2026-12-30: only the 2 backups from that day should be live-checked
    html_day = client.get("/protection?tab=restore&month=2026-12&day=2026-12-30").data.decode()
    assert "December 2026" in html_day
    assert "3 recorded recovery points" in html_day
    assert "vol-dec-30-a" in html_day
    assert "vol-dec-30-b" in html_day
    assert "vol-dec-10" not in html_day
    assert openstack_client.return_value.get_backup.call_count == 2
    assert 'aria-current="date"' in html_day
    assert "month=2026-11" in html_day
    assert "month=2027-01" in html_day

    # Empty day shows empty state without calling Cinder
    openstack_client.return_value.get_backup.reset_mock()
    html_empty = client.get("/protection?tab=restore&month=2026-12&day=2026-12-15").data.decode()
    assert "No recovery points recorded on" in html_empty
    assert "Show all days" in html_empty
    assert openstack_client.return_value.get_backup.call_count == 0


@patch("app.routes.protection.OpenStackClient")
def test_protection_backup_tab_has_no_legacy_badge_classes(openstack_client, app, client):
    _login(client)
    with app.app_context():
        cid = _create_cluster("east-prod")
    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-1", "name": "db-main", "size": 80, "status": "available", "bootable": False},
    ]
    html = client.get(f"/protection?tab=backup&cluster_id={cid}").data.decode()
    assert "badge-" not in html
    assert 'class="btn btn-secondary"' in html
    assert 'class="btn btn-primary"' not in html


@patch("app.routes.protection.OpenStackClient")
def test_protection_calendar_bounds_and_invalid_params(openstack_client, app, client):
    _login(client)
    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}

    r_max = client.get("/protection?tab=restore&month=9999-12")
    assert r_max.status_code == 200
    html_max = r_max.data.decode()
    assert "December 9999" in html_max
    assert 'aria-disabled="true">Next &rsaquo;</span>' in html_max
    assert "month=10000-" not in html_max

    r_min = client.get("/protection?tab=restore&month=0001-01")
    assert r_min.status_code == 200
    html_min = r_min.data.decode()
    assert "0001" in html_min
    assert 'aria-disabled="true">&lsaquo; Prev</span>' in html_min
    assert "month=0000-" not in html_min

    for query in (
        "month=invalid",
        "month=2026-13",
        "month=0000-01",
        "month=9999-12&day=9999-12-31",
        "day=9999-12-31",
        "day=not-a-date",
        "month=invalid&day=not-a-date",
    ):
        resp = client.get(f"/protection?tab=restore&{query}")
        assert resp.status_code == 200, f"failed for {query}: {resp.status_code}"


@patch("app.routes.protection.OpenStackClient")
def test_protection_nojs_preserves_calendar_filter_and_pagination_state(openstack_client, app, client):
    _login(client)
    with app.app_context():
        src = _create_cluster("east-prod")
        dst = _create_cluster("west-dr")
        # Backup on target day (should be checked)
        t_day, _ = db.create_task(
            task_type="backup", volume_id="vol-target", volume_name="target-db",
            source_cluster_id=src, created_by="admin",
        )
        dt_day = datetime(2026, 12, 10, 9, 0)
        set_task_fields(
            t_day, status="succeeded", stage="succeeded",
            source_backup_id="bkp-target-dec10", finished_at=dt_day, updated_at=dt_day,
        )
        # Unrelated backup on a different day (must NOT be live-checked when day=2026-12-10)
        t_other, _ = db.create_task(
            task_type="backup", volume_id="vol-other", volume_name="other-db",
            source_cluster_id=src, created_by="admin",
        )
        dt_other = datetime(2026, 12, 20, 9, 0)
        set_task_fields(
            t_other, status="succeeded", stage="succeeded",
            source_backup_id="bkp-other-dec20", finished_at=dt_other, updated_at=dt_other,
        )

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}
    openstack_client.return_value.list_volumes.side_effect = OpenStackError("boom", http_status=503)

    url = (
        f"/protection?tab=restore&month=2026-12&day=2026-12-10"
        f"&recovery_q=target-db&recovery_cluster_id={src}&select={t_day}"
        f"&target=existing&dest_cluster_id={dst}"
    )
    resp = client.get(url)
    assert resp.status_code == 200
    html = resp.data.decode()

    # Only the selected day's backup was live-checked
    checked_ids = [call.args[0] for call in openstack_client.return_value.get_backup.call_args_list]
    assert checked_ids == ["bkp-target-dec10"]

    # Both No-JS forms & main restore form carry hidden month/day/filter fields
    assert html.count('name="month" value="2026-12"') >= 2
    assert html.count('name="day" value="2026-12-10"') >= 2
    assert html.count('name="recovery_q" value="target-db"') >= 2
    assert html.count(f'name="recovery_cluster_id" value="{src}"') >= 2

    # Retry link in error notice preserves month, day, filter query, and selected backup
    assert "Try again" in html
    assert "month=2026-12" in html
    assert "day=2026-12-10" in html
    assert "recovery_q=target-db" in html
    assert f"recovery_cluster_id={src}" in html

    # Validation redirect from POST /backups/<id>/restore preserves calendar & filter params
    token = csrf_token(client, url)
    post_resp = client.post(
        f"/backups/{t_day}/restore",
        data={
            "csrf_token": token,
            "dest_cluster_id": str(dst),
            "target_mode": "existing",
            "dest_volume_id": "",
            "recovery_q": "target-db",
            "recovery_cluster_id": str(src),
            "month": "2026-12",
            "day": "2026-12-10",
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    loc = post_resp.headers["Location"]
    assert "month=2026-12" in loc
    assert "day=2026-12-10" in loc
    assert "recovery_q=target-db" in loc
    assert f"recovery_cluster_id={src}" in loc
    assert f"select={t_day}" in loc


@patch("app.routes.protection.OpenStackClient")
def test_restore_rejection_with_empty_recovery_q_preserves_page_two(openstack_client, app, client):
    _login(client)
    with app.app_context():
        src = _create_cluster("east-prod")
        dst = _create_cluster("west-dr")
        oldest_id = None
        for i in range(12):
            tid, _ = db.create_task(
                task_type="backup",
                volume_id=f"vol-p2-{i:02d}",
                volume_name=f"vol-p2-{i:02d}",
                source_cluster_id=src,
                created_by="admin",
            )
            dt = datetime(2026, 12, 1 + i, 9, 0)
            set_task_fields(
                tid,
                status="succeeded",
                stage="succeeded",
                source_backup_id=f"bkp-p2-{i:02d}",
                finished_at=dt,
                updated_at=dt,
            )
            if i == 0:
                oldest_id = tid

    openstack_client.return_value.get_backup.return_value = {"status": "available", "size": 80}
    page2_url = f"/protection?tab=restore&recovery_page=2&select={oldest_id}"
    page2_html = client.get(page2_url).data.decode()
    assert 'name="recovery_q" value=""' in page2_html

    token = csrf_token(client, page2_url)
    post_resp = client.post(
        f"/backups/{oldest_id}/restore",
        data={
            "csrf_token": token,
            "dest_cluster_id": str(dst),
            "target_mode": "existing",
            "dest_volume_id": "",
            "recovery_q": "",
            "recovery_page": "2",
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    loc = post_resp.headers["Location"]
    assert "recovery_page=2" in loc
    assert "recovery_q=" not in loc
    assert f"select={oldest_id}" in loc
