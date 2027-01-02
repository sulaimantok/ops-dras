from unittest.mock import patch

from app import db
from app.db.schema import clusters
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def test_attention_count_cached_and_skipped_for_fragment_and_login(client):
    real_counts = db.task_tab_counts
    with patch("app.db.task_tab_counts", wraps=real_counts) as spy:
        resp_login = client.get("/login")
        assert resp_login.status_code == 200
        assert spy.call_count == 0

        _login(client)

        spy.reset_mock()
        resp_tasks = client.get("/tasks")
        assert resp_tasks.status_code == 200
        assert spy.call_count == 1

        spy.reset_mock()
        resp_frag = client.get("/tasks/fragment")
        assert resp_frag.status_code == 200
        assert spy.call_count == 1

        spy.reset_mock()
        resp_frag_legacy = client.get("/backups/fragment")
        assert resp_frag_legacy.status_code == 200
        assert spy.call_count == 1


def test_sidebar_badge_accessible_text_and_breadcrumb_landmark(app, client):
    _login(client)
    with app.app_context():
        c_id = db.create_cluster(
            name="east-prod",
            auth_url="https://east.example.com:5000/v3",
            auth_method="password",
            username="u",
            password="p",
            user_domain="Default",
            project_name="proj",
            project_domain="Default",
            region="RegionOne",
            verify_ssl=True,
        )
        t1, _ = db.create_task(
            task_type="restore",
            source_cluster_id=c_id,
            dest_cluster_id=c_id,
            volume_id="vol-1",
            volume_name="db-1",
            source_backup_id="bak-1",
            created_by="admin",
        )
        set_task_fields(t1, status="failed", stage="unverified", message="boom")

    html = client.get("/dashboard").data.decode()
    assert '1<span class="sr-only"> task needing attention</span>' in html
    assert '<nav class="crumb" aria-label="Breadcrumb">' in html
    assert '<span aria-current="page"><strong>Dashboard</strong></span>' in html
    assert 'href="/dashboard" aria-current="page"' in html

    with app.app_context():
        t2, _ = db.create_task(
            task_type="restore",
            source_cluster_id=c_id,
            dest_cluster_id=c_id,
            volume_id="vol-2",
            volume_name="db-2",
            source_backup_id="bak-2",
            created_by="admin",
        )
        set_task_fields(t2, status="failed", stage="unverified", message="boom2")

    html_two = client.get("/dashboard").data.decode()
    assert '2<span class="sr-only"> tasks needing attention</span>' in html_two


def test_clusters_empty_state_role_aware_and_delete_uses_data_attribute(app, client):
    _login(client)
    admin_empty = client.get("/clusters").data.decode()
    assert "Add New Cluster" in admin_empty

    quoted_name = 'east\'s "prod"'
    with app.app_context():
        db.create_user("viewer1", "viewer-password-123", "viewer")
        db.create_user("op1", "operator-password-123", "operator")
        db.create_cluster(
            name=quoted_name,
            auth_url="https://east.example.com:5000/v3",
            auth_method="password",
            username="u",
            password="p",
            user_domain="Default",
            project_name="proj",
            project_domain="Default",
            region="RegionOne",
            verify_ssl=True,
        )

    admin_list = client.get("/clusters").data.decode()
    assert "onclick=" not in admin_list
    assert "data-confirm-message=" in admin_list
    assert "east&#39;s &#34;prod&#34;" in admin_list or "east&#39;s &quot;prod&quot;" in admin_list

    with app.app_context(), db.db_cursor() as conn:
        conn.execute(clusters.delete())

    client.get("/logout")
    _login(client, username="op1", password="operator-password-123")
    op_empty = client.get("/clusters").data.decode()
    assert "Add New Cluster" not in op_empty
    assert "Ask an administrator" in op_empty

    client.get("/logout")
    _login(client, username="viewer1", password="viewer-password-123")
    viewer_empty = client.get("/clusters").data.decode()
    assert "Add New Cluster" not in viewer_empty
    assert "Ask an administrator" in viewer_empty


def test_attention_count_skips_static_and_api_and_logs_on_exception(client):
    _login(client)
    real_counts = db.task_tab_counts
    with patch("app.db.task_tab_counts", wraps=real_counts) as spy:
        resp_static = client.get("/static/images/favicon.svg")
        assert resp_static.status_code == 200
        assert spy.call_count == 0

        resp_api = client.get("/api/clusters/999999/volumes")
        assert resp_api.status_code in (400, 404)
        assert spy.call_count == 0

    with patch("app.db.task_tab_counts", side_effect=RuntimeError("db down")):
        with patch.object(client.application.logger, "warning", wraps=client.application.logger.warning) as warn_spy:
            resp_err = client.get("/admin")
        assert resp_err.status_code == 200
        assert "nav-count" not in resp_err.data.decode()
        assert warn_spy.call_count == 1
        assert "Failed to compute attention count" in warn_spy.call_args.args[0]
        assert warn_spy.call_args.kwargs.get("exc_info") is True
