from datetime import datetime, timezone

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


def test_topology_requires_login(client):
    resp = client.get("/topology", follow_redirects=False)
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]


def test_topology_empty_state_uses_real_cluster_count_and_exact_nav(app, client):
    _login(client)
    with app.app_context():
        _create_cluster("east-prod")
        _create_cluster("west-dr")

    resp = client.get("/topology")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert 'href="/topology" aria-current="page"' in html
    assert "No active or unresolved restore routes" in html
    assert "2 configured clusters" in html
    assert 'href="/protection?tab=restore"' in html
    assert 'href="/backups"' in html


def test_topology_renders_unverified_and_importing_routes_honestly(app, client):
    _login(client)
    now = datetime(2026, 12, 30, 19, 42, tzinfo=timezone.utc).replace(tzinfo=None)
    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")

        unk_id, _ = db.create_task(
            task_type="restore",
            volume_id="00000000-0000-4000-8000-000000001002",
            volume_name="ledger-db-01",
            source_backup_id="bkp-ledger",
            source_cluster_id=east,
            dest_cluster_id=west,
            dest_volume_id="00000000-0000-4000-8000-000000000848",
            dest_volume_name="ledger-dr-01",
            created_by="admin",
        )
        set_task_fields(
            unk_id,
            status="failed",
            stage="unverified",
            message="Timed out polling restore status",
            restore_requested_at=now,
            updated_at=now,
        )

        imp_id, _ = db.create_task(
            task_type="restore",
            volume_id="00000000-0000-4000-8000-000000001003",
            volume_name="media-assets-01",
            source_backup_id="bkp-media",
            source_cluster_id=east,
            dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(
            imp_id,
            status="running",
            stage="importing",
            message="Importing backup record",
            updated_at=now,
        )

    # Seed a session-only passing test for both clusters
    with client.session_transaction() as sess:
        sess["cluster_test_results"] = {
            str(east): {"ok": True, "latency_ms": 42},
            str(west): {"ok": True, "latency_ms": 58},
        }

    resp = client.get("/topology")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert 'href="/topology" aria-current="page"' in html
    assert "ledger-db-01" in html
    assert "Result unknown" in html
    assert "Do not retry blindly" in html
    assert "Stage history not stored in database" in html
    assert "Session test: 2 tests passed" in html
    assert "current browser session only" in html
    assert f'href="/backups?tab=attention&amp;task={unk_id}"' in html
    assert f'href="/topology?task={imp_id}"' in html

    # Switch to importing route via query param
    resp_imp = client.get(f"/topology?task={imp_id}")
    assert resp_imp.status_code == 200
    imp_html = resp_imp.data.decode()
    assert "media-assets-01" in imp_html
    assert "Importing" in imp_html
    assert f'href="/backups?tab=in_progress&amp;task={imp_id}"' in imp_html
    assert "Not yet recorded" in imp_html
