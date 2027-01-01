from datetime import datetime, timedelta, timezone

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


def test_dashboard_separates_unverified_from_failed_and_renders_activity(app, client):
    _login(client)
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    with app.app_context():
        east = _create_cluster("east-prod")
        west = _create_cluster("west-dr")

        # Succeeded backups across different UTC days (within 7d, 14d, 30d, and >30d)
        for days_ago, count in ((0, 2), (5, 1), (10, 1), (20, 1), (40, 1)):
            for i in range(count):
                tid, _ = db.create_task(
                    task_type="backup",
                    volume_id=f"vol-d{days_ago}-{i}",
                    volume_name=f"db-d{days_ago}-{i}",
                    source_cluster_id=east,
                    created_by="admin",
                )
                set_task_fields(
                    tid,
                    status="succeeded",
                    stage="succeeded",
                    source_backup_id=f"bkp-d{days_ago}-{i}",
                    finished_at=now - timedelta(days=days_ago),
                    updated_at=now - timedelta(days=days_ago),
                )

        # Confirmed failed backup (not unverified, not superseded)
        failed_id, _ = db.create_task(
            task_type="backup",
            volume_id="vol-fail",
            volume_name="cache-fail-01",
            source_cluster_id=east,
            created_by="admin",
        )
        set_task_fields(failed_id, status="failed", stage="failed", message="quota exceeded")

        # Active importing cross-cluster restore
        imp_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-imp",
            volume_name="media-assets-01",
            source_backup_id="bkp-media",
            source_cluster_id=east,
            dest_cluster_id=west,
            created_by="admin",
        )
        set_task_fields(imp_id, status="running", stage="importing", message="Importing backup record")

        # Unverified restore (highest priority incident, also latest restore!)
        unk_id, _ = db.create_task(
            task_type="restore",
            volume_id="vol-ledger",
            volume_name="ledger-db-01",
            source_backup_id="bkp-ledger",
            source_cluster_id=east,
            dest_cluster_id=west,
            dest_volume_name="ledger-dr-01",
            created_by="admin",
        )
        set_task_fields(unk_id, status="failed", stage="unverified", message="Timed out waiting for restore")

        # Verify daily counts helper windows
        series_30 = db.daily_backup_counts(days=30, now=now)
        assert len(series_30) == 30
        assert sum(d["count"] for d in series_30) == 5
        assert sum(d["count"] for d in series_30[-14:]) == 4
        assert sum(d["count"] for d in series_30[-7:]) == 3

    html = client.get("/dashboard").data.decode()
    assert f"#{unk_id}" in html
    assert "Result unknown" in html
    assert "Importing" in html
    assert "Excl. result unknown" in html
    assert 'href="/backups?tab=attention"' in html
    assert "badge-" not in html
    assert "table-scroll" not in html
    assert "8 most recent recorded tasks" in html
    assert "Last 30 days" in html
    assert "Last 14 days" in html
    assert "Last 7 days" in html
    assert f"task #{unk_id}" in html
    # Last restore must say Result unknown, not Failed
    last_restore_chunk = html.split("Last restore:", 1)[1].split("</div>", 1)[0]
    assert "Result unknown" in last_restore_chunk
    assert "Failed" not in last_restore_chunk
    # Failed KPI must be 1 (excluding unverified), Needs attention KPI must be 2
    failed_chunk = html.split('<span class="kpi-label">Failed</span>', 1)[1].split("</article>", 1)[0]
    assert '<strong class="kpi-num">1</strong>' in failed_chunk
    att_chunk = html.split('<span class="kpi-label">Needs attention</span>', 1)[1].split("</article>", 1)[0]
    assert '<strong class="kpi-num">2</strong>' in att_chunk
    assert "1 result unknown" in att_chunk


def test_dashboard_activity_postgres_compatible(pg_app):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with pg_app.app_context():
        cid = _create_cluster("pg-east")
        tid, _ = db.create_task(
            task_type="backup",
            volume_id="vol-pg-1",
            volume_name="pg-vol",
            source_cluster_id=cid,
            created_by="admin",
        )
        set_task_fields(
            tid,
            status="succeeded",
            stage="succeeded",
            source_backup_id="bkp-pg-1",
            finished_at=now,
            updated_at=now,
        )
        series = db.daily_backup_counts(days=7, now=now)
        assert sum(d["count"] for d in series) == 1
        month_counts = db.monthly_recovery_point_counts(now.year, now.month)
        assert month_counts.get(now.date().isoformat()) == 1
