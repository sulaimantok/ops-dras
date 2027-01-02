"""Regression and isolation tests for v0.5.0 pooling, RBAC, REST API v1, and UI parity."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import threading
from unittest.mock import Mock, patch

import pytest
import requests

from app import db
from app.services import openstack as os_mod
from app.services import volume_inventory as vi_mod
from app.services.openstack import (
    MAX_IDLE_SESSIONS_PER_KEY,
    MAX_POOL_SESSIONS_TOTAL,
    OpenStackClient,
    OpenStackError,
    clear_connection_pools,
    get_pool_stats,
    prune_idle_sessions,
)
from tests.conftest import csrf_token, set_task_fields


def _cluster_cfg(**overrides):
    base = {
        "name": "cluster-a",
        "auth_url": "https://keystone-a.example/v3",
        "auth_method": "password",
        "username": "user-a",
        "password": "dummy-password-a",
        "app_cred_id": "",
        "app_cred_secret": "",
        "project_name": "proj-a",
        "project_id": "proj-id-a",
        "user_domain": "Default",
        "project_domain": "Default",
        "region": "RegionOne",
        "verify_ssl": True,
    }
    base.update(overrides)
    return base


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


@pytest.fixture(autouse=True)
def _reset_pools():
    clear_connection_pools()
    vi_mod.shutdown_inventory_executor(wait=True)
    yield
    vi_mod.shutdown_inventory_executor(wait=True)
    clear_connection_pools()


def test_pool_reuses_same_context_and_isolates_credentials_and_ca(tmp_path):
    ca_one = tmp_path / "ca-one.pem"
    ca_two = tmp_path / "ca-two.pem"
    ca_one.write_text("ca-one", encoding="utf-8")
    ca_two.write_text("ca-two", encoding="utf-8")

    cfg_a = _cluster_cfg()
    cfg_b = _cluster_cfg(password="dummy-password-b")
    cfg_c = _cluster_cfg(auth_method="application_credential", app_cred_id="cid-1", app_cred_secret="csec-1")
    cfg_d = _cluster_cfg(region="RegionTwo")

    c_a1 = OpenStackClient(cfg_a, ca_bundle=str(ca_one))
    c_a2 = OpenStackClient(cfg_a, ca_bundle=str(ca_one))
    c_b = OpenStackClient(cfg_b, ca_bundle=str(ca_one))
    c_c = OpenStackClient(cfg_c, ca_bundle=str(ca_one))
    c_d = OpenStackClient(cfg_d, ca_bundle=str(ca_one))
    c_ca2 = OpenStackClient(cfg_a, ca_bundle=str(ca_two))

    key_a1 = c_a1._pool_key(str(ca_one))
    key_a2 = c_a2._pool_key(str(ca_one))
    key_b = c_b._pool_key(str(ca_one))
    key_c = c_c._pool_key(str(ca_one))
    key_d = c_d._pool_key(str(ca_one))
    key_ca2 = c_ca2._pool_key(str(ca_two))

    # Plaintext secrets must never appear in pool keys.
    assert "dummy-password-a" not in key_a1
    assert "csec-1" not in key_c
    assert key_a1 == key_a2
    assert len({key_a1, key_b, key_c, key_d, key_ca2}) == 5

    # Rotating CA file contents/mtime produces a fresh isolated pool key.
    ca_one.write_text("ca-one-rotated-contents", encoding="utf-8")
    os.utime(ca_one, (ca_one.stat().st_atime, ca_one.stat().st_mtime + 2))
    key_a_rotated = c_a1._pool_key(str(ca_one))
    assert key_a_rotated != key_a1


def test_pool_enforces_lru_bound_and_closes_evicted_sessions():
    closed = []

    def _fake_session():
        s = requests.Session()
        orig_close = s.close

        def track_close():
            closed.append(s)
            orig_close()

        s.close = track_close
        return s

    with patch.object(os_mod, "_new_isolated_session", side_effect=_fake_session):
        for idx in range(MAX_POOL_SESSIONS_TOTAL + 5):
            client = OpenStackClient(_cluster_cfg(username=f"user-{idx}"))
            key = client._pool_key(True)
            entry = os_mod._acquire_session(key)
            os_mod._release_session(entry)
        stats = get_pool_stats()
        assert stats["idle_sessions"] == MAX_POOL_SESSIONS_TOTAL
        assert stats["in_use_sessions"] == 0
        assert stats["active_sessions"] == MAX_POOL_SESSIONS_TOTAL
        assert stats["evictions"] == 5
        assert stats["closed"] == 5
        assert len(closed) == 5

        clear_connection_pools()
        assert get_pool_stats()["active_sessions"] == 0
        assert len(closed) == MAX_POOL_SESSIONS_TOTAL + 5


def test_pool_never_shares_or_evicts_active_session_and_prunes_idle_ttl():
    closed = []

    def _fake_session():
        s = requests.Session()
        orig_close = s.close

        def track_close():
            closed.append(s)
            orig_close()

        s.close = track_close
        return s

    with patch.object(os_mod, "_new_isolated_session", side_effect=_fake_session):
        key = OpenStackClient(_cluster_cfg())._pool_key(True)
        e1 = os_mod._acquire_session(key)
        e2 = os_mod._acquire_session(key)
        assert e1.session is not e2.session
        assert get_pool_stats()["in_use_sessions"] == 2

        # Clearing while in use must NOT close active sessions prematurely.
        clear_connection_pools()
        assert len(closed) == 0
        os_mod._release_session(e1)
        assert len(closed) == 1
        os_mod._release_session(e2)
        assert len(closed) == 2

        # Expired idle sessions are pruned without touching active leases.
        with patch.object(os_mod, "SESSION_IDLE_TTL_SECONDS", 0.05):
            e3 = os_mod._acquire_session(key)
            os_mod._release_session(e3)
            import time as _time
            _time.sleep(0.08)
            assert prune_idle_sessions() == 1
            assert get_pool_stats()["idle_sessions"] == 0
            assert get_pool_stats()["expired"] == 1
            assert len(closed) == 3


def test_pool_session_rejects_cookies_and_disables_trust_env():
    received_cookies = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            received_cookies.append(self.headers.get("Cookie"))
            body = json.dumps({"volumes": [{"id": "vol-1", "status": "available"}]}).encode()
            self.send_response(200)
            self.send_header("Set-Cookie", "session=leak-me; Path=/")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        cfg = _cluster_cfg(auth_url=f"http://127.0.0.1:{server.server_port}/v3", verify_ssl=False)
        client = OpenStackClient(cfg, timeout=5, retry_on_401=False)
        client._token = "tok-1"
        client._cinder_endpoint = f"http://127.0.0.1:{server.server_port}/v3/proj-id-a"

        client.list_volumes()
        client.list_volumes()

        assert received_cookies == [None, None]
        stats = get_pool_stats()
        assert stats["misses"] == 1
        assert stats["hits"] == 1
        assert stats["in_use_sessions"] == 0
        assert stats["idle_sessions"] == 1
        idle_entry = next(iter(os_mod._idle_order.values()))
        assert idle_entry.session.trust_env is False
        assert len(idle_entry.session.cookies) == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_ssl_error_evicts_pooled_session():
    cfg = _cluster_cfg()
    client = OpenStackClient(cfg)
    key = client._pool_key(True)
    entry = os_mod._acquire_session(key)
    sess = entry.session
    os_mod._release_session(entry)
    assert get_pool_stats()["idle_sessions"] == 1

    with patch.object(sess, "request", side_effect=requests.exceptions.SSLError("bad cert")):
        with pytest.raises(OpenStackError) as err:
            client.authenticate()
    assert err.value.code == "tls_verification_failed"
    assert err.value.retryable is False
    assert get_pool_stats()["active_sessions"] == 0
    assert get_pool_stats()["in_use_sessions"] == 0
    assert get_pool_stats()["closed"] == 1


def test_repeated_and_concurrent_inventory_bounds_sessions_and_reuses_connections(app):
    """Repeated + concurrent cross-cluster inventory via real executor keeps sessions bounded."""
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    request_count = 0
    count_lock = threading.Lock()
    active_sessions_seen = set()
    active_lock = threading.Lock()
    max_in_use_seen = 0

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            return

        def do_POST(self):
            nonlocal request_count
            length = int(self.headers.get("Content-Length") or "0")
            if length:
                self.rfile.read(length)
            with count_lock:
                request_count += 1
            port = self.server.server_port
            body = json.dumps({
                "token": {
                    "project": {"id": "proj-1", "name": "demo"},
                    "catalog": [
                        {
                            "type": "block-storage",
                            "endpoints": [
                                {"interface": "public", "region": "RegionOne", "url": f"http://127.0.0.1:{port}/v3/proj-1"}
                            ],
                        }
                    ],
                }
            }).encode()
            self.send_response(201)
            self.send_header("X-Subject-Token", "tok-demo")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            nonlocal request_count
            with count_lock:
                request_count += 1
            _time.sleep(0.01)
            body = json.dumps({
                "volumes": [
                    {"id": "vol-1", "name": "db-vol", "size": 20, "status": "available", "bootable": False}
                ]
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with app.app_context():
            for idx in range(8):
                db.create_cluster(
                    name=f"pool-c-{idx}",
                    auth_url=f"http://127.0.0.1:{server.server_port}/v3",
                    auth_method="password",
                    username=f"user-{idx}",
                    password=f"pass-{idx}",
                    user_domain="Default",
                    project_name="proj-1",
                    project_domain="Default",
                    region="RegionOne",
                    verify_ssl=False,
                )

            orig_acquire = os_mod._acquire_session

            def tracking_acquire(key, *, deadline=None):
                nonlocal max_in_use_seen
                entry = orig_acquire(key, deadline=deadline)
                with active_lock:
                    active_sessions_seen.add(id(entry.session))
                    stats_now = get_pool_stats()
                    if stats_now["in_use_sessions"] > max_in_use_seen:
                        max_in_use_seen = stats_now["in_use_sessions"]
                return entry

            with patch.object(os_mod, "_acquire_session", side_effect=tracking_acquire):
                def run_once():
                    with app.app_context():
                        return vi_mod.fetch_volumes_inventory(volume_timeout=6.0, auth_timeout=3.0)

                # Run 4 concurrent waves x 4 repeated inventory calls across 8 distinct credential contexts.
                with ThreadPoolExecutor(max_workers=4) as callers:
                    results = list(callers.map(lambda _i: run_once(), range(12)))

            assert len(results) == 12
            for res in results:
                assert res["all_failed"] is False
                assert res["partial"] is False
                assert res["responded_clusters"] == 8
                assert res["total_volumes"] == 8

            stats = get_pool_stats()
            assert stats["in_use_sessions"] == 0
            assert stats["idle_sessions"] <= MAX_POOL_SESSIONS_TOTAL
            assert stats["idle_sessions"] <= 8 * MAX_IDLE_SESSIONS_PER_KEY
            assert stats["active_sessions"] <= MAX_POOL_SESSIONS_TOTAL
            assert stats["hits"] > 0
            assert max_in_use_seen <= vi_mod.VOLUME_FETCH_EXECUTOR_MAX_WORKERS
            assert request_count == 12 * 8 * 2

            # Shutdown clears idle sessions cleanly.
            vi_mod.shutdown_inventory_executor(wait=True)
            clear_connection_pools()
            after = get_pool_stats()
            assert after["idle_sessions"] == 0
            assert after["in_use_sessions"] == 0
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_streaming_response_holds_session_until_closed_then_evicts():
    closed_sessions = []

    def _fake_session():
        s = requests.Session()
        orig_close = s.close

        def track_close():
            closed_sessions.append(s)
            orig_close()

        s.close = track_close
        return s

    resp = Mock(status_code=204, headers={})
    orig_resp_close = resp.close

    with patch.object(os_mod, "_new_isolated_session", side_effect=_fake_session):
        client = OpenStackClient(_cluster_cfg())
        client._token = "tok"
        client._cinder_endpoint = "https://cinder.example/v3/proj-id-a"
        with patch("requests.Session.request", return_value=resp):
            with client._request(
                "DELETE",
                "/backups/11111111-1111-4111-8111-111111111111",
                stream=True,
                reject_redirects=False,
                retry_on_401=False,
            ) as stream_resp:
                assert stream_resp.status_code == 204
                # Session remains checked out and unclosed until response closes.
                assert get_pool_stats()["in_use_sessions"] == 1
                assert get_pool_stats()["idle_sessions"] == 0
                assert len(closed_sessions) == 0

    orig_resp_close.assert_called_once()
    assert get_pool_stats()["in_use_sessions"] == 0
    assert get_pool_stats()["idle_sessions"] == 0
    assert len(closed_sessions) == 1


def test_inventory_executor_timeout_enforces_shared_deadline_and_cleans_up(app):
    import time as _time

    with app.app_context():
        cid_fast = _create_cluster("fast-cluster")
        cid_slow = _create_cluster("slow-cluster")

        class FakeClient:
            def __init__(self, cfg, timeout=12.0, deadline=None, auth_timeout=None, retry_on_401=False):
                self.cfg = cfg
                self.deadline = deadline
                self.auth_timeout = auth_timeout

            def list_volumes(self):
                if self.cfg["id"] == cid_slow:
                    _time.sleep(0.5)
                    return []
                return [{"id": "vol-fast", "name": "fast-vol", "size": 10, "status": "available", "bootable": False}]

            def close(self):
                pass

        started = _time.monotonic()
        res = vi_mod.fetch_volumes_inventory(
            volume_timeout=0.15,
            auth_timeout=0.15,
            client_cls=FakeClient,
        )
        elapsed = _time.monotonic() - started
        assert elapsed < 0.45
        assert res["partial"] is True
        assert res["responded_clusters"] == 1
        assert res["failed_clusters"] == 1
        by_id = {s["cluster_id"]: s for s in res["cluster_statuses"]}
        assert by_id[cid_fast]["ok"] is True
        assert by_id[cid_slow]["ok"] is False
        assert by_id[cid_slow]["error_code"] == "timeout"
        assert res["items"][0]["id"] == "vol-fast"
        assert get_pool_stats()["in_use_sessions"] == 0
        # Wait for sleeping slow task to finish and verify its slot was NOT leaked or released early.
        _time.sleep(0.45)
        assert vi_mod.get_inventory_executor_stats()["inflight_slots"] == 0
        assert vi_mod.get_inventory_executor_stats()["running_slots"] == 0
    vi_mod.shutdown_inventory_executor(wait=True)


def test_pool_atomic_total_cap_blocks_and_fails_on_deadline_without_blocking_release():
    import time as _time

    closed = []

    def _fake_session():
        s = requests.Session()
        orig_close = s.close

        def track_close():
            closed.append(s)
            orig_close()

        s.close = track_close
        return s

    with patch.object(os_mod, "MAX_POOL_SESSIONS_TOTAL", 2), \
         patch.object(os_mod, "MAX_IDLE_SESSIONS_PER_KEY", 2), \
         patch.object(os_mod, "_new_isolated_session", side_effect=_fake_session):
        k1 = OpenStackClient(_cluster_cfg(username="u1"))._pool_key(True)
        k2 = OpenStackClient(_cluster_cfg(username="u2"))._pool_key(True)
        k3 = OpenStackClient(_cluster_cfg(username="u3"))._pool_key(True)

        e1 = os_mod._acquire_session(k1, deadline=_time.monotonic() + 1.0)
        e2 = os_mod._acquire_session(k2, deadline=_time.monotonic() + 1.0)
        stats_full = get_pool_stats()
        assert stats_full["in_use_sessions"] == 2
        assert stats_full["total_sessions"] == 2
        assert stats_full["peak_total"] <= 2

        # Third caller hits atomic cap and fails cleanly within its deadline.
        t0 = _time.monotonic()
        with pytest.raises(OpenStackError) as err:
            os_mod._acquire_session(k3, deadline=_time.monotonic() + 0.12)
        elapsed = _time.monotonic() - t0
        assert err.value.code == "pool_exhausted"
        assert err.value.retryable is True
        assert 0.08 <= elapsed < 0.5
        assert len(closed) == 0

        # Release never blocks and lets a waiting caller proceed immediately without closing active leases.
        waiter_result = []

        def _waiter():
            entry = os_mod._acquire_session(k3, deadline=_time.monotonic() + 1.0)
            waiter_result.append(entry)
            os_mod._release_session(entry)

        wt = threading.Thread(target=_waiter)
        wt.start()
        _time.sleep(0.04)
        os_mod._release_session(e1)
        wt.join(timeout=1.0)
        assert len(waiter_result) == 1
        assert e2.session not in closed
        os_mod._release_session(e2)
        after = get_pool_stats()
        assert after["in_use_sessions"] == 0
        assert after["total_sessions"] <= 2
        assert after["peak_total"] <= 2


def test_inventory_bounded_dispatch_under_overload_and_recovers(app):
    import time as _time
    from concurrent.futures import ThreadPoolExecutor

    with app.app_context():
        for idx in range(5):
            _create_cluster(f"ov-c-{idx}")

    with patch.object(vi_mod, "VOLUME_FETCH_EXECUTOR_MAX_WORKERS", 2), \
         patch.object(vi_mod, "VOLUME_FETCH_MAX_QUEUED", 2), \
         patch.object(vi_mod, "VOLUME_FETCH_MAX_INFLIGHT", 4), \
         patch.object(vi_mod, "VOLUME_FETCH_MAX_WORKERS", 2):
        vi_mod.shutdown_inventory_executor(wait=True)
        with vi_mod._dispatch_cond:
            vi_mod._peak_inflight = 0
            vi_mod._peak_running = 0
            vi_mod._rejected_overload = 0

        class SlowFakeClient:
            def __init__(self, cfg, timeout=12.0, deadline=None, auth_timeout=None, retry_on_401=False):
                self.cfg = cfg

            def list_volumes(self):
                _time.sleep(0.12)
                return [{"id": f"v-{self.cfg['id']}", "name": f"vol-{self.cfg['name']}", "size": 5, "status": "available"}]

            def close(self):
                pass

        def _invoke(_i):
            with app.app_context():
                return vi_mod.fetch_volumes_inventory(
                    volume_timeout=0.35,
                    auth_timeout=0.35,
                    client_cls=SlowFakeClient,
                )

        # 5 concurrent callers x 5 clusters = 25 tasks against max_inflight=4.
        with ThreadPoolExecutor(max_workers=5) as callers:
            results = list(callers.map(_invoke, range(5)))

        assert len(results) == 5
        mid_stats = vi_mod.get_inventory_executor_stats()
        assert mid_stats["peak_inflight"] <= 4
        assert mid_stats["peak_running"] <= 2

        # Every response stays structured and sanitized (partial or full timeout, never unhandled crash).
        for res in results:
            assert res["total_clusters"] == 5
            assert res["responded_clusters"] + res["failed_clusters"] == 5
            for status in res["cluster_statuses"]:
                if not status["ok"]:
                    assert status["error_code"] == "timeout"

        # Wait for in-flight tasks to finish naturally and verify complete slot recovery.
        vi_mod.shutdown_inventory_executor(wait=True)
        _time.sleep(0.25)
        recovered = vi_mod.get_inventory_executor_stats()
        assert recovered["inflight_slots"] == 0
        assert recovered["running_slots"] == 0

        class FastFakeClient:
            def __init__(self, cfg, **kwargs):
                self.cfg = cfg

            def list_volumes(self):
                return [{"id": f"ok-{self.cfg['id']}", "name": "ok-vol", "size": 10, "status": "available"}]

            def close(self):
                pass

        with app.app_context():
            ok_res = vi_mod.fetch_volumes_inventory(volume_timeout=2.0, auth_timeout=1.0, client_cls=FastFakeClient)
        assert ok_res["all_failed"] is False
        assert ok_res["partial"] is False
        assert ok_res["responded_clusters"] == 5
        assert vi_mod.get_inventory_executor_stats()["inflight_slots"] == 0
        vi_mod.shutdown_inventory_executor(wait=True)


def test_non_streaming_error_and_redirect_close_response():
    client = OpenStackClient(_cluster_cfg())
    client._token = "tok"
    client._cinder_endpoint = "https://cinder.example/v3/proj-id-a"

    for status, expected_code in [(302, "cinder_redirect"), (500, "cinder_http")]:
        resp = Mock(status_code=status, url="https://cinder.example/v3/proj-id-a/volumes/detail", headers={})
        with patch("requests.Session.request", return_value=resp):
            with pytest.raises(OpenStackError) as err:
                client.list_volumes()
        assert err.value.code == expected_code
        resp.close.assert_called_once()


def test_login_page_is_neutral_without_openstack_branding(client):
    html = client.get("/login").data.decode()
    assert "ops-dras" in html
    assert "OpenStack" not in html
    assert "openstack" not in html.lower()


def test_api_v1_auth_before_csrf_and_rbac(app, client):
    with app.app_context():
        cid = _create_cluster("alpha")
        db.create_user("viewer-v1", "viewer-pass-1234", "viewer")
        db.create_user("op-v1", "operator-pass-1234", "operator")

    # Unauthenticated POST must return JSON 401 before CSRF 400.
    unauth_post = client.post("/api/v1/volumes/backup", json={"cluster_id": cid, "volume_id": "v1"})
    assert unauth_post.status_code == 401
    assert unauth_post.get_json()["error"] == "session_expired"

    unauth_spec = client.get("/api/v1/openapi.json")
    assert unauth_spec.status_code == 401

    # Viewer: read allowed, backup POST forbidden, admin routes forbidden.
    _login(client, "viewer-v1", "viewer-pass-1234")
    sess_resp = client.get("/api/v1/session")
    assert sess_resp.status_code == 200
    viewer_csrf = sess_resp.get_json()["csrf_token"]
    assert client.post(
        "/api/v1/volumes/backup",
        json={"cluster_id": cid, "volume_id": "v1"},
        headers={"X-CSRF-Token": viewer_csrf},
    ).status_code == 403
    assert client.get("/api/v1/admin/users").status_code == 403
    assert client.get("/api/v1/admin/audit-logs").status_code == 403
    client.get("/logout")

    # Operator: CSRF enforced, backup POST succeeds (202), admin forbidden (403).
    _login(client, "op-v1", "operator-pass-1234")
    op_csrf = client.get("/api/v1/session").get_json()["csrf_token"]
    bad_csrf = client.post("/api/v1/volumes/backup", json={"cluster_id": cid, "volume_id": "v1"})
    assert bad_csrf.status_code == 400
    assert bad_csrf.get_json()["error"] == "invalid_csrf"

    ok_post = client.post(
        "/api/v1/volumes/backup",
        json={"cluster_id": cid, "volume_id": "v1", "volume_name": "vol-one", "backup_mode": "full"},
        headers={"X-CSRF-Token": op_csrf},
    )
    assert ok_post.status_code == 202
    assert ok_post.get_json()["created"] is True
    assert client.get("/api/v1/admin/users").status_code == 403
    client.get("/logout")

    # Admin: OpenAPI + admin routes allowed.
    _login(client)
    spec = client.get("/api/v1/openapi.json")
    assert spec.status_code == 200
    doc = spec.get_json()
    assert doc["openapi"] == "3.1.0"
    assert "/api/v1/volumes" in doc["paths"]
    assert "/api/v1/volumes/backup" in doc["paths"]
    assert client.get("/api/v1/admin/users").status_code == 200
    assert client.get("/api/v1/admin/audit-logs").status_code == 200


@patch("app.services.volume_inventory.OpenStackClient")
def test_api_v1_volumes_all_clusters_partial_failure_and_filters(mock_cls, app, client):
    with app.app_context():
        cid_a = _create_cluster("alpha")
        cid_b = _create_cluster("beta")
        tid, _ = db.create_task(
            task_type="backup", volume_id="vol-a1", volume_name="db-primary",
            source_cluster_id=cid_a, created_by="admin",
        )
        set_task_fields(tid, status="succeeded", stage="succeeded", source_backup_id="bkp-a1")

    def fake_client(cfg, **kwargs):
        inst = Mock()
        inst.__enter__ = Mock(return_value=inst)
        inst.__exit__ = Mock(return_value=False)
        if cfg["id"] == cid_b:
            inst.list_volumes.side_effect = OpenStackError("down", code="cinder_http", http_status=503, retryable=True)
        else:
            inst.list_volumes.return_value = [
                {"id": "vol-a1", "name": "db-primary", "size": 100, "status": "available", "bootable": True},
                {"id": "vol-a2", "name": "cache-node", "size": 20, "status": "in-use", "bootable": False},
            ]
        return inst

    mock_cls.side_effect = fake_client

    _login(client)
    resp = client.get("/api/v1/volumes")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["partial"] is True
    assert body["all_failed"] is False
    assert body["total_clusters"] == 2
    assert body["responded_clusters"] == 1
    assert body["failed_clusters"] == 1
    assert body["coverage_counts"] == {"all": 2, "with_backup": 1, "without_backup": 1}
    assert len(body["items"]) == 2
    failed = [s for s in body["cluster_statuses"] if not s["ok"]]
    assert len(failed) == 1 and failed[0]["cluster_id"] == cid_b

    # Filter state + bootable + sort
    filtered = client.get("/api/v1/volumes?state=available&bootable=true&coverage=with_backup&sort=size_desc").get_json()
    assert filtered["total_volumes"] == 1
    assert filtered["items"][0]["id"] == "vol-a1"


def test_backup_policies_add_channel_dialog_rendered(app):
    from flask import render_template

    with app.test_request_context("/backup-policies"):
        html = render_template(
            "backup_policies.html",
            schedules=[],
            policies=[],
            cluster_options=[],
            channels=[],
            deliveries=[],
            can_schedule=True,
            admin=True,
            supported=True,
            deleting=False,
        )
    assert 'id="open-channel-modal-btn"' in html
    assert 'id="add-channel-dialog"' in html
    assert "Add channel" in html
    assert 'id="channel-kind-select"' in html


@patch("app.routes.backup_catalog.OpenStackClient")
def test_cinder_deleting_is_labeled_deletion_in_progress(mock_cls, app, client):
    from app.routes.backup_catalog import clear_live_status_cache

    clear_live_status_cache()
    with app.app_context():
        cid = _create_cluster("alpha")
        tid, _ = db.create_task(
            task_type="backup", volume_id="vol-del", volume_name="vol-del",
            source_cluster_id=cid, created_by="admin",
        )
        bkp_id = "11111111-1111-4111-8111-111111111111"
        set_task_fields(tid, status="succeeded", stage="succeeded", source_backup_id=bkp_id)

    mock_cls.return_value.get_backup.return_value = {
        "id": bkp_id, "status": "deleting", "size": 10, "has_dependent_backups": False,
    }
    _login(client)
    resp = client.get(f"/api/backups/live-status?ids={tid}&fresh=1")
    assert resp.status_code == 200
    entry = resp.get_json()["statuses"][str(tid)]
    assert entry["live_status"] == "deleting"
    assert entry["live_label"] == "Deletion in progress"
    assert entry["deletion_status"] is None
    assert "Result unknown" not in entry["note"]


def test_unauthenticated_access_matrix(client):
    for path in (
        "/api/v1/session",
        "/api/v1/clusters",
        "/api/v1/volumes",
        "/api/v1/openapi.json",
        "/api/v1/admin/users",
        "/api/v1/admin/audit-logs",
    ):
        resp = client.get(path)
        assert resp.status_code == 401, path
        assert resp.get_json()["error"] == "session_expired"

    for path in ("/volumes", "/app/volumes"):
        resp = client.get(path, follow_redirects=False)
        assert resp.status_code == 302, path
        assert "/login" in resp.headers["Location"]


@patch("app.services.volume_inventory.OpenStackClient")
def test_unknown_cluster_filter_makes_zero_upstream_calls(mock_cls, app, client):
    with app.app_context():
        _create_cluster("alpha")
    _login(client)

    api_resp = client.get("/api/v1/volumes?cluster_id=999999")
    assert api_resp.status_code == 404
    assert api_resp.get_json()["error"] == "cluster_not_found"

    html_resp = client.get("/volumes?cluster_id=999999")
    assert html_resp.status_code == 200
    assert "Selected cluster not found." in html_resp.data.decode()
    mock_cls.assert_not_called()


@patch("app.services.volume_inventory.OpenStackClient")
@patch("app.routes.volumes.OpenStackClient")
def test_all_clusters_failed_vs_empty_inventory(routes_cls, mock_cls, app, client):
    with app.app_context():
        _create_cluster("alpha")
        _create_cluster("beta")

    def empty_client(cfg, **kwargs):
        inst = Mock()
        inst.__enter__ = Mock(return_value=inst)
        inst.__exit__ = Mock(return_value=False)
        inst.list_volumes.return_value = []
        return inst

    mock_cls.side_effect = empty_client
    routes_cls.side_effect = empty_client
    _login(client)

    empty_api = client.get("/api/v1/volumes").get_json()
    assert empty_api["all_failed"] is False
    assert empty_api["partial"] is False
    assert empty_api["error"] is None
    assert empty_api["responded_clusters"] == 2
    assert empty_api["total_volumes"] == 0
    empty_html = client.get("/volumes").data.decode()
    assert "No volumes found in the selected scope." in empty_html

    def failing_client(cfg, **kwargs):
        inst = Mock()
        inst.__enter__ = Mock(return_value=inst)
        inst.__exit__ = Mock(return_value=False)
        inst.list_volumes.side_effect = OpenStackError("down", code="cinder_http", http_status=503, retryable=True)
        return inst

    mock_cls.side_effect = failing_client
    routes_cls.side_effect = failing_client
    fail_api = client.get("/api/v1/volumes").get_json()
    assert fail_api["all_failed"] is True
    assert fail_api["partial"] is False
    assert fail_api["responded_clusters"] == 0
    assert fail_api["failed_clusters"] == 2
    assert "All 2 clusters failed" in fail_api["error"]
    fail_html = client.get("/volumes").data.decode()
    assert "All 2 clusters failed" in fail_html
    assert "Retry all" in fail_html


@patch("app.services.volume_inventory.OpenStackClient")
def test_openapi_v1_contract_matches_live_responses(mock_cls, app, client):
    with app.app_context():
        cid = _create_cluster("alpha")

    def ok_client(cfg, **kwargs):
        inst = Mock()
        inst.__enter__ = Mock(return_value=inst)
        inst.__exit__ = Mock(return_value=False)
        inst.list_volumes.return_value = [
            {"id": "vol-1", "name": "db-01", "size": 50, "status": "available", "bootable": True},
        ]
        return inst

    mock_cls.side_effect = ok_client
    _login(client)

    spec = client.get("/api/v1/openapi.json").get_json()
    assert spec["openapi"] == "3.1.0"
    required_paths = {
        "/api/v1/openapi.json",
        "/api/v1/session",
        "/api/v1/clusters",
        "/api/v1/volumes",
        "/api/v1/volumes/{cluster_id}/{volume_id}/detail",
        "/api/v1/volumes/backup",
        "/api/v1/admin/users",
        "/api/v1/admin/audit-logs",
    }
    assert required_paths.issubset(spec["paths"].keys())

    vols = client.get("/api/v1/volumes").get_json()
    item_required = set(spec["components"]["schemas"]["VolumeItem"]["required"])
    status_required = set(spec["components"]["schemas"]["ClusterStatus"]["required"])
    assert len(vols["items"]) == 1
    assert item_required.issubset(vols["items"][0].keys())
    assert len(vols["cluster_statuses"]) == 1
    assert status_required.issubset(vols["cluster_statuses"][0].keys())

    detail = client.get(f"/api/v1/volumes/{cid}/vol-1/detail").get_json()
    assert detail["cluster_id"] == cid
    assert detail["volume_id"] == "vol-1"
    assert isinstance(detail["recovery_points"], list)
    assert "404" in spec["paths"]["/api/v1/volumes"]["get"]["responses"]


@patch("app.services.volume_inventory.OpenStackClient")
@patch("app.routes.volumes.OpenStackClient")
def test_zero_clusters_explicit_filter_returns_404_without_upstream_calls(routes_cls, mock_cls, client):
    _login(client)

    unfiltered = client.get("/api/v1/volumes")
    assert unfiltered.status_code == 200
    body = unfiltered.get_json()
    assert body["total_clusters"] == 0
    assert body["items"] == []

    explicit = client.get("/api/v1/volumes?cluster_id=1")
    assert explicit.status_code == 404
    assert explicit.get_json()["error"] == "cluster_not_found"

    html = client.get("/volumes?cluster_id=1").data.decode()
    assert "Selected cluster not found." in html

    spec = client.get("/api/v1/openapi.json").get_json()
    assert "404" in spec["paths"]["/api/v1/volumes"]["get"]["responses"]

    routes_cls.assert_not_called()
    mock_cls.assert_not_called()
