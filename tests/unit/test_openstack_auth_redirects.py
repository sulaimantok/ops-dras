from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import logging
import threading
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from app.security.redaction import failure_summary
from app.services.openstack import OpenStackClient, OpenStackError, friendly_cluster_error

DUMMY_PASSWORD = "dummy-password-marker-not-real"
DUMMY_APP_SECRET = "dummy-app-cred-secret-marker"
DUMMY_TOKEN = "dummy-x-auth-token-marker"
REDIRECT_LOCATION = "https://attacker.example/steal?token=leaked-header-value"
REDIRECT_STATUSES = (300, 301, 302, 303, 304, 307, 308)
FORBIDDEN_MARKERS = (
    DUMMY_PASSWORD,
    DUMMY_APP_SECRET,
    DUMMY_TOKEN,
    "leaked-subject-token",
    REDIRECT_LOCATION,
    "attacker.example",
)


def _cluster_cfg(auth_method="password"):
    return {
        "name": "cluster-redirect-test",
        "auth_url": "https://keystone.example/v3",
        "auth_method": auth_method,
        "username": "dummy-user",
        "password": DUMMY_PASSWORD,
        "app_cred_id": "dummy-app-cred-id" if auth_method == "application_credential" else "",
        "app_cred_secret": DUMMY_APP_SECRET if auth_method == "application_credential" else "",
        "project_name": "dummy-project",
        "project_id": "project-id" if auth_method == "password" else "",
        "user_domain": "Default",
        "project_domain": "Default",
        "region": "RegionOne",
        "verify_ssl": True,
    }


def _authenticated_client():
    client = OpenStackClient(_cluster_cfg())
    client._token = DUMMY_TOKEN
    client._cinder_endpoint = "https://cinder.example/v3/project-id"
    return client


def _redirect_response(status_code):
    resp = Mock(
        status_code=status_code,
        url="https://keystone.example/v3/auth/tokens",
        text=f"redirecting to {REDIRECT_LOCATION}",
        headers={"Location": REDIRECT_LOCATION, "X-Subject-Token": "leaked-subject-token"},
    )
    resp.json.side_effect = ValueError("No JSON")
    return resp


def _auth_success_response(token="issued-tok-123"):
    resp = Mock(
        status_code=201,
        url="https://keystone.example/v3/auth/tokens",
        headers={"X-Subject-Token": token},
    )
    resp.json.return_value = {
        "token": {
            "project": {"id": "project-id", "name": "dummy-project"},
            "catalog": [
                {
                    "type": "block-storage",
                    "endpoints": [
                        {
                            "interface": "public",
                            "url": "https://cinder.example/v3",
                            "region": "RegionOne",
                        }
                    ],
                }
            ],
        }
    }
    return resp


@pytest.mark.parametrize("status_code", REDIRECT_STATUSES)
@pytest.mark.parametrize("auth_method", ["password", "application_credential"])
@patch("app.services.openstack.requests.post")
def test_keystone_auth_rejects_redirects_without_leaking_secrets(post, auth_method, status_code, caplog):
    caplog.set_level(logging.DEBUG)
    post.return_value = _redirect_response(status_code)
    client = OpenStackClient(_cluster_cfg(auth_method=auth_method))

    with pytest.raises(OpenStackError) as error:
        client.authenticate()

    assert error.value.code == "keystone_auth"
    assert error.value.http_status == status_code
    assert error.value.retryable is False
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False

    message = str(error.value)
    assert str(status_code) in message
    assert "auth url" in message.lower()
    assert "clusters" in message.lower()
    assert "credentials" not in message.lower()
    for forbidden in FORBIDDEN_MARKERS:
        assert forbidden not in message
        assert forbidden not in caplog.text

    summary, detail = friendly_cluster_error("cluster-redirect-test", error.value)
    assert "redirect" in summary.lower()
    assert "auth url" in summary.lower()
    assert "clusters" in summary.lower()
    assert "credentials" not in summary.lower()
    for forbidden in FORBIDDEN_MARKERS:
        assert forbidden not in summary
        assert forbidden not in detail
    assert client._token is None


@pytest.mark.parametrize("status_code", REDIRECT_STATUSES)
def test_keystone_auth_loopback_never_follows_redirect(status_code, caplog):
    caplog.set_level(logging.DEBUG)
    target_hits = []
    auth_hits = []

    class TargetHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            target_hits.append(self.path)
            self.send_response(200)
            self.end_headers()

    target_server = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    target_url = f"http://127.0.0.1:{target_server.server_port}/steal"

    class RedirectAuthHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            auth_hits.append(self.path)
            self.send_response(status_code)
            self.send_header("Location", target_url)
            self.send_header("Content-Length", "0")
            self.end_headers()

    auth_server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectAuthHandler)
    target_thread = threading.Thread(target=target_server.serve_forever, daemon=True)
    auth_thread = threading.Thread(target=auth_server.serve_forever, daemon=True)
    target_thread.start()
    auth_thread.start()
    try:
        cfg = _cluster_cfg()
        cfg["auth_url"] = f"http://127.0.0.1:{auth_server.server_port}/v3"
        cfg["verify_ssl"] = False
        client = OpenStackClient(cfg, timeout=5, retry_on_401=False)

        with pytest.raises(OpenStackError) as error:
            client.authenticate()

        assert error.value.code == "keystone_auth"
        assert error.value.http_status == status_code
        assert error.value.retryable is False
        assert auth_hits == ["/v3/auth/tokens"]
        assert target_hits == []
        for forbidden in (target_url, DUMMY_PASSWORD, DUMMY_APP_SECRET, DUMMY_TOKEN):
            assert forbidden not in str(error.value)
            assert forbidden not in caplog.text
    finally:
        auth_server.shutdown()
        auth_server.server_close()
        target_server.shutdown()
        target_server.server_close()
        auth_thread.join(timeout=5)
        target_thread.join(timeout=5)


@pytest.mark.parametrize("auth_method", ["password", "application_credential"])
@patch("app.services.openstack.requests.post")
def test_keystone_auth_201_succeeds_with_redirects_disabled(post, auth_method):
    post.return_value = _auth_success_response("tok-ok-201")
    client = OpenStackClient(_cluster_cfg(auth_method=auth_method))

    token = client.authenticate()

    assert token == "tok-ok-201"
    assert client._token == "tok-ok-201"
    assert client._cinder_endpoint == "https://cinder.example/v3"
    assert client.project_id == "project-id"
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("status_code", REDIRECT_STATUSES)
@pytest.mark.parametrize(
    "operation",
    [
        lambda c: c.list_volumes(),
        lambda c: c.get_volume("vol-1"),
        lambda c: c.list_backups("vol-1"),
        lambda c: c.create_backup("vol-1", name="bkp-1"),
        lambda c: c.export_record("bkp-1"),
        lambda c: c.import_record("svc", "url"),
    ],
)
@patch("app.services.openstack.requests.request")
def test_cinder_requests_disable_and_reject_redirects(request, operation, status_code, caplog):
    caplog.set_level(logging.DEBUG)
    resp = _redirect_response(status_code)
    request.return_value = resp
    client = _authenticated_client()

    with pytest.raises(OpenStackError) as error:
        operation(client)

    assert error.value.code == "cinder_redirect"
    assert error.value.http_status == status_code
    assert error.value.retryable is False
    request.assert_called_once()
    assert request.call_args.kwargs["allow_redirects"] is False

    message = str(error.value)
    assert str(status_code) in message
    assert "block-storage endpoint" in message.lower()
    assert "service catalog" in message.lower()
    for forbidden in FORBIDDEN_MARKERS:
        assert forbidden not in message
        assert forbidden not in caplog.text


@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_inspect_connection_rejects_cinder_redirect(post, request):
    post.return_value = _auth_success_response("tok-inspect")
    request.return_value = _redirect_response(307)
    client = OpenStackClient(_cluster_cfg())

    with pytest.raises(OpenStackError) as error:
        client.inspect_connection()

    assert error.value.code == "cinder_redirect"
    assert error.value.http_status == 307
    assert error.value.retryable is False
    assert post.call_args.kwargs["allow_redirects"] is False
    assert request.call_args.kwargs["allow_redirects"] is False


@patch("app.services.openstack.requests.request")
def test_internal_request_overrides_allow_redirects_true_and_closes_stream(request):
    resp = _redirect_response(308)
    request.return_value = resp
    client = _authenticated_client()

    with pytest.raises(OpenStackError) as error:
        client._request("POST", "/backups", json={}, allow_redirects=True, stream=True)

    assert error.value.code == "cinder_redirect"
    assert error.value.http_status == 308
    assert error.value.retryable is False
    assert request.call_args.kwargs["allow_redirects"] is False
    resp.close.assert_called_once()


@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_401_retry_keeps_redirects_disabled_and_rejects_redirect(post, request):
    expired = Mock(status_code=401, url="https://cinder.example/v3/project-id/volumes/detail", text="expired")
    post.return_value = _auth_success_response("tok-refreshed")
    request.side_effect = [expired, _redirect_response(307)]
    client = _authenticated_client()

    with pytest.raises(OpenStackError) as error:
        client.list_volumes()

    assert error.value.code == "cinder_redirect"
    assert error.value.http_status == 307
    assert post.call_count == 1
    assert post.call_args.kwargs["allow_redirects"] is False
    assert request.call_count == 2
    assert all(c.kwargs["allow_redirects"] is False for c in request.call_args_list)


@pytest.mark.parametrize("status_code", [307, 308])
@patch("app.services.openstack.requests.request")
def test_delete_and_restore_preserve_unknown_outcome_codes_on_redirect(request, status_code):
    resp = _redirect_response(status_code)
    resp.__enter__ = Mock(return_value=resp)
    resp.__exit__ = Mock(return_value=False)
    request.return_value = resp
    client = _authenticated_client()

    with pytest.raises(OpenStackError) as del_err:
        client.delete_backup(str(uuid4()))
    assert del_err.value.code == "retention_delete_unknown"
    assert request.call_args.kwargs["allow_redirects"] is False

    with pytest.raises(OpenStackError) as res_err:
        client.restore_backup("bkp-1")
    assert res_err.value.code == "restore_submission_unknown"
    assert request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("status_code", REDIRECT_STATUSES)
def test_friendly_cluster_error_and_failure_summary_for_keystone_redirect(status_code):
    exc = OpenStackError(
        f"Keystone redirected the authentication request (HTTP {status_code}). "
        "Replace the Auth URL in Clusters with the final address.",
        code="keystone_auth",
        http_status=status_code,
        retryable=False,
    )
    summary, detail = friendly_cluster_error("region-redir", exc)
    assert "region-redir" in summary
    assert f"HTTP {status_code}" in summary
    assert "auth url" in summary.lower()
    assert "clusters" in summary.lower()
    assert "final address" in summary.lower()
    assert "credentials" not in summary.lower()
    assert detail == str(exc)

    notif_summary = failure_summary("backup", "failed", exc.code)
    assert notif_summary == "OpenStack authentication failed."
    for forbidden in FORBIDDEN_MARKERS:
        assert forbidden not in summary
        assert forbidden not in notif_summary


@pytest.mark.parametrize("status_code", [*REDIRECT_STATUSES, None])
def test_friendly_cluster_error_and_failure_summary_for_cinder_redirect(status_code):
    exc = OpenStackError(
        "Cinder redirected the request. Check the block-storage endpoint in the service catalog.",
        code="cinder_redirect",
        http_status=status_code,
        retryable=False,
    )
    summary, detail = friendly_cluster_error("region-redir", exc)
    assert "region-redir" in summary
    if status_code is not None:
        assert f"HTTP {status_code}" in summary
    assert "block-storage endpoint" in summary.lower()
    assert "service catalog" in summary.lower()
    assert detail == str(exc)

    notif_summary = failure_summary("backup", "failed", exc.code)
    assert "block-storage endpoint" in notif_summary.lower()
    assert "service catalog" in notif_summary.lower()
    assert failure_summary("restore", "failed", exc.code) == notif_summary
    for forbidden in FORBIDDEN_MARKERS:
        assert forbidden not in summary
        assert forbidden not in notif_summary
