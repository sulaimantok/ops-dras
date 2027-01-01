import os
import secrets
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, update
from sqlalchemy.engine import make_url


@pytest.fixture()
def app(tmp_path, monkeypatch):
    return _make_app(f"sqlite:///{tmp_path / 'test.sqlite3'}", monkeypatch)


@pytest.fixture()
def pg_app(monkeypatch):
    raw_url = os.getenv("OPS_DRAS_TEST_POSTGRES_URL")
    if not raw_url:
        pytest.skip("set OPS_DRAS_TEST_POSTGRES_URL to a disposable PostgreSQL database")
    url = make_url(raw_url)
    if url.get_backend_name() != "postgresql":
        pytest.fail("OPS_DRAS_TEST_POSTGRES_URL must point to PostgreSQL")
    schema = f"ops_dras_test_{uuid4().hex}"
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
    app = None
    try:
        scoped_url = url.update_query_dict({"options": f"-csearch_path={schema}"}).render_as_string(
            hide_password=False,
        )
        app = _make_app(scoped_url, monkeypatch)
        yield app
    finally:
        if app is not None:
            app.extensions["ops_dras_db_engine"].dispose()
        with engine.begin() as conn:
            conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
        engine.dispose()


def _make_app(database_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", database_url)
    alembic = AlembicConfig("alembic.ini")
    command.upgrade(alembic, "head")

    from app import create_app
    from config import Config

    class TestConfig(Config):
        TESTING = True
        DATABASE_URL = database_url
        SECRET_KEY = secrets.token_urlsafe(32)
        CLUSTER_CREDENTIALS_KEY = Fernet.generate_key().decode()
        SESSION_COOKIE_SECURE = False
        DEFAULT_ADMIN_USERNAME = "admin"
        DEFAULT_ADMIN_PASSWORD = "test-password"
        LOGIN_RATE_LIMIT_ATTEMPTS = 3
        LOGIN_RATE_LIMIT_WINDOW = 300

    return create_app(TestConfig)


@pytest.fixture()
def client(app):
    return app.test_client()


def set_task_fields(task_id, **fields):
    from app import db
    from app.db.schema import tasks

    with db.db_cursor() as conn:
        conn.execute(update(tasks).where(tasks.c.id == task_id).values(**fields))


def csrf_token(client, path="/login"):
    response = client.get(path)
    marker = b'name="csrf_token" value="'
    return response.data.split(marker, 1)[1].split(b'"', 1)[0].decode()
