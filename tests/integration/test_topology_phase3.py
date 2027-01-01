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
    assert "Stage timestamps are not stored separately" in html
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


def test_topology_filters_restores_before_limit_behind_25_newer_backups(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")

        # Older live restore (in-progress) and older unverified restore
        old_running_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-old-run",
            volume_name="old-live-restore",
            source_backup_id="bkp-old-run",
            source_cluster_id=east,
            dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(old_running_id, status="running", stage="importing", message="Importing")

        old_unv_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-old-unv",
            volume_name="old-unverified-restore",
            source_backup_id="bkp-old-unv",
            source_cluster_id=east,
            dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(old_unv_id, status="failed", stage="unverified", message="Unknown result")

        # 26 newer running backups and 26 newer failed backups
        for i in range(26):
            bid, _ = db.create_task(
                task_type="backup",
                volume_id=f"vol-nb-{i}",
                volume_name=f"newer-backup-run-{i}",
                source_cluster_id=east,
                created_by="admin",
            )
            set_task_fields(bid, status="running", stage="creating_backup", message="Creating")

            fid, _ = db.create_task(
                task_type="backup",
                volume_id=f"vol-nf-{i}",
                volume_name=f"newer-backup-fail-{i}",
                source_cluster_id=east,
                created_by="admin",
            )
            set_task_fields(fid, status="failed", stage="failed", message="Failed backup")

    html = client.get("/topology").data.decode()
    assert "old-unverified-restore" in html
    assert "old-live-restore" in html
    assert f"task={old_unv_id}" in html
    assert f"task={old_running_id}" in html


def test_backups_resolves_cross_page_tasks_20_21_25_and_handles_missing(app, client):
    _login(client)
    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")
        # Create 25 unverified restores; attention orders by id DESC, so rank 1 = newest, rank 25 = oldest.
        created_ids = []
        for i in range(25):
            tid, _ = db.create_task(
                task_type="restore",
                volume_id=f"vol-r-{i:02d}",
                volume_name=f"restore-item-{i:02d}",
                source_backup_id=f"bkp-r-{i:02d}",
                source_cluster_id=east,
                dest_cluster_id=west,
                created_by="admin",
            )
            set_task_fields(tid, status="failed", stage="unverified", message=f"Unknown {i:02d}")
            created_ids.append(tid)

        ranked_ids = list(reversed(created_ids))
        rank_20_id = ranked_ids[19]
        rank_21_id = ranked_ids[20]
        rank_25_id = ranked_ids[24]

        # Also create an in-progress restore that is NOT in attention tab
        other_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-other-prog",
            volume_name="in-progress-only-vol",
            source_backup_id="bkp-other-prog",
            source_cluster_id=east,
            dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(other_id, status="running", stage="importing", message="Running")

    # Verify Topology lists all 25 and links directly to rank 20, 21, and 25
    topo_html = client.get("/topology").data.decode()
    for target_id in (rank_20_id, rank_21_id, rank_25_id):
        assert f'href="/backups?tab=attention&amp;task={target_id}"' in client.get(f"/topology?task={target_id}").data.decode()
    assert f"task={rank_25_id}" in topo_html

    # Each ranked task opens directly to its own detail panel on the correct page
    for target_id, expected_page in ((rank_20_id, "Page 1 of 2"), (rank_21_id, "Page 2 of 2"), (rank_25_id, "Page 2 of 2")):
        resp = client.get(f"/backups?tab=attention&task={target_id}")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert expected_page in html
        assert f'data-select-task="{target_id}"' in html
        assert f'data-task-id="{target_id}" data-detail-group="attention" data-stage="unverified">' in html
        assert "is unavailable in this tab" not in html
        assert f'data-checklist-task="{target_id}" data-checklist-user="admin"' in html
        assert f'data-focus-key="checklist-{target_id}-0"' in html
        assert f'data-focus-key="details-{target_id}"' in html

    # Absent ID and wrong-tab ID must render explicit unavailable notice and NOT select another incident
    for missing_id in (999999, other_id):
        resp = client.get(f"/backups?tab=attention&task={missing_id}")
        assert resp.status_code == 200
        html = resp.data.decode()
        assert f"Task #{missing_id} is unavailable in this tab." in html
        assert 'aria-current="true"' not in html
        assert "inc-queue-card is-warn is-selected" not in html
