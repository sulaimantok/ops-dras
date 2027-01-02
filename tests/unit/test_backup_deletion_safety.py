import time
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from app.services import backup_deletion, backup_retention, backup_safety, backup_scheduler
from app.services.openstack import OpenStackClient, OpenStackError


def _cluster_cfg():
    return {
        "name": "cluster-a", "auth_url": "https://keystone.example/v3",
        "auth_method": "password", "username": "user", "password": "secret",
        "app_cred_id": "", "app_cred_secret": "", "project_name": "project",
        "project_id": "project-id", "user_domain": "Default",
        "project_domain": "Default", "region": "RegionOne", "verify_ssl": True,
    }


def _authenticated_client(**kwargs):
    client = OpenStackClient(_cluster_cfg(), **kwargs)
    client._token = "token"
    client._cinder_endpoint = "https://cinder.example/v3/project-id"
    return client


def test_shared_helpers_are_wired_to_backup_safety():
    assert backup_retention.RetentionClient is OpenStackClient
    assert backup_retention._is_leaf is backup_safety.is_leaf
    assert backup_retention._cluster_busy is backup_safety.cluster_busy
    assert backup_retention.lock_cluster_operations is backup_safety.lock_cluster_operations
    assert backup_scheduler.CLUSTER_OPERATIONS_LOCK == backup_safety.CLUSTER_OPERATIONS_LOCK
    assert backup_scheduler.lock_cluster_operations is backup_safety.lock_cluster_operations


@pytest.mark.parametrize("payload,expected", [
    ({"volume_id": "vol-1", "status": "available", "has_dependent_backups": False}, True),
    ({"volume_id": "vol-1", "status": "available"}, False),
    ({"volume_id": "vol-1", "status": "available", "has_dependent_backups": None}, False),
    ({"volume_id": "vol-1", "status": "available", "has_dependent_backups": "false"}, False),
    ({"volume_id": "vol-1", "status": "available", "has_dependent_backups": 0}, False),
    ({"volume_id": "vol-1", "status": "available", "has_dependent_backups": True}, False),
    ({"volume_id": "vol-1", "status": "deleting", "has_dependent_backups": False}, False),
    ({"volume_id": "vol-2", "status": "available", "has_dependent_backups": False}, False),
    (None, False),
    ("available", False),
])
def test_is_leaf_fails_closed(payload, expected):
    assert backup_safety.is_leaf(payload, "vol-1") is expected


@patch("app.services.openstack.requests.request")
def test_delete_backup_streams_without_redirects_or_401_retry(request):
    response = Mock(status_code=202)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    observed = {}

    def capture(*args, **kwargs):
        observed["method"] = args[0]
        observed["url"] = args[1]
        observed["kwargs"] = kwargs
        observed["deadline"] = client._deadline
        return response

    request.side_effect = capture
    client = _authenticated_client(timeout=30, retry_on_401=True)
    backup_id = str(uuid4())
    before = time.monotonic()
    client.delete_backup(backup_id)

    assert observed["method"] == "DELETE"
    assert observed["url"].endswith(f"/backups/{backup_id}")
    assert observed["kwargs"]["allow_redirects"] is False
    assert observed["kwargs"]["stream"] is True
    assert 0 < observed["deadline"] - before <= 5.5
    connect_timeout, read_timeout = observed["kwargs"]["timeout"]
    assert connect_timeout <= 2.0
    assert connect_timeout + read_timeout <= 5.5
    assert client._deadline is None
    request.assert_called_once()


@patch("app.services.openstack.requests.request")
def test_delete_backup_respects_stricter_caller_deadline_and_restores_it(request):
    response = Mock(status_code=204)
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    seen = {}

    def capture(*args, **kwargs):
        seen["deadline"] = client._deadline
        return response

    request.side_effect = capture
    stricter = time.monotonic() + 1.5
    client = _authenticated_client(deadline=stricter)
    client.delete_backup(str(uuid4()))

    assert seen["deadline"] == stricter
    assert client._deadline == stricter


@pytest.mark.parametrize("status_code,expected_code", [
    (302, "retention_delete_unknown"),
    (307, "retention_delete_unknown"),
    (401, "cinder_http"),
    (500, "cinder_http"),
])
@patch("app.services.openstack.requests.request")
def test_delete_backup_does_not_retry_or_follow_redirects(request, status_code, expected_code):
    response = Mock(status_code=status_code, text="")
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    request.return_value = response

    client = _authenticated_client(retry_on_401=True)
    with pytest.raises(OpenStackError) as error:
        client.delete_backup(str(uuid4()))

    assert error.value.code == expected_code
    assert request.call_count == 1
    assert request.call_args.kwargs["allow_redirects"] is False
    assert request.call_args.kwargs["stream"] is True
    assert client._deadline is None


@patch("app.services.openstack.requests.request")
def test_delete_backup_rejects_invalid_uuid_before_network(request):
    client = _authenticated_client()
    with pytest.raises(ValueError):
        client.delete_backup("../volumes/1")
    request.assert_not_called()


@pytest.mark.parametrize("payload,expected_code", [
    ({}, "invalid_inventory"),
    ({"backups": "bad"}, "invalid_inventory"),
    ({"backups": [], "backups_links": [{"rel": "next", "href": "https://cinder.example/next"}]}, "incomplete_inventory"),
    ({"backups": [], "backup_links": [{"rel": "next", "href": "https://cinder.example/next"}]}, "incomplete_inventory"),
    ({"backups": [], "backup_links": [{"rel": "NEXT", "href": "https://cinder.example/next"}]}, "incomplete_inventory"),
    ({"backups": [], "backups_links": [{"href": "https://cinder.example/next"}]}, "incomplete_inventory"),
    ({"backups": [], "backup_links": [{"rel": " ", "href": "https://cinder.example/next"}]}, "incomplete_inventory"),
    ({"backups": [], "backup_links": ["bad"]}, "incomplete_inventory"),
    ({"backups": [], "backups_links": "bad"}, "incomplete_inventory"),
    ({"backups": [], "backup_links": "bad"}, "incomplete_inventory"),
    ({"backups": [], "backups_links": None}, "incomplete_inventory"),
    ({"backups": [], "backup_links": None}, "incomplete_inventory"),
    ({"backups": [], "count": None}, "incomplete_inventory"),
    ({"backups": [], "count": 1}, "incomplete_inventory"),
    ({"backups": [], "count": "0"}, "incomplete_inventory"),
    ({"backups": [], "count": True}, "incomplete_inventory"),
    ({"backups": [], "count": -1}, "incomplete_inventory"),
    ({"backups": [{"id": "b1", "volume_id": "other-vol"}]}, "invalid_inventory"),
    ({"backups": [{"id": None, "volume_id": "vol-1"}]}, "invalid_inventory"),
    ({"backups": [{"id": "   ", "volume_id": "vol-1"}]}, "invalid_inventory"),
])
@patch("app.services.openstack.requests.request")
def test_list_backups_strict_rejects_incomplete_or_malformed_payloads(request, payload, expected_code):
    response = Mock(status_code=200, url="https://cinder.example/v3/project-id/backups/detail")
    response.json.return_value = payload
    request.return_value = response

    client = _authenticated_client()
    with pytest.raises(OpenStackError) as error:
        client.list_backups_strict("vol-1")
    assert error.value.code == expected_code


@patch("app.services.openstack.requests.request")
def test_list_backups_strict_accepts_complete_array_and_previous_link(request):
    backup_id = str(uuid4())
    response = Mock(status_code=200, url="https://cinder.example/v3/project-id/backups/detail")
    response.json.return_value = {
        "backups": [{"id": backup_id, "volume_id": "vol-1", "status": "available"}],
        "backups_links": [{"rel": "previous", "href": "https://cinder.example/prev"}],
        "backup_links": [{"rel": "first", "href": "https://cinder.example/first"}],
        "count": 1,
    }
    request.return_value = response

    client = _authenticated_client()
    assert client.list_backups_strict("vol-1") == [{"id": backup_id, "volume_id": "vol-1", "status": "available"}]
    assert client.get_scope() == ("https://cinder.example/v3/project-id", "project-id")


@patch("app.services.openstack.requests.request")
def test_list_backups_strict_accepts_absent_pagination_metadata(request):
    response = Mock(status_code=200, url="https://cinder.example/v3/project-id/backups/detail")
    response.json.return_value = {"backups": []}
    request.return_value = response

    client = _authenticated_client()
    assert client.list_backups_strict("vol-1") == []
    assert request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("status_code", [302, 307])
@patch("app.services.openstack.requests.request")
def test_evidential_gets_disable_redirects_and_never_prove_absence(request, status_code):
    backup_id = str(uuid4())
    volume_id = str(uuid4())
    scope = ("https://cinder.example/v3/project-id", "project-id")
    redirect_resp = Mock(status_code=status_code, url="https://cinder.example/v3/project-id/backups")
    request.return_value = redirect_resp

    client = _authenticated_client()
    with pytest.raises(OpenStackError) as get_error:
        client.get_backup(backup_id)
    assert get_error.value.code == "cinder_redirect"
    assert request.call_args.kwargs["allow_redirects"] is False

    with pytest.raises(OpenStackError) as list_error:
        client.list_backups_strict(volume_id)
    assert list_error.value.code == "cinder_redirect"
    assert request.call_args.kwargs["allow_redirects"] is False

    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False

    # A 404 detail followed by a redirected inventory must also fail closed.
    not_found_resp = Mock(status_code=404, url="https://cinder.example/v3/project-id/backups/" + backup_id, text="")
    request.side_effect = [not_found_resp, redirect_resp]
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False


@pytest.mark.parametrize("raw_scope,expected", [
    (("https://cinder.example/v3/proj-a/", "proj-a"), ("https://cinder.example/v3/proj-a", "proj-a")),
    (("HTTPS://Cinder.Example:443/v3/Proj-A/", "proj-a"), ("https://cinder.example/v3/Proj-A", "proj-a")),
    (("HTTP://CINDER.EXAMPLE:80/v3/Proj-A/", "proj-a"), ("http://cinder.example/v3/Proj-A", "proj-a")),
    (("https://Cinder.Example:8776/v3/Proj-A/", "proj-a"), ("https://cinder.example:8776/v3/Proj-A", "proj-a")),
    (("HTTPS://[2001:DB8::1]:443/v3/Proj-A/", "proj-a"), ("https://[2001:db8::1]/v3/Proj-A", "proj-a")),
    (("https://[2001:DB8::1]:8776/v3/Proj-A", "proj-a"), ("https://[2001:db8::1]:8776/v3/Proj-A", "proj-a")),
    (("https://cinder.example:abc/v3/proj-a", "proj-a"), None),
    (("", "proj-a"), None),
    (("https://cinder.example/v3/proj-a", ""), None),
    (("https://user:pass@cinder.example/v3/proj-a", "proj-a"), None),
    (("https://cinder.example/v3/proj-a?token=secret", "proj-a"), None),
    (("https://cinder.example/v3/proj-a#frag", "proj-a"), None),
    (("ftp://cinder.example/v3/proj-a", "proj-a"), None),
    ((None, "proj-a"), None),
])
def test_sanitize_scope_rejects_missing_or_unsafe_endpoints(raw_scope, expected):
    assert backup_deletion.sanitize_scope(raw_scope) == expected


def test_remote_absent_requires_404_strict_inventory_and_matching_scope():
    backup_id = str(uuid4())
    other_id = str(uuid4())
    volume_id = str(uuid4())
    scope = ("https://cinder.example/v3/proj-a", "proj-a")

    client = Mock()
    client.get_scope.return_value = scope
    client.get_backup.side_effect = OpenStackError("missing", code="cinder_http", http_status=404)
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=None) is False
    client.get_backup.assert_not_called()

    client = Mock()
    client.get_scope.return_value = scope
    client.get_backup.return_value = {"id": backup_id, "volume_id": volume_id, "status": "deleting"}
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False
    client.list_backups_strict.assert_not_called()

    client = Mock()
    client.get_scope.return_value = scope
    client.get_backup.side_effect = OpenStackError("down", code="cinder_network")
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False
    client.list_backups_strict.assert_not_called()

    client = Mock()
    client.get_scope.return_value = ("https://cinder.example/v3/proj-b", "proj-b")
    client.get_backup.side_effect = OpenStackError("missing", code="cinder_http", http_status=404)
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False
    client.get_backup.assert_not_called()
    client.list_backups_strict.assert_not_called()

    # Cold client (unknown initial scope) that resolves to a different catalog on get_backup fails closed.
    client = Mock()
    client.get_scope.side_effect = [("", ""), ("https://cinder.example/v3/proj-b", "proj-b")]
    client.get_backup.side_effect = OpenStackError("missing", code="cinder_http", http_status=404)
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False
    client.list_backups_strict.assert_not_called()

    # Scope switching mid-reconciliation (e.g., after re-auth) must fail closed
    client = Mock()
    client.get_scope.side_effect = [scope, scope, ("https://cinder.example/v3/proj-b", "proj-b")]
    client.get_backup.side_effect = OpenStackError("missing", code="cinder_http", http_status=404)
    client.list_backups_strict.return_value = []
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False

    client = Mock()
    client.get_scope.return_value = scope
    client.get_backup.side_effect = OpenStackError("missing", code="cinder_http", http_status=404)
    for bad_inventory in (
        [{"id": backup_id.upper(), "volume_id": volume_id}],
        [{"id": other_id, "volume_id": "other-volume"}],
        [{"id": None, "volume_id": volume_id}],
        [{"id": 123, "volume_id": volume_id}],
        {"backups": []},
    ):
        client.list_backups_strict.return_value = bad_inventory
        assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False

    client.list_backups_strict.side_effect = OpenStackError("incomplete", code="incomplete_inventory")
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is False

    client.list_backups_strict.side_effect = None
    client.list_backups_strict.return_value = [{"id": other_id, "volume_id": volume_id}]
    assert backup_deletion._remote_absent(client, volume_id, backup_id, expected_scope=scope) is True
