import importlib
import secrets

from alembic import command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet

from tests.conftest import csrf_token


def _make_cookie_app(tmp_path, monkeypatch, secure_env_value):
    database_url = f"sqlite:///{tmp_path / f'cookies-{secure_env_value}.sqlite3'}"
    import config as config_module
    from app import create_app

    with monkeypatch.context() as m:
        m.setenv("DATABASE_URL", database_url)
        m.setenv("SESSION_COOKIE_SECURE", secure_env_value)
        alembic = AlembicConfig("alembic.ini")
        command.upgrade(alembic, "head")
        try:
            importlib.reload(config_module)
            secure_flag = config_module.Config.SESSION_COOKIE_SECURE
        finally:
            m.undo()
            importlib.reload(config_module)

    class CookieTestConfig(config_module.Config):
        TESTING = True
        DATABASE_URL = database_url
        SECRET_KEY = secrets.token_urlsafe(32)
        CLUSTER_CREDENTIALS_KEY = Fernet.generate_key().decode()
        SESSION_COOKIE_SECURE = secure_flag
        DEFAULT_ADMIN_USERNAME = "admin"
        DEFAULT_ADMIN_PASSWORD = "test-password"

    return create_app(CookieTestConfig)


def _session_cookie_header(response):
    headers = [value for value in response.headers.getlist("Set-Cookie") if value.startswith("session=")]
    assert headers, f"Expected session Set-Cookie header, got {response.headers.getlist('Set-Cookie')}"
    return headers[-1]


def test_default_config_enables_secure_session_cookies(monkeypatch):
    import config as config_module

    with monkeypatch.context() as m:
        m.delenv("SESSION_COOKIE_SECURE", raising=False)
        try:
            importlib.reload(config_module)
            assert config_module.Config.SESSION_COOKIE_SECURE is True
        finally:
            m.undo()
            importlib.reload(config_module)


def test_login_sets_secure_httponly_samesite_cookie_when_enabled(tmp_path, monkeypatch):
    app = _make_cookie_app(tmp_path, monkeypatch, "1")
    client = app.test_client()

    get_resp = client.get("/login", headers={"X-Forwarded-Proto": "https"})
    assert get_resp.status_code == 200
    get_cookie = _session_cookie_header(get_resp)
    get_parts = {part.strip().lower() for part in get_cookie.split(";")[1:]}
    assert "secure" in get_parts
    assert "httponly" in get_parts
    assert "samesite=lax" in get_parts

    token = csrf_token(client, path="/login")
    post_resp = client.post(
        "/login",
        data={"csrf_token": token, "username": "admin", "password": "test-password"},
        headers={"X-Forwarded-Proto": "https"},
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    post_cookie = _session_cookie_header(post_resp)
    post_parts = {part.strip().lower() for part in post_cookie.split(";")[1:]}
    assert "secure" in post_parts
    assert "httponly" in post_parts
    assert "samesite=lax" in post_parts


def test_login_omits_secure_attribute_only_when_explicitly_disabled(tmp_path, monkeypatch):
    app = _make_cookie_app(tmp_path, monkeypatch, "0")
    client = app.test_client()

    token = csrf_token(client, path="/login")
    post_resp = client.post(
        "/login",
        data={"csrf_token": token, "username": "admin", "password": "test-password"},
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    post_cookie = _session_cookie_header(post_resp)
    post_parts = {part.strip().lower() for part in post_cookie.split(";")[1:]}
    assert "secure" not in post_parts
    assert "httponly" in post_parts
    assert "samesite=lax" in post_parts
