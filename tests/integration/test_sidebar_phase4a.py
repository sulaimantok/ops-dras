from unittest.mock import patch

from flask import render_template

from app import db
from tests.conftest import csrf_token, set_task_fields


def _login(client, username="admin", password="test-password"):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def test_sidebar_collapse_toggle_and_per_user_storage_key(app, client):
    with app.app_context():
        admin_user = db.get_user_by_username("admin")
        op_id = db.create_user("op_sidebar", "operator-password-123", "operator")

    _login(client)
    resp = client.get("/dashboard")
    assert resp.status_code == 200
    html = resp.data.decode()

    assert f'data-sidebar-user="{admin_user["id"]}"' in html
    assert f'"opsdras.prefs.v1.{admin_user["id"]}.sidebar_collapsed"' in html
    assert "window.innerWidth > 1079" in html
    assert "document.documentElement.classList.add('sidebar-collapsed', 'sidebar-init')" in html
    assert (
        'id="sidebar-collapse-btn" aria-expanded="true" aria-controls="sidebar-nav" '
        'aria-label="Collapse sidebar"'
    ) in html

    # Tooltip host must sit outside the overflow-y:auto sidebar element.
    tooltip_pos = html.index('id="rail-tooltip"')
    sidebar_pos = html.index('id="sidebar-nav"')
    assert tooltip_pos < sidebar_pos
    assert 'role="tooltip" hidden' in html

    # Footer initials avatar + accessible logout trigger.
    assert '<span class="sidebar-avatar avatar-tone-cobalt" aria-hidden="true">AD</span>' in html
    assert 'data-tooltip="admin · Admin"' in html
    assert 'class="sidebar-logout" href="/logout" aria-label="Log out" data-tooltip="Log out"' in html
    assert '<span class="sidebar-logout-label">Log out</span>' in html

    # Second user gets a distinct scoped localStorage key.
    client.get("/logout")
    _login(client, username="op_sidebar", password="operator-password-123")
    op_html = client.get("/dashboard").data.decode()
    assert f'data-sidebar-user="{op_id}"' in op_html
    assert f'"opsdras.prefs.v1.{op_id}.sidebar_collapsed"' in op_html
    assert f'"opsdras.prefs.v1.{admin_user["id"]}.sidebar_collapsed"' not in op_html
    assert '<span class="sidebar-avatar avatar-tone-cobalt" aria-hidden="true">OP</span>' in op_html
    assert 'data-tooltip="op_sidebar · Operator"' in op_html


def test_nav_aria_current_substrings_and_attention_badge_preserved(app, client):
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
        t2, _ = db.create_task(
            task_type="restore",
            source_cluster_id=c_id,
            dest_cluster_id=c_id,
            volume_id="vol-2",
            volume_name="db-2",
            source_backup_id="bak-2",
            created_by="admin",
        )
        set_task_fields(t1, status="failed", stage="unverified", message="err1")
        set_task_fields(t2, status="failed", stage="unverified", message="err2")

    routes = [
        ("/dashboard", 'href="/dashboard" aria-current="page"', 'data-tooltip="Dashboard"'),
        ("/volumes", 'href="/volumes" aria-current="page"', 'data-tooltip="Volume Inventory"'),
        ("/backups", 'href="/backups" aria-current="page"', 'data-tooltip="Backups"'),
        ("/protection?tab=backup", 'href="/protection?tab=backup" aria-current="page"', 'data-tooltip="Create Backup"'),
        ("/protection?tab=restore", 'href="/protection?tab=restore" aria-current="page"', 'data-tooltip="Recovery"'),
        ("/backup-policies", 'href="/backup-policies" aria-current="page"', 'data-tooltip="Policies"'),
        ("/topology", 'href="/topology" aria-current="page"', 'data-tooltip="DR Topology"'),
        ("/tasks", 'href="/tasks" aria-current="page"', 'data-tooltip="Tasks"'),
        ("/clusters", 'href="/clusters" aria-current="page"', 'data-tooltip="Clusters"'),
        ("/admin", 'href="/admin" aria-current="page"', 'data-tooltip="Administration"'),
    ]
    for path, current_sub, tooltip_sub in routes:
        resp = client.get(path)
        assert resp.status_code == 200
        html = resp.data.decode()
        assert current_sub in html
        assert tooltip_sub in html
        assert '2<span class="sr-only"> tasks needing attention</span>' in html
        assert 'class="nav-count"' in html


def test_login_and_missing_user_id_never_emit_unscoped_key(app):
    with app.test_request_context("/login"):
        with patch("app.get_current_user", return_value=None):
            login_html = render_template("base.html")
        assert "opsdras.prefs.v1." not in login_html
        assert "sidebar-collapse-btn" not in login_html

    with app.test_request_context("/dashboard"):
        with patch(
            "app.get_current_user",
            return_value={"id": None, "username": "ghost", "role": "viewer"},
        ):
            missing_id_html = render_template("base.html")
        assert 'data-sidebar-user=""' in missing_id_html
        assert "opsdras.prefs.v1." not in missing_id_html
        assert "sidebar-collapse-btn" in missing_id_html
