import secrets

from alembic import command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet
import pytest

from app import create_app, db
from config import Config
from tests.conftest import csrf_token


def _attempt_login(client, username, password, *, remote_addr="127.0.0.1", xff=None, extra_headers=None):
    token = csrf_token(client, "/login")
    headers = list(extra_headers or [])
    if xff is not None:
        headers.append(("X-Forwarded-For", xff))
    return client.post(
        "/login",
        data={"username": username, "password": password, "csrf_token": token},
        headers=headers,
        environ_base={"REMOTE_ADDR": remote_addr},
        follow_redirects=False,
    )


def _login_audit_rows(target_app, action="login.failed"):
    with target_app.app_context():
        return [row for row in db.list_audit_logs(50) if row["action"] == action]


def test_direct_spoofed_xff_with_empty_trusted_proxies_cannot_bypass_login_limit(app, client):
    app.config["TRUSTED_PROXIES"] = ""

    for idx in range(3):
        resp = _attempt_login(
            client,
            "admin",
            "wrong",
            remote_addr="203.0.113.5",
            xff=f"198.51.100.{idx + 1}",
        )
        assert resp.status_code == 200

    blocked = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="203.0.113.5",
        xff="198.51.100.99",
    )
    assert blocked.status_code == 429

    rows = _login_audit_rows(app, "login.failed")
    assert len(rows) == 3
    assert {row["ip_address"] for row in rows} == {"203.0.113.5"}


def test_direct_attacker_spoofed_xff_ignored_when_peer_not_trusted(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"

    for idx in range(3):
        resp = _attempt_login(
            client,
            "admin",
            "wrong",
            remote_addr="203.0.113.5",
            xff=f"1.2.3.{idx + 1}",
        )
        assert resp.status_code == 200

    blocked = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="203.0.113.5",
        xff="1.2.3.99",
    )
    assert blocked.status_code == 429

    rows = _login_audit_rows(app, "login.failed")
    assert {row["ip_address"] for row in rows} == {"203.0.113.5"}


def test_trusted_proxy_ignores_spoofed_leftmost_xff(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"

    for idx in range(3):
        resp = _attempt_login(
            client,
            "admin",
            "wrong",
            remote_addr="10.0.0.1",
            xff=f"1.2.3.{idx + 1}, 198.51.100.20",
        )
        assert resp.status_code == 200

    blocked = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        xff="9.9.9.9, 198.51.100.20",
    )
    assert blocked.status_code == 429

    rows = _login_audit_rows(app, "login.failed")
    assert {row["ip_address"] for row in rows} == {"198.51.100.20"}


def test_trusted_proxy_uses_last_header_when_multiple_xff_headers_sent(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"

    for idx in range(3):
        resp = _attempt_login(
            client,
            "admin",
            "wrong",
            remote_addr="10.0.0.1",
            extra_headers=[
                ("X-Forwarded-For", f"1.2.3.{idx + 1}"),
                ("X-Forwarded-For", "198.51.100.20"),
            ],
        )
        assert resp.status_code == 200

    blocked = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        extra_headers=[
            ("X-Forwarded-For", "8.8.8.8"),
            ("X-Forwarded-For", "198.51.100.20"),
        ],
    )
    assert blocked.status_code == 429

    rows = _login_audit_rows(app, "login.failed")
    assert {row["ip_address"] for row in rows} == {"198.51.100.20"}


def test_multi_proxy_chain_extracts_first_untrusted_client(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.0/8"

    resp = _attempt_login(
        client,
        "admin",
        "wrong",
        remote_addr="10.0.0.1",
        xff="1.2.3.4, 198.51.100.20, 10.0.0.2",
    )
    assert resp.status_code == 200

    rows = _login_audit_rows(app, "login.failed")
    assert len(rows) == 1
    assert rows[0]["ip_address"] == "198.51.100.20"


def test_distinct_clients_behind_trusted_proxy_do_not_share_login_rate_limit(app):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"
    client_a = app.test_client()
    client_b = app.test_client()

    for _ in range(3):
        resp = _attempt_login(
            client_a,
            "admin",
            "wrong",
            remote_addr="10.0.0.1",
            xff="198.51.100.10",
        )
        assert resp.status_code == 200

    blocked_a = _attempt_login(
        client_a,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        xff="198.51.100.10",
    )
    assert blocked_a.status_code == 429

    ok_b = _attempt_login(
        client_b,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        xff="198.51.100.11",
    )
    assert ok_b.status_code == 302


def test_account_audit_uses_trusted_proxy_client_ip(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"
    ok = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        xff="1.2.3.4, 198.51.100.55",
    )
    assert ok.status_code == 302

    token = csrf_token(client, "/account?tab=profile")
    resp = client.post(
        "/account/profile",
        data={"csrf_token": token, "display_name": "Ops Admin", "avatar_color": "#1d4ed8"},
        headers={"X-Forwarded-For": "9.9.9.9, 198.51.100.55"},
        environ_base={"REMOTE_ADDR": "10.0.0.1"},
        follow_redirects=False,
    )
    assert resp.status_code == 302

    rows = _login_audit_rows(app, "user.profile_updated")
    assert len(rows) == 1
    assert rows[0]["ip_address"] == "198.51.100.55"


def test_oversized_spoofed_xff_login_does_not_crash_sqlite(app, client):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"
    spoofed = "x" * 120

    resp = _attempt_login(
        client,
        "admin",
        "wrong",
        remote_addr="10.0.0.1",
        xff=spoofed,
    )
    assert resp.status_code == 200

    rows = _login_audit_rows(app, "login.failed")
    assert len(rows) == 1
    assert rows[0]["ip_address"] == "10.0.0.1"


def test_oversized_spoofed_xff_login_does_not_crash_postgres(pg_app):
    pg_app.config["TRUSTED_PROXIES"] = "10.0.0.1"
    client = pg_app.test_client()
    spoofed = "f" * 120

    for _ in range(3):
        resp = _attempt_login(
            client,
            "admin",
            "wrong",
            remote_addr="10.0.0.1",
            xff=spoofed,
        )
        assert resp.status_code == 200

    blocked = _attempt_login(
        client,
        "admin",
        "test-password",
        remote_addr="10.0.0.1",
        xff=spoofed,
    )
    assert blocked.status_code == 429

    rows = _login_audit_rows(pg_app, "login.failed")
    assert len(rows) == 3
    assert {row["ip_address"] for row in rows} == {"10.0.0.1"}


def test_invalid_trusted_proxies_fails_app_startup(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'invalid-proxy.sqlite3'}"
    monkeypatch.setenv("DATABASE_URL", database_url)
    alembic = AlembicConfig("alembic.ini")
    command.upgrade(alembic, "head")

    class BadProxyConfig(Config):
        TESTING = True
        DATABASE_URL = database_url
        SECRET_KEY = secrets.token_urlsafe(32)
        CLUSTER_CREDENTIALS_KEY = Fernet.generate_key().decode()
        SESSION_COOKIE_SECURE = False
        DEFAULT_ADMIN_USERNAME = "admin"
        DEFAULT_ADMIN_PASSWORD = "test-password"
        TRUSTED_PROXIES = "10.0.0.1, not-a-cidr"

    with pytest.raises(ValueError, match="TRUSTED_PROXIES"):
        create_app(BadProxyConfig)
