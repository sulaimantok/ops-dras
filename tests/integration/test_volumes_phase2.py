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


@patch("app.routes.volumes.OpenStackClient")
def test_volumes_coverage_tabs_drilldown_and_no_inline_styles(openstack_client, app, client):
    _login(client)
    long_name = "production-financial-ledger-primary-replication-volume-cluster-east-001"
    with app.app_context():
        cid = _create_cluster("east-prod")
        for i in range(4):
            tid, _ = db.create_task(
                task_type="backup",
                volume_id="vol-covered-0001",
                volume_name=long_name,
                source_cluster_id=cid,
                created_by="admin",
            )
            set_task_fields(tid, status="succeeded", stage="succeeded", source_backup_id=f"bkp-cov-{i}")

        inc_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-covered-0001",
            volume_name=long_name,
            source_backup_id="bkp-cov-3",
            source_cluster_id=cid,
            dest_cluster_id=cid,
            created_by="admin",
        )
        set_task_fields(inc_id, status="failed", stage="unverified", message="Result unknown in test")

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-covered-0001", "name": long_name, "size": 120, "status": "available", "bootable": True},
        {"id": "vol-unbacked-002", "name": "scratch-temp-02", "size": 40, "status": "in-use", "bootable": False},
    ]

    html_all = client.get(f"/volumes?cluster_id={cid}&selected_vol=vol-covered-0001").data.decode()
    assert "style=" not in html_all
    assert "badge-" not in html_all
    assert "east-prod cluster &mdash; live list" in html_all or "east-prod cluster" in html_all
    assert "All (2)" in html_all
    assert "With backup (1)" in html_all
    assert "Without backup (1)" in html_all
    assert long_name in html_all
    assert "vol-covered-0001" in html_all
    assert "Copy ID" in html_all
    assert f"Related restore #{inc_id}" in html_all
    assert "Result unknown" in html_all
    assert "/protection?tab=restore&amp;recovery_q=bkp-cov-3" in html_all
    assert "/protection?tab=restore&amp;recovery_q=bkp-cov-0" not in html_all

    html_with = client.get(f"/volumes?cluster_id={cid}&coverage=with_backup").data.decode()
    assert long_name in html_with
    assert "scratch-temp-02" not in html_with

    html_without = client.get(f"/volumes?cluster_id={cid}&coverage=without_backup").data.decode()
    assert "scratch-temp-02" in html_without
    assert long_name not in html_without


@patch("app.routes.volumes.OpenStackClient")
def test_volumes_viewer_is_read_only(openstack_client, app, client):
    with app.app_context():
        cid = _create_cluster("east-prod")
        db.create_user("viewer2", "viewer-password-123", "viewer")

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-v-1", "name": "viewer-vol", "size": 20, "status": "available", "bootable": False},
    ]

    _login(client, username="viewer2", password="viewer-password-123")
    html = client.get(f"/volumes?cluster_id={cid}").data.decode()
    assert "Read only" in html
    assert "/volumes/backup" not in html
