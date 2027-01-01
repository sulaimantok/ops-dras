from datetime import datetime
from unittest.mock import patch

from app import db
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
