from unittest.mock import Mock, patch

import pytest
import requests

from app.services.openstack import OpenStackClient, OpenStackError
from config import Config


def config():
    return {
        "name": "cluster-a", "auth_url": "https://keystone.example/v3",
        "auth_method": "password", "username": "user", "password": "secret",
        "app_cred_id": "", "app_cred_secret": "", "project_name": "project",
        "project_id": "project-id", "user_domain": "Default",
        "project_domain": "Default", "region": "RegionOne", "verify_ssl": True,
    }


@patch("app.services.openstack.requests.post")
def test_keystone_network_error_is_retryable(post):
    post.side_effect = requests.Timeout("timed out")
    with pytest.raises(OpenStackError) as error:
        OpenStackClient(config()).authenticate()
    assert error.value.code == "keystone_network"
    assert error.value.retryable is True


@patch("app.services.openstack.requests.request")
def test_cinder_503_is_structured_and_retryable(request):
    response = Mock(status_code=503, text="unavailable")
    request.return_value = response
    client = OpenStackClient(config())
    client._token = "token"
    client._cinder_endpoint = "https://cinder.example/v3/project-id"
    with pytest.raises(OpenStackError) as error:
        client.list_volumes()
    assert error.value.http_status == 503
    assert error.value.code == "cinder_http"
    assert error.value.retryable is True


@patch("app.services.openstack.requests.request")
def test_create_incremental_backup_sends_incremental_flag(request):
    response = Mock(status_code=202, text="")
    response.json.return_value = {"backup": {"id": "backup-1"}}
    response.url = "https://cinder.example/v3/project-id/backups"
    request.return_value = response
    client = OpenStackClient(config())
    client._token = "token"
    client._cinder_endpoint = "https://cinder.example/v3/project-id"

    result = client.create_backup("volume-1", incremental=True)

    assert result["id"] == "backup-1"
    assert request.call_args.kwargs["json"]["backup"]["incremental"] is True


@pytest.mark.parametrize(("status", "error_code"), [(307, "restore_submission_unknown"), (401, "cinder_http")])
@patch("app.services.openstack.requests.request")
def test_restore_client_does_not_replay_post(request, status, error_code):
    request.return_value = Mock(status_code=status, text="")
    client = OpenStackClient(config())
    client._token = "token"
    client._cinder_endpoint = "https://cinder.example/v3/project-id"

    with pytest.raises(OpenStackError) as error:
        client.restore_backup("backup-1")

    assert error.value.code == error_code
    request.assert_called_once()
    assert request.call_args.kwargs["allow_redirects"] is False


@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_inspect_connection_returns_detailed_metadata(post, request):
    auth_resp = Mock(status_code=201)
    auth_resp.headers = {"X-Subject-Token": "test-token"}
    auth_resp.json.return_value = {
        "token": {
            "project": {"id": "proj-123", "name": "production"},
            "user": {"id": "user-456", "name": "admin-user"},
            "expires_at": "2026-10-12T18:00:00Z",
            "catalog": [
                {
                    "type": "block-storage",
                    "endpoints": [{"interface": "public", "url": "https://cinder.example/v3", "region": "RegionOne"}],
                }
            ],
        }
    }
    auth_resp.url = "https://keystone.example/v3/auth/tokens"
    post.return_value = auth_resp

    cinder_resp = Mock(status_code=200)
    cinder_resp.json.return_value = {"volumes": []}
    cinder_resp.url = "https://cinder.example/v3/proj-123/volumes?limit=1"
    request.return_value = cinder_resp

    client = OpenStackClient(config())
    details = client.inspect_connection()

    assert details["ok"] is True
    assert details["project_id"] == "proj-123"
    assert details["project_name"] == "production"
    assert details["cinder_endpoint"] == "https://cinder.example/v3"
    assert "block-storage" in details["catalog_services"]
    assert details["latency_ms"] >= 1


def _fake_clock():
    now = [0.0]

    def monotonic():
        return now[0]

    def sleep(seconds):
        now[0] += seconds

    return now, monotonic, sleep


def test_default_restore_poll_timeout_is_7200():
    assert Config.RESTORE_POLL_TIMEOUT == 7200


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_waits_for_volume_and_backup_available(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(side_effect=[
        {"id": "vol-1", "status": "creating"},
        {"id": "vol-1", "status": "restoring-backup"},
        {"id": "vol-1", "status": "available"},
        {"id": "vol-1", "status": "available"},
    ])
    client.get_backup = Mock(side_effect=[
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "available"},
    ])
    observed = []

    result = client.wait_for_restore_status(
        "vol-1",
        backup_id="bkp-1",
        interval=5,
        timeout=60,
        on_poll=lambda vol, bkp: observed.append((vol.get("status"), bkp.get("status"))),
    )

    assert result["status"] == "available"
    assert observed == [
        ("creating", "restoring"),
        ("restoring-backup", "restoring"),
        ("available", "restoring"),
    ]
    assert sleep.call_count == 3


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_guards_against_stale_available_while_backup_restoring(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(side_effect=[
        {"id": "vol-1", "status": "available"},
        {"id": "vol-1", "status": "restoring-backup"},
        {"id": "vol-1", "status": "available"},
    ])
    client.get_backup = Mock(side_effect=[
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "available"},
    ])

    result = client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    assert result["status"] == "available"
    assert client.get_volume.call_count == 3
    assert client.get_backup.call_count == 3


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_guards_against_single_stale_available_poll(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(side_effect=[
        {"id": "vol-1", "status": "available"},
        {"id": "vol-1", "status": "restoring-backup"},
        {"id": "vol-1", "status": "error_restoring"},
    ])
    client.get_backup = Mock(side_effect=[
        {"id": "bkp-1", "status": "available"},
        {"id": "bkp-1", "status": "restoring"},
    ])

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    assert error.value.code == "restore_failed"
    assert error.value.retryable is False
    assert "error_restoring" in str(error.value)


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_confirms_fast_available_restore(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "available"})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "available"})

    result = client.wait_for_restore_status(
        "vol-1", backup_id="bkp-1", interval=5, timeout=60, confirm_available_polls=2
    )

    assert result["status"] == "available"
    assert client.get_volume.call_count == 2
    assert sleep.call_count == 1


@pytest.mark.parametrize("vol_status", ["error_restoring", "error", "error_deleting", "deleting"])
def test_wait_for_restore_status_fails_on_volume_error_or_unexpected_status(vol_status):
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": vol_status})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "available"})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    assert error.value.code == "restore_failed"
    assert error.value.retryable is False
    assert vol_status in str(error.value)


def test_wait_for_restore_status_reports_volume_in_use_honestly():
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "in-use"})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "available"})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    message = str(error.value)
    assert error.value.code == "restore_volume_in_use"
    assert error.value.retryable is False
    assert "in-use" in message
    assert "OpenStack" in message
    assert "failed" not in message.lower()


@pytest.mark.parametrize("vol_status", ["attaching", "maintenance"])
def test_wait_for_restore_status_reports_ambiguous_non_error_status(vol_status):
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": vol_status})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "available"})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    message = str(error.value)
    assert error.value.code == "restore_status_ambiguous"
    assert error.value.retryable is False
    assert vol_status in message
    assert "OpenStack" in message
    assert "failed" not in message.lower()


def test_wait_for_restore_status_fails_on_backup_error_status():
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "restoring-backup"})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "error"})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    assert error.value.code == "restore_failed"
    assert error.value.retryable is False
    assert "error" in str(error.value)


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_timeout_message_mentions_openstack(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "restoring-backup"})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": "restoring"})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=10)

    assert error.value.code == "restore_timeout"
    assert error.value.retryable is False
    assert "may still be running in OpenStack" in str(error.value)
    assert "check" in str(error.value).lower()


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_tolerates_many_transient_errors_with_backoff(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(side_effect=[
        OpenStackError("conn reset 1", code="cinder_network", retryable=True),
        OpenStackError("conn reset 2", code="cinder_network", retryable=True),
        OpenStackError("upstream 503", code="cinder_http", http_status=503, retryable=True),
        {"id": "vol-1", "status": "restoring-backup"},
        OpenStackError("conn reset 3", code="cinder_network", retryable=True),
        {"id": "vol-1", "status": "restoring-backup"},
        {"id": "vol-1", "status": "available"},
    ])
    client.get_backup = Mock(side_effect=[
        OpenStackError("backup 503", code="cinder_http", http_status=503, retryable=True),
        {"id": "bkp-1", "status": "restoring"},
        {"id": "bkp-1", "status": "available"},
    ])
    seen_errors = []

    result = client.wait_for_restore_status(
        "vol-1",
        backup_id="bkp-1",
        interval=5,
        timeout=300,
        max_error_backoff=60,
        on_transient_error=lambda exc, count: seen_errors.append((exc.code, count)),
    )

    assert result["status"] == "available"
    assert [c.args[0] for c in sleep.call_args_list] == [5, 10, 20, 40, 60, 5]
    assert seen_errors == [
        ("cinder_network", 1),
        ("cinder_network", 2),
        ("cinder_http", 3),
        ("cinder_http", 4),
        ("cinder_network", 5),
    ]


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
def test_wait_for_restore_status_times_out_on_persistent_retryable_errors(monotonic, sleep):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    client = OpenStackClient(config())
    client.get_volume = Mock(
        side_effect=OpenStackError("service unavailable", code="cinder_http", http_status=503, retryable=True)
    )

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=30)

    message = str(error.value)
    assert error.value.code == "restore_timeout"
    assert error.value.retryable is False
    assert "service unavailable" in message
    assert "may still be running in OpenStack" in message
    assert "check" in message.lower()


@pytest.mark.parametrize("status_code", [403, 404])
@patch("app.services.openstack.time.sleep")
def test_wait_for_restore_status_fails_immediately_on_non_retryable_api_error(sleep, status_code):
    client = OpenStackClient(config())
    client.get_volume = Mock(
        side_effect=OpenStackError(
            f"HTTP {status_code}", code="cinder_http", http_status=status_code, retryable=False
        )
    )

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=300)

    assert error.value.code == "cinder_http"
    assert error.value.http_status == status_code
    assert error.value.retryable is False
    sleep.assert_not_called()


def _http_resp(status_code, url, payload=None, text="", headers=None):
    resp = Mock(status_code=status_code, url=url, text=text, headers=headers or {})
    if payload is None:
        resp.json.side_effect = ValueError("No JSON object could be decoded")
    else:
        resp.json.return_value = payload
    return resp


def _auth_ok_resp(token="tok-1", include_catalog=True):
    catalog = (
        [
            {
                "type": "block-storage",
                "endpoints": [{"interface": "public", "url": "https://cinder.example/v3", "region": "RegionOne"}],
            }
        ]
        if include_catalog
        else []
    )
    return _http_resp(
        201,
        "https://keystone.example/v3/auth/tokens",
        payload={"token": {"project": {"id": "project-id"}, "catalog": catalog}},
        headers={"X-Subject-Token": token},
    )


@pytest.mark.parametrize("status_code", [429, 503])
@patch("requests.Session.request")
def test_keystone_429_and_503_are_retryable_at_http_layer(session_request, status_code):
    session_request.return_value = _http_resp(
        status_code, "https://keystone.example/v3/auth/tokens", payload={}, text="rate limited or down"
    )
    with pytest.raises(OpenStackError) as error:
        OpenStackClient(config()).authenticate()
    assert error.value.code == "keystone_auth"
    assert error.value.http_status == status_code
    assert error.value.retryable is True


@patch("requests.Session.request")
def test_cinder_network_and_429_are_retryable_at_http_layer(session_request):
    client = OpenStackClient(config())
    client._token = "tok-1"
    client._cinder_endpoint = "https://cinder.example/v3/project-id"

    session_request.side_effect = requests.ConnectionError("reset by peer")
    with pytest.raises(OpenStackError) as net_error:
        client.get_volume("vol-1")
    assert net_error.value.code == "cinder_network"
    assert net_error.value.retryable is True

    session_request.side_effect = None
    session_request.return_value = _http_resp(
        429, "https://cinder.example/v3/project-id/volumes/vol-1", payload={}, text="too many requests"
    )
    with pytest.raises(OpenStackError) as rate_error:
        client.get_volume("vol-1")
    assert rate_error.value.code == "cinder_http"
    assert rate_error.value.http_status == 429
    assert rate_error.value.retryable is True


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("requests.Session.request")
def test_wait_for_restore_status_http_reauth_401_429_503_non_json_and_empty_catalog(
    session_request, monotonic, sleep,
):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    vol_url = "https://cinder.example/v3/project-id/volumes/vol-1"
    bkp_url = "https://cinder.example/v3/project-id/backups/bkp-1"
    auth_url = "https://keystone.example/v3/auth/tokens"

    session_request.side_effect = [
        _auth_ok_resp("tok-1"),
        _http_resp(200, vol_url, payload={"volume": {"id": "vol-1", "status": "restoring-backup"}}),
        _http_resp(200, bkp_url, payload={"backup": {"id": "bkp-1", "status": "restoring"}}),
        # Cinder 401 triggers re-auth which hits 429, 401, non-JSON 201, empty catalog, then succeeds.
        _http_resp(401, vol_url, text="expired"),
        _http_resp(429, auth_url, text="too many requests"),
        _http_resp(401, auth_url, text="temp auth failure"),
        _http_resp(201, auth_url, payload=None, text="<html>bad proxy</html>", headers={"X-Subject-Token": "tok-x"}),
        _auth_ok_resp("tok-empty", include_catalog=False),
        _auth_ok_resp("tok-2"),
        # Second 401 on retry inside _request is also tolerated and re-authenticated.
        _http_resp(401, vol_url, text="expired again"),
        _auth_ok_resp("tok-3"),
        _http_resp(401, vol_url, text="still invalid token"),
        _auth_ok_resp("tok-4"),
        _http_resp(200, vol_url, payload=None, text="<html>proxy maintenance</html>"),
        _auth_ok_resp("tok-5"),
        _http_resp(429, vol_url, text="slow down"),
        _http_resp(503, vol_url, text="unavailable"),
        requests.ConnectionError("socket hang up"),
        _http_resp(200, vol_url, payload={"volume": {"id": "vol-1", "status": "available"}}),
        _http_resp(200, bkp_url, payload={"backup": {"id": "bkp-1", "status": "available"}}),
    ]

    client = OpenStackClient(config())
    result = client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=600)

    assert result["status"] == "available"
    assert client._token == "tok-5"
    auth_calls = [
        c for c in session_request.call_args_list
        if (c.args[1] if len(c.args) > 1 else c.kwargs.get("url")) == auth_url
    ]
    assert len(auth_calls) == 9


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("requests.Session.request")
def test_wait_for_restore_status_http_persistent_401_stops_after_5_consecutive_errors(
    session_request, monotonic, sleep,
):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    session_request.return_value = _http_resp(
        401, "https://keystone.example/v3/auth/tokens", text="invalid credentials"
    )

    client = OpenStackClient(config())
    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=7200)

    message = str(error.value)
    assert error.value.code == "restore_auth_failed"
    assert error.value.retryable is False
    assert session_request.call_count == 5
    assert sleep.call_count == 4
    assert "401" in message
    assert "already accepted" in message.lower()
    assert "OpenStack" in message


@patch("app.services.openstack.time.sleep")
@patch("app.services.openstack.time.monotonic")
@patch("requests.Session.request")
def test_wait_for_restore_status_http_401_counter_resets_after_successful_poll(
    session_request, monotonic, sleep,
):
    _, fake_monotonic, fake_sleep = _fake_clock()
    monotonic.side_effect = fake_monotonic
    sleep.side_effect = fake_sleep

    vol_url = "https://cinder.example/v3/project-id/volumes/vol-1"
    bkp_url = "https://cinder.example/v3/project-id/backups/bkp-1"
    auth_url = "https://keystone.example/v3/auth/tokens"

    session_request.side_effect = [
        _auth_ok_resp("tok-1"),
        _http_resp(401, vol_url, text="expired"),
        _http_resp(401, auth_url, text="auth 401 #1"),
        _http_resp(401, auth_url, text="auth 401 #2"),
        _http_resp(401, auth_url, text="auth 401 #3"),
        _auth_ok_resp("tok-2"),
        _http_resp(200, vol_url, payload={"volume": {"id": "vol-1", "status": "restoring-backup"}}),
        _http_resp(200, bkp_url, payload={"backup": {"id": "bkp-1", "status": "restoring"}}),
        _http_resp(401, vol_url, text="expired again"),
        _http_resp(401, auth_url, text="auth 401 #4"),
        _http_resp(401, auth_url, text="auth 401 #5"),
        _http_resp(401, auth_url, text="auth 401 #6"),
        _auth_ok_resp("tok-3"),
        _http_resp(200, vol_url, payload={"volume": {"id": "vol-1", "status": "available"}}),
        _http_resp(200, bkp_url, payload={"backup": {"id": "bkp-1", "status": "available"}}),
    ]

    client = OpenStackClient(config())
    result = client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=7200)

    assert result["status"] == "available"
    assert client._token == "tok-3"


def test_wait_for_restore_status_backup_404_when_volume_available_marks_backup_missing():
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "available"})
    client.get_backup = Mock(
        side_effect=OpenStackError("not found", code="cinder_http", http_status=404, retryable=False)
    )

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    message = str(error.value)
    assert error.value.code == "restore_backup_missing"
    assert error.value.retryable is False
    assert "already accepted" in message.lower()
    assert "OpenStack" in message
    assert "failed" not in message.lower()


@pytest.mark.parametrize("bkp_status", ["deleting", "deleted"])
def test_wait_for_restore_status_backup_deleting_or_deleted_when_volume_available_marks_backup_missing(bkp_status):
    client = OpenStackClient(config())
    client.get_volume = Mock(return_value={"id": "vol-1", "status": "available"})
    client.get_backup = Mock(return_value={"id": "bkp-1", "status": bkp_status})

    with pytest.raises(OpenStackError) as error:
        client.wait_for_restore_status("vol-1", backup_id="bkp-1", interval=5, timeout=60)

    message = str(error.value)
    assert error.value.code == "restore_backup_missing"
    assert error.value.retryable is False
    assert bkp_status in message
    assert "already accepted" in message.lower()
    assert "OpenStack" in message
    assert "failed" not in message.lower()


@patch("app.services.openstack.time.monotonic")
@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_client_deadline_splits_connect_and_read_timeouts(post, request, monotonic):
    now = [100.0]
    monotonic.side_effect = lambda: now[0]

    def fake_post(*args, **kwargs):
        now[0] += 1.5
        return _auth_ok_resp("tok-1")

    post.side_effect = fake_post
    request.return_value = _http_resp(
        200,
        "https://cinder.example/v3/project-id/backups/bkp-1",
        payload={"backup": {"id": "bkp-1", "status": "available"}},
    )

    client = OpenStackClient(config(), timeout=5, deadline=105.0, retry_on_401=False)
    backup = client.get_backup("bkp-1")

    assert backup["status"] == "available"
    auth_timeout = post.call_args.kwargs["timeout"]
    assert isinstance(auth_timeout, tuple) and len(auth_timeout) == 2
    assert sum(auth_timeout) <= 5.001

    cinder_timeout = request.call_args.kwargs["timeout"]
    assert isinstance(cinder_timeout, tuple) and len(cinder_timeout) == 2
    assert sum(cinder_timeout) <= 3.501


@patch("app.services.openstack.time.monotonic")
@patch("app.services.openstack.requests.post")
def test_client_deadline_expired_raises_without_http_call(post, monotonic):
    monotonic.return_value = 200.0
    client = OpenStackClient(config(), timeout=5, deadline=199.0, retry_on_401=False)

    with pytest.raises(OpenStackError) as error:
        client.authenticate()

    assert error.value.code == "timeout"
    post.assert_not_called()


@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_client_retry_on_401_false_does_not_reauthenticate(post, request):
    post.return_value = _auth_ok_resp("tok-1")
    request.return_value = _http_resp(401, "https://cinder.example/v3/project-id/backups/bkp-1", text="expired")

    client = OpenStackClient(config(), timeout=5, retry_on_401=False)
    with pytest.raises(OpenStackError) as error:
        client.get_backup("bkp-1")

    assert error.value.http_status == 401
    assert post.call_count == 1
    assert request.call_count == 1


@patch("app.services.openstack.time.monotonic")
@patch("app.services.openstack.requests.request")
@patch("app.services.openstack.requests.post")
def test_client_auth_timeout_caps_keystone_separately_from_volume_deadline(post, request, monotonic):
    now = [100.0]
    monotonic.side_effect = lambda: now[0]

    def fake_post(*args, **kwargs):
        now[0] += 0.5
        return _auth_ok_resp("tok-1")

    post.side_effect = fake_post
    request.return_value = _http_resp(
        200,
        "https://cinder.example/v3/project-id/volumes/detail",
        payload={"volumes": []},
    )

    client = OpenStackClient(config(), timeout=12, deadline=112.0, auth_timeout=5, retry_on_401=False)
    assert client.list_volumes() == []

    auth_timeout = post.call_args.kwargs["timeout"]
    assert isinstance(auth_timeout, tuple) and len(auth_timeout) == 2
    assert auth_timeout[0] <= 2.0
    assert sum(auth_timeout) <= 5.001

    cinder_timeout = request.call_args.kwargs["timeout"]
    assert isinstance(cinder_timeout, tuple) and len(cinder_timeout) == 2
    assert sum(cinder_timeout) > 11.0
    assert sum(cinder_timeout) <= 11.501


@patch("app.services.openstack.requests.post")
def test_client_auth_timeout_without_deadline_applies_to_authenticate(post):
    post.return_value = _auth_ok_resp("tok-1")

    client = OpenStackClient(config(), timeout=30, auth_timeout=4, retry_on_401=False)
    client.authenticate()

    auth_timeout = post.call_args.kwargs["timeout"]
    assert isinstance(auth_timeout, tuple) and len(auth_timeout) == 2
    assert sum(auth_timeout) <= 4.001
