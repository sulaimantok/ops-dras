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


@patch("app.routes.volumes.OpenStackClient")
def test_volumes_exact_match_and_timestamp_ordering(openstack_client, app, client):
    _login(client)
    t_10 = datetime(2026, 12, 30, 10, 0)
    t_11 = datetime(2026, 12, 30, 11, 0)
    t_12 = datetime(2026, 12, 30, 12, 0)

    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")

        # Lower ID finished LATER (11:00 UTC)
        id_later, _ = db.create_task(
            task_type="backup", volume_id="vol-A", volume_name="vol-A",
            source_cluster_id=east, created_by="admin",
        )
        set_task_fields(id_later, status="succeeded", stage="succeeded", source_backup_id="bkp-volA-1100", finished_at=t_11, updated_at=t_11)

        # Higher ID finished EARLIER (10:00 UTC)
        id_earlier, _ = db.create_task(
            task_type="backup", volume_id="vol-A", volume_name="vol-A",
            source_cluster_id=east, created_by="admin",
        )
        set_task_fields(id_earlier, status="succeeded", stage="succeeded", source_backup_id="bkp-volA-1000", finished_at=t_10, updated_at=t_10)

        # Overlapping substring volume_id on same cluster (12:00 UTC — must NOT leak into vol-A!)
        id_clone, _ = db.create_task(
            task_type="backup", volume_id="clone-vol-A", volume_name="clone-vol-A",
            source_cluster_id=east, created_by="admin",
        )
        set_task_fields(id_clone, status="succeeded", stage="succeeded", source_backup_id="bkp-clone-1200", finished_at=t_12, updated_at=t_12)

        # Same volume_id on a different cluster (12:00 UTC — must NOT leak into east vol-A!)
        id_other_cluster, _ = db.create_task(
            task_type="backup", volume_id="vol-A", volume_name="vol-A",
            source_cluster_id=west, created_by="admin",
        )
        set_task_fields(id_other_cluster, status="succeeded", stage="succeeded", source_backup_id="bkp-west-1200", finished_at=t_12, updated_at=t_12)

        # Unverified restore incident on clone-vol-A (must NOT leak into vol-A!)
        inc_clone, _ = db.create_task(
            task_type="restore", volume_id="clone-vol-A", volume_name="clone-vol-A",
            source_backup_id="bkp-clone-1200", source_cluster_id=east, dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(inc_clone, status="failed", stage="unverified", message="clone incident")

        assert id_earlier > id_later
        rps = db.list_recovery_points_for_volume(east, "vol-A", limit=3)
        assert [rp["source_backup_id"] for rp in rps] == ["bkp-volA-1100", "bkp-volA-1000"]

        stats = db.backup_stats_for_volumes(east, ["vol-A", "clone-vol-A"])
        assert stats["vol-A"]["count"] == 2
        assert stats["vol-A"]["last_backup_id"] == "bkp-volA-1100"
        assert stats["clone-vol-A"]["count"] == 1

        latest = db.latest_backups_for_volumes(east, ["vol-A", "clone-vol-A"])
        assert latest["vol-A"]["source_backup_id"] == "bkp-volA-1100"
        assert latest["clone-vol-A"]["source_backup_id"] == "bkp-clone-1200"

        assert db.related_restore_incident_for_volume(east, "vol-A") is None
        assert db.related_restore_incident_for_volume(east, "clone-vol-A")["id"] == inc_clone

    openstack_client.return_value.list_volumes.return_value = [
        {"id": "vol-A", "name": "vol-A", "size": 50, "status": "available", "bootable": False},
        {"id": "clone-vol-A", "name": "clone-vol-A", "size": 50, "status": "available", "bootable": False},
    ]

    html = client.get(f"/volumes?cluster_id={east}&selected_vol=vol-A").data.decode()
    drill = html.split('aria-labelledby="drilldown-heading"', 1)[1]
    assert "bkp-volA-1100" in drill
    assert "bkp-volA-1000" in drill
    assert drill.index("bkp-volA-1100") < drill.index("bkp-volA-1000")
    assert "bkp-clone-1200" not in drill
    assert "bkp-west-1200" not in drill
    assert f"Related restore #{inc_clone}" not in drill


@patch("app.routes.volumes.OpenStackClient")
def test_volumes_defaults_to_all_clusters_with_partial_failure_retry(openstack_client, app, client):
    from unittest.mock import Mock
    from app.services.openstack import OpenStackError

    _login(client)
    with app.app_context():
        _create_cluster("east-prod")
        west = _create_cluster("west-dr")

    def fake_client(cfg, **kwargs):
        inst = Mock()
        if cfg["id"] == west:
            inst.list_volumes.side_effect = OpenStackError("down", code="cinder_http", http_status=503, retryable=True)
        else:
            inst.list_volumes.return_value = [
                {"id": "vol-e1", "name": "east-db", "size": 80, "status": "available", "bootable": True},
            ]
        return inst

    openstack_client.side_effect = fake_client

    html = client.get("/volumes").data.decode()
    assert "All clusters (1/2 responded)" in html
    assert "Partial results:" in html
    assert "east-db" in html
    assert "Retry cluster" in html
    assert f"cluster_id={west}" in html
    assert "style=" not in html


@patch("app.services.volume_inventory.OpenStackClient")
@patch("app.routes.volumes.OpenStackClient")
def test_volumes_html_isolates_unexpected_exception_and_passes_shared_deadline(
    routes_openstack_client, inv_openstack_client, app, client,
):
    from unittest.mock import Mock

    _login(client)
    with app.app_context():
        _create_cluster("east-prod")
        west = _create_cluster("west-dr")

    seen_kwargs = []
    secret_marker = "raw-internal-boom-marker"

    def fake_client(cfg, **kwargs):
        seen_kwargs.append((cfg["id"], dict(kwargs)))
        inst = Mock()
        if cfg["id"] == west:
            inst.list_volumes.side_effect = RuntimeError(secret_marker)
        else:
            inst.list_volumes.return_value = [
                {"id": "vol-e1", "name": "east-db", "size": 80, "status": "available", "bootable": True},
            ]
        return inst

    routes_openstack_client.side_effect = fake_client
    inv_openstack_client.side_effect = fake_client

    html = client.get("/volumes").data.decode()
    assert "All clusters (1/2 responded)" in html
    assert "east-db" in html
    assert "Could not load data from west-dr." in html
    assert secret_marker not in html
    assert len(seen_kwargs) == 2
    deadlines = [kw["deadline"] for _, kw in seen_kwargs]
    assert deadlines[0] == deadlines[1]
    assert all(kw["retry_on_401"] is False for _, kw in seen_kwargs)
    assert all(0 < kw["auth_timeout"] <= 5.0 for _, kw in seen_kwargs)

    # API parity check on unexpected non-OpenStackError
    api_resp = client.get("/api/v1/volumes")
    assert api_resp.status_code == 200
    body = api_resp.get_json()
    assert body["partial"] is True
    assert body["responded_clusters"] == 1
    failed = [s for s in body["cluster_statuses"] if not s["ok"]]
    assert len(failed) == 1
    assert failed[0]["error_code"] == "unexpected_error"
    assert failed[0]["error_summary"] == "Could not load data from west-dr."
    assert secret_marker not in api_resp.data.decode()


def test_volumes_shared_deadline_caps_cinder_and_stops_when_expired(app):
    from unittest.mock import Mock
    from app.services.volume_inventory import fetch_volumes_inventory

    with app.app_context():
        cid_slow = _create_cluster("slow-auth")

        now = [100.0]

        def fake_monotonic():
            return now[0]

        auth_resp = Mock(status_code=201, url="https://slow-auth.example.com:5000/v3/auth/tokens")
        auth_resp.headers = {"X-Subject-Token": "tok-1"}
        auth_resp.json.return_value = {
            "token": {
                "project": {"id": "p1"},
                "catalog": [
                    {
                        "type": "block-storage",
                        "endpoints": [{"interface": "public", "url": "https://cinder.example/v3", "region": "RegionOne"}],
                    }
                ],
            }
        }
        vol_resp = Mock(status_code=200, url="https://cinder.example/v3/p1/volumes/detail")
        vol_resp.json.return_value = {"volumes": [{"id": "vol-s1", "name": "slow-db", "size": 10, "status": "available"}]}

        seen_calls = []

        def fake_send(method, url, **kwargs):
            seen_calls.append((method, url, kwargs["timeout"]))
            if method == "POST":
                # Slow auth consumes 4.5s of the shared 12s budget.
                now[0] += 4.5
                return auth_resp
            now[0] += 1.0
            return vol_resp

        with (
            patch("app.services.volume_inventory.time.monotonic", side_effect=fake_monotonic),
            patch("app.services.openstack.time.monotonic", side_effect=fake_monotonic),
            patch("requests.Session.request", side_effect=fake_send),
        ):
            result = fetch_volumes_inventory(cluster_id=cid_slow, volume_timeout=12.0, auth_timeout=5.0)
        assert result["responded_clusters"] == 1
        assert len(seen_calls) == 2
        auth_method, _, auth_timeout_arg = seen_calls[0]
        get_method, _, cinder_timeout_arg = seen_calls[1]
        assert auth_method == "POST" and sum(auth_timeout_arg) <= 5.001
        assert get_method == "GET" and sum(cinder_timeout_arg) <= 7.501

        # Already-expired shared deadline stops immediately before any upstream call.
        expired_calls = []
        with (
            patch("app.services.volume_inventory.time.monotonic", side_effect=[200.0, 220.0, 220.0]),
            patch("requests.Session.request", side_effect=lambda *a, **kw: expired_calls.append(a)),
        ):
            expired_res = fetch_volumes_inventory(cluster_id=cid_slow, volume_timeout=12.0, auth_timeout=5.0)
        assert expired_calls == []
        assert expired_res["all_failed"] is True
        assert expired_res["cluster_statuses"][0]["error_code"] == "timeout"
