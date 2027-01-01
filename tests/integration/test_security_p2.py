from contextlib import contextmanager
import logging
from pathlib import Path
import secrets
import stat
import subprocess
from unittest.mock import patch

from alembic import command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet
import pytest
from werkzeug.security import generate_password_hash

from app import create_app, db
from config import Config
from tests.conftest import csrf_token


ENV_EXAMPLE_PATH = Path(__file__).resolve().parents[2] / ".env.example"
INIT_ENV_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "init_env.sh"


def _parse_env_file(path):
    values = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value
    return values


def _upgrade_sqlite(database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    alembic = AlembicConfig("alembic.ini")
    command.upgrade(alembic, "head")


def _make_config(database_url, secret_key, admin_password="", admin_username="admin"):
    class CustomConfig(Config):
        TESTING = True
        DATABASE_URL = database_url
        SECRET_KEY = secret_key
        CLUSTER_CREDENTIALS_KEY = Fernet.generate_key().decode()
        SESSION_COOKIE_SECURE = False
        DEFAULT_ADMIN_USERNAME = admin_username
        DEFAULT_ADMIN_PASSWORD = admin_password

    return CustomConfig


def _login(client, username, password):
    token = csrf_token(client, "/login")
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _create_cluster(name="prod-a"):
    return db.create_cluster(
        name=name,
        auth_url=f"https://{name}.example/v3",
        auth_method="password",
        username="user",
        password=secrets.token_urlsafe(12),
        project_name="project",
        project_id="",
        user_domain="Default",
        project_domain="Default",
        region="RegionOne",
        verify_ssl=True,
    )


def test_demoted_admin_loses_admin_pages_and_role_apis_immediately(app):
    admin2_password = secrets.token_urlsafe(16)
    with app.app_context():
        db.create_user("admin2", admin2_password, "admin")

    client = app.test_client()
    assert _login(client, "admin2", admin2_password).status_code == 302
    with client.session_transaction() as sess:
        sess["role"] = "admin"
    assert client.get("/admin").status_code == 200

    with app.app_context():
        db.update_user_role("admin2", "viewer")

    assert client.get("/admin").status_code == 403
    assert client.get("/api/users").status_code == 403
    assert client.get("/api/audit-logs").status_code == 403

    with client.session_transaction() as sess:
        token = sess.setdefault("csrf_token", secrets.token_urlsafe(16))
    assert client.post(
        "/admin/users/admin2/role",
        data={"role": "admin", "csrf_token": token},
    ).status_code == 403
    assert client.post(
        "/api/users/admin2/role",
        data={"role": "admin", "csrf_token": token},
    ).status_code == 403

    with app.app_context():
        assert db.get_user_by_username("admin2")["role"] == "viewer"


@patch("app.routes.clusters.OpenStackClient")
def test_demoted_operator_cannot_queue_backup_or_test_cluster(openstack_client, app):
    op_password = secrets.token_urlsafe(16)
    with app.app_context():
        cluster_id = _create_cluster("ops-cluster")
        db.create_user("op1", op_password, "operator")

    client = app.test_client()
    assert _login(client, "op1", op_password).status_code == 302
    with client.session_transaction() as sess:
        sess["role"] = "operator"

    with app.app_context():
        db.update_user_role("op1", "viewer")

    with client.session_transaction() as sess:
        token = sess.setdefault("csrf_token", secrets.token_urlsafe(16))
    backup_resp = client.post(
        "/volumes/backup",
        data={
            "csrf_token": token,
            "cluster_id": str(cluster_id),
            "volume_id": "vol-1",
            "volume_name": "db-1",
            "backup_mode": "full",
        },
    )
    assert backup_resp.status_code == 403
    test_resp = client.post(
        f"/clusters/{cluster_id}/test",
        data={"csrf_token": token},
    )
    assert test_resp.status_code == 403
    openstack_client.assert_not_called()
    with app.app_context():
        assert db.count_tasks(task_type="backup") == 0


def test_deleted_user_clears_session_on_html_api_and_fragment(app):
    from app.db.schema import users

    def _make_deleted_client(name, role="admin"):
        password = secrets.token_urlsafe(16)
        with app.app_context():
            user_id = db.create_user(name, password, role)
        user_client = app.test_client()
        assert _login(user_client, name, password).status_code == 302
        with app.app_context(), db.db_cursor() as conn:
            conn.execute(users.delete().where(users.c.id == user_id))
        return user_client

    html_client = _make_deleted_client("deleted-html")
    html_resp = html_client.get("/dashboard", follow_redirects=False)
    assert html_resp.status_code == 302
    assert "/login?next=/dashboard" in html_resp.headers["Location"]
    assert any(cookie.startswith("session=;") or "Max-Age=0" in cookie for cookie in html_resp.headers.getlist("Set-Cookie"))
    with html_client.session_transaction() as sess:
        assert "user_id" not in sess
    assert html_client.get("/login", follow_redirects=False).status_code == 200

    api_get_client = _make_deleted_client("deleted-api-get")
    for path in ("/api/tasks", "/api/users"):
        resp = api_get_client.get(path)
        assert resp.status_code == 401
        assert resp.get_json() == {"error": "session_expired"}
        with api_get_client.session_transaction() as sess:
            assert "user_id" not in sess
        api_get_client = _make_deleted_client(f"deleted-{path.replace('/', '-')}")

    api_post_client = _make_deleted_client("deleted-api-post")
    with api_post_client.session_transaction() as sess:
        token = sess.setdefault("csrf_token", secrets.token_urlsafe(16))
    api_post_resp = api_post_client.post(
        "/api/users/admin/role",
        data={"role": "viewer", "csrf_token": token},
    )
    assert api_post_resp.status_code == 401
    assert api_post_resp.get_json() == {"error": "session_expired"}
    with api_post_client.session_transaction() as sess:
        assert "user_id" not in sess
    with app.app_context():
        assert db.get_user_by_username("admin")["role"] == "admin"

    frag_client = _make_deleted_client("deleted-frag")
    frag_resp = frag_client.get("/backups/fragment")
    assert frag_resp.status_code == 401
    assert frag_resp.get_json() == {"error": "session_expired"}
    with frag_client.session_transaction() as sess:
        assert "user_id" not in sess


def test_api_prevents_admin_self_demotion(app):
    other_password = secrets.token_urlsafe(16)
    with app.app_context():
        db.create_user("admin2", other_password, "admin")

    client = app.test_client()
    assert _login(client, "admin", "test-password").status_code == 302
    token = csrf_token(client, "/admin")

    for target_role in ("viewer", "operator"):
        resp = client.post(
            "/api/users/admin/role",
            data={"role": target_role, "csrf_token": token},
        )
        assert resp.status_code == 400
        assert "error" in resp.get_json()
        with app.app_context():
            assert db.get_user_by_username("admin")["role"] == "admin"

    keep_resp = client.post(
        "/api/users/admin/role",
        data={"role": "admin", "csrf_token": token},
    )
    assert keep_resp.status_code == 200
    assert keep_resp.get_json() == {"username": "admin", "role": "admin"}

    other_resp = client.post(
        "/api/users/admin2/role",
        data={"role": "viewer", "csrf_token": token},
    )
    assert other_resp.status_code == 200
    with app.app_context():
        assert db.get_user_by_username("admin2")["role"] == "viewer"


def test_ui_renders_role_from_db_and_caches_user_per_request(app):
    admin2_password = secrets.token_urlsafe(16)
    with app.app_context():
        cluster_id = _create_cluster("ui-cluster")
        db.create_user("admin2", admin2_password, "admin")
        task_id, _ = db.create_task("backup", volume_id="vol-1", volume_name="db-1", source_cluster_id=cluster_id)
        from tests.conftest import set_task_fields
        set_task_fields(task_id, source_backup_id="bak-1", status="succeeded")

    client = app.test_client()
    assert _login(client, "admin2", admin2_password).status_code == 302
    with client.session_transaction() as sess:
        sess["role"] = "admin"
        sess["username"] = "stale-cookie-user"

    before_html = client.get("/dashboard").data.decode()
    assert "admin2" in before_html
    assert "stale-cookie-user" not in before_html
    assert 'href="/admin"' in before_html
    assert '<span class="sidebar-role">Admin</span>' in before_html

    with app.app_context():
        db.update_user_role("admin2", "viewer")

    real_get_user = db.get_user_by_id
    with patch("app.db.get_user_by_id", wraps=real_get_user) as spy:
        dash_resp = client.get("/dashboard")
        assert dash_resp.status_code == 200
        assert spy.call_count == 1
    dash_html = dash_resp.data.decode()
    assert 'href="/admin"' not in dash_html
    assert '<span class="sidebar-role">Viewer</span>' in dash_html
    assert "admin2 &middot; Viewer" in dash_html
    assert "stale-cookie-user" not in dash_html

    clusters_html = client.get("/clusters").data.decode()
    assert "Add New Cluster" not in clusters_html
    assert "Run Test Connection" not in clusters_html
    assert "read-only for your role" in clusters_html

    with patch("app.routes.protection.OpenStackClient") as os_client:
        os_client.return_value.get_backup.return_value = {"status": "available"}
        prot_html = client.get("/protection").data.decode()
    assert "Read-only access." in prot_html

    with app.app_context():
        failed_id, _ = db.create_task("backup", volume_id="vol-2", volume_name="db-2", source_cluster_id=cluster_id)
        set_task_fields(failed_id, status="failed", stage="failed", message="boom")
    frag_html = client.get("/backups/fragment?tab=attention").data.decode()
    assert "Delete task" not in frag_html


@pytest.mark.parametrize("bad_secret", [
    "",
    "   \t ",
    f"short-{secrets.token_hex(4)}",
    "k" * 31,
    "  " + "k" * 30 + "  ",
    "change-me-in-production",
    _parse_env_file(ENV_EXAMPLE_PATH)["SECRET_KEY"],
])
def test_startup_rejects_invalid_secret_key_without_leaking_value(tmp_path, monkeypatch, bad_secret):
    db_url = f"sqlite:///{tmp_path / 'bad-secret.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    cfg = _make_config(db_url, secret_key=bad_secret, admin_password=secrets.token_urlsafe(16))

    with pytest.raises(RuntimeError) as exc_info:
        create_app(cfg)

    message = str(exc_info.value)
    assert "SECRET_KEY" in message
    assert "openssl rand -hex 32" in message
    stripped = bad_secret.strip()
    if stripped:
        assert bad_secret not in message
        assert stripped not in message


@pytest.mark.parametrize("bad_password", [
    "",
    "    ",
    f"pw-{secrets.token_hex(3)}",
    "p" * 11,
    "  " + "p" * 10 + "  ",
    "admin",
    _parse_env_file(ENV_EXAMPLE_PATH)["DEFAULT_ADMIN_PASSWORD"],
])
def test_bootstrap_rejects_invalid_admin_password_without_leaking_value(tmp_path, monkeypatch, bad_password):
    db_url = f"sqlite:///{tmp_path / 'bad-admin-pw.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    cfg = _make_config(db_url, secret_key=secrets.token_urlsafe(32), admin_password=bad_password)

    with pytest.raises(RuntimeError) as exc_info:
        create_app(cfg)

    message = str(exc_info.value)
    assert "DEFAULT_ADMIN_PASSWORD" in message
    stripped = bad_password.strip()
    if stripped:
        assert bad_password not in message
        assert stripped not in message


def test_upgrade_starts_without_default_admin_password_when_admin_exists(tmp_path, monkeypatch):
    from app.db.schema import users

    db_url = f"sqlite:///{tmp_path / 'upgrade.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    secret_key = secrets.token_urlsafe(32)
    initial_pw = secrets.token_urlsafe(16)
    first_app = create_app(_make_config(db_url, secret_key=secret_key, admin_password=initial_pw))
    first_app.extensions["ops_dras_db_engine"].dispose()

    monkeypatch.delenv("DEFAULT_ADMIN_PASSWORD", raising=False)
    upgraded_app = create_app(_make_config(db_url, secret_key=secret_key, admin_password=""))
    try:
        client = upgraded_app.test_client()
        assert client.get("/readyz").status_code == 200
        assert _login(client, "admin", initial_pw).status_code == 302
        assert client.get("/admin").status_code == 200

        other_admin_pw = secrets.token_urlsafe(16)
        with upgraded_app.app_context():
            db.create_user("ops-admin", other_admin_pw, "admin")
            with db.db_cursor() as conn:
                conn.execute(users.delete().where(users.c.username == "admin"))
    finally:
        upgraded_app.extensions["ops_dras_db_engine"].dispose()

    restarted_app = create_app(_make_config(db_url, secret_key=secret_key, admin_password=""))
    try:
        with restarted_app.app_context():
            assert db.get_user_by_username("admin") is None
            assert db.get_user_by_username("ops-admin")["role"] == "admin"
        client = restarted_app.test_client()
        assert _login(client, "ops-admin", other_admin_pw).status_code == 302
        assert client.get("/admin").status_code == 200
    finally:
        restarted_app.extensions["ops_dras_db_engine"].dispose()


def test_init_env_script_generates_values_accepted_by_startup(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    result = subprocess.run(
        ["sh", str(INIT_ENV_SCRIPT), str(env_file)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert env_file.exists()
    assert stat.S_IMODE(env_file.stat().st_mode) == 0o600
    env_values = _parse_env_file(env_file)
    assert len(env_values["SECRET_KEY"]) >= 32
    assert len(env_values["DEFAULT_ADMIN_PASSWORD"]) >= 12
    assert env_values["SECRET_KEY"] not in result.stdout
    assert env_values["DEFAULT_ADMIN_PASSWORD"] not in result.stdout

    db_url = f"sqlite:///{tmp_path / 'init-env.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)

    class GeneratedEnvConfig(Config):
        TESTING = True
        DATABASE_URL = db_url
        SECRET_KEY = env_values["SECRET_KEY"]
        CLUSTER_CREDENTIALS_KEY = env_values["CLUSTER_CREDENTIALS_KEY"]
        SESSION_COOKIE_SECURE = False
        DEFAULT_ADMIN_USERNAME = env_values["DEFAULT_ADMIN_USERNAME"]
        DEFAULT_ADMIN_PASSWORD = env_values["DEFAULT_ADMIN_PASSWORD"]

    app = create_app(GeneratedEnvConfig)
    try:
        client = app.test_client()
        assert _login(client, env_values["DEFAULT_ADMIN_USERNAME"], env_values["DEFAULT_ADMIN_PASSWORD"]).status_code == 302
        assert client.get("/admin").status_code == 200
    finally:
        app.extensions["ops_dras_db_engine"].dispose()


@contextmanager
def _capture_db_warnings():
    target_logger = logging.getLogger("app.db")
    records = []

    class _ListHandler(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = _ListHandler(level=logging.WARNING)
    target_logger.addHandler(handler)
    try:
        yield records
    finally:
        target_logger.removeHandler(handler)


@pytest.mark.parametrize("username, example_password", [
    ("admin", "change-me"),
    ("legacy-ops", "admin"),
    ("legacy-example", _parse_env_file(ENV_EXAMPLE_PATH)["DEFAULT_ADMIN_PASSWORD"]),
])
def test_legacy_admin_example_password_warns_without_leaking_and_starts(
    tmp_path, monkeypatch, username, example_password,
):
    from sqlalchemy import create_engine
    from app.db.schema import users

    db_url = f"sqlite:///{tmp_path / f'legacy-{username}.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    stored_hash = generate_password_hash(example_password)
    seed_engine = create_engine(db_url)
    with seed_engine.begin() as conn:
        conn.execute(users.insert().values(username=username, password_hash=stored_hash, role="admin"))
    seed_engine.dispose()

    with _capture_db_warnings() as records:
        app = create_app(_make_config(db_url, secret_key=secrets.token_urlsafe(32), admin_password=""))
    try:
        client = app.test_client()
        assert client.get("/healthz").status_code == 200
        assert client.get("/readyz").status_code == 200

        warnings = [record.getMessage() for record in records if record.levelno == logging.WARNING]
        combined = "\n".join(warnings)
        matching = [
            msg for msg in warnings
            if f"Administrator account '{username}' still uses a documented example password." in msg
            and "docs/deployment.md#replace-a-legacy-admin-password" in msg
        ]
        assert len(matching) == 1
        assert stored_hash not in combined
        if example_password != "admin":
            assert example_password not in combined
    finally:
        app.extensions["ops_dras_db_engine"].dispose()


def test_strong_admin_password_emits_no_legacy_warning(tmp_path, monkeypatch):
    db_url = f"sqlite:///{tmp_path / 'strong-admin.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)

    with _capture_db_warnings() as records:
        app = create_app(_make_config(
            db_url,
            secret_key=secrets.token_urlsafe(32),
            admin_password=secrets.token_urlsafe(16),
        ))
    try:
        warnings = [record.getMessage() for record in records if record.levelno == logging.WARNING]
        assert not any(
            "documented example password" in msg or "unreadable password hash" in msg
            for msg in warnings
        )
    finally:
        app.extensions["ops_dras_db_engine"].dispose()


def test_malformed_admin_password_hash_does_not_crash_and_still_checks_other_admins(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from app.db.schema import users

    db_url = f"sqlite:///{tmp_path / 'malformed-hash.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    bad_hash = "pbkdf2:sha256:notanint$salt$hash"
    weak_hash = generate_password_hash("change-me")
    seed_engine = create_engine(db_url)
    with seed_engine.begin() as conn:
        conn.execute(users.insert(), [
            {"username": "admin-bad-hash", "password_hash": bad_hash, "role": "admin"},
            {"username": "admin-empty-hash", "password_hash": "", "role": "admin"},
            {"username": "admin-weak", "password_hash": weak_hash, "role": "admin"},
            {"username": "viewer-weak", "password_hash": weak_hash, "role": "viewer"},
        ])
    seed_engine.dispose()

    with _capture_db_warnings() as records:
        app = create_app(_make_config(db_url, secret_key=secrets.token_urlsafe(32), admin_password=""))
    try:
        assert app.test_client().get("/healthz").status_code == 200
        warnings = [record.getMessage() for record in records if record.levelno == logging.WARNING]
        combined = "\n".join(warnings)
        assert any("admin-bad-hash" in msg and "unreadable password hash" in msg for msg in warnings)
        assert any("admin-empty-hash" in msg and "unreadable password hash" in msg for msg in warnings)
        assert any(
            "Administrator account 'admin-weak' still uses a documented example password." in msg
            and "docs/deployment.md#replace-a-legacy-admin-password" in msg
            for msg in warnings
        )
        assert not any("viewer-weak" in msg for msg in warnings)
        assert bad_hash not in combined
        assert weak_hash not in combined
        assert "change-me" not in combined
    finally:
        app.extensions["ops_dras_db_engine"].dispose()


def test_legacy_admin_remediation_flow_removes_warning_and_blocks_old_login(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from app.db.schema import users

    db_url = f"sqlite:///{tmp_path / 'remediation.sqlite3'}"
    _upgrade_sqlite(db_url, monkeypatch)
    seed_engine = create_engine(db_url)
    with seed_engine.begin() as conn:
        conn.execute(users.insert().values(
            username="admin",
            password_hash=generate_password_hash("change-me"),
            role="admin",
        ))
    seed_engine.dispose()

    secret_key = secrets.token_urlsafe(32)
    new_pw = secrets.token_urlsafe(16)
    with _capture_db_warnings() as records1:
        app1 = create_app(_make_config(db_url, secret_key=secret_key, admin_password=""))
    try:
        assert any(
            "Administrator account 'admin' still uses a documented example password." in record.getMessage()
            for record in records1 if record.levelno == logging.WARNING
        )
        old_client = app1.test_client()
        assert _login(old_client, "admin", "change-me").status_code == 302
        token = csrf_token(old_client, "/admin")
        assert old_client.post(
            "/admin/users",
            data={"username": "ops-admin", "password": new_pw, "role": "admin", "csrf_token": token},
        ).status_code == 302

        new_client = app1.test_client()
        assert _login(new_client, "ops-admin", new_pw).status_code == 302
        assert new_client.get("/admin").status_code == 200

        with app1.app_context(), db.db_cursor() as conn:
            conn.execute(users.delete().where(users.c.username == "admin"))
    finally:
        app1.extensions["ops_dras_db_engine"].dispose()

    with _capture_db_warnings() as records2:
        app2 = create_app(_make_config(db_url, secret_key=secret_key, admin_password=""))
    try:
        assert app2.test_client().get("/healthz").status_code == 200
        warnings = [record.getMessage() for record in records2 if record.levelno == logging.WARNING]
        assert not any(
            "documented example password" in msg or "unreadable password hash" in msg
            for msg in warnings
        )
        with app2.app_context():
            assert db.get_user_by_username("admin") is None
        assert _login(app2.test_client(), "admin", "change-me").status_code == 200
        client2 = app2.test_client()
        assert _login(client2, "ops-admin", new_pw).status_code == 302
        assert client2.get("/admin").status_code == 200
    finally:
        app2.extensions["ops_dras_db_engine"].dispose()
