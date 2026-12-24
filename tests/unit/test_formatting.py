from datetime import datetime, timedelta, timezone

import pytest

from app.formatting import DEFAULT_BACKUP_MODE, format_duration, format_gib, format_utc
from app.services.openstack import OpenStackError, friendly_cluster_error, parse_size_gib


def test_default_backup_mode_is_automatic():
    assert DEFAULT_BACKUP_MODE == "automatic"


@pytest.mark.parametrize(
    ("raw", "now", "expected"),
    [
        (None, datetime(2026, 12, 24, tzinfo=timezone.utc), ""),
        ("", datetime(2026, 12, 24, tzinfo=timezone.utc), ""),
        ("   ", datetime(2026, 12, 24, tzinfo=timezone.utc), ""),
        (datetime(2026, 12, 21, 23, 15, 42, 123456), datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        (datetime(2026, 12, 21, 23, 15, tzinfo=timezone.utc), datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        (datetime(2026, 12, 22, 6, 15, tzinfo=timezone(timedelta(hours=7))), datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        ("2026-12-21T23:15:00.123456Z", datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        ("2026-12-21 23:15:00.999999", datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        ("2026-12-22T06:15:00+07:00", datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 23:15 UTC"),
        ("2025-12-21T23:15:00Z", datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 2025 23:15 UTC"),
        (datetime(2025, 12, 21, 23, 15), datetime(2026, 12, 24, tzinfo=timezone.utc), "21 Dec 2025 23:15 UTC"),
        ("2027-01-01T00:05:00Z", datetime(2026, 12, 31, 23, 59, tzinfo=timezone.utc), "01 Jan 2027 00:05 UTC"),
        ("not-a-timestamp", datetime(2026, 12, 24, tzinfo=timezone.utc), "not-a-timestamp"),
    ],
)
def test_format_utc(raw, now, expected):
    assert format_utc(raw, now=now) == expected


@pytest.mark.parametrize(
    ("started", "finished", "expected"),
    [
        (None, datetime(2026, 12, 21, 10, 0), ""),
        (datetime(2026, 12, 21, 10, 0), None, ""),
        (datetime(2026, 12, 21, 10, 5), datetime(2026, 12, 21, 10, 0), ""),
        (datetime(2026, 12, 21, 10, 0, 0), datetime(2026, 12, 21, 10, 0, 42), "42s"),
        ("2026-12-21T10:00:00Z", "2026-12-21T10:04:12Z", "4 min"),
        (datetime(2026, 12, 21, 10, 0), datetime(2026, 12, 21, 12, 0), "2h"),
        (datetime(2026, 12, 21, 10, 0), datetime(2026, 12, 21, 11, 15), "1h 15m"),
    ],
)
def test_format_duration(started, finished, expected):
    assert format_duration(started, finished) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        (False, ""),
        (True, ""),
        (0, ""),
        (-5, ""),
        (80, "80 GiB"),
        (2048, "2,048 GiB"),
        ("1024", "1,024 GiB"),
        ("abc", ""),
    ],
)
def test_format_gib(raw, expected):
    assert format_gib(raw) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"size": 80}, 80),
        ({"size": "120"}, 120),
        ({"size": " 64 "}, 64),
        ({"size": 0}, None),
        ({"size": -10}, None),
        ({"size": True}, None),
        ({"size": False}, None),
        ({"size": None}, None),
        ({"size": "unknown"}, None),
        ({}, None),
        (None, None),
        ("not-a-dict", None),
    ],
)
def test_parse_size_gib(payload, expected):
    assert parse_size_gib(payload) == expected


@pytest.mark.parametrize(
    ("exc", "expected_snippet"),
    [
        (OpenStackError("raw timeout", code="timeout"), "is not responding"),
        (OpenStackError("raw conn", code="keystone_network"), "is not responding"),
        (OpenStackError("raw cinder", code="cinder_network"), "is not responding"),
        (OpenStackError("401", code="keystone_auth", http_status=401), "Authentication failed"),
        (OpenStackError("missing", code="cinder_catalog_missing"), "block-storage endpoint"),
        (OpenStackError("busy", code="cinder_http", http_status=503), "temporary Cinder error (HTTP 503)"),
        (OpenStackError("rate", code="cinder_http", http_status=429), "temporary Cinder error (HTTP 429)"),
        (OpenStackError("denied", code="cinder_http", http_status=403), "rejected the request (HTTP 403)"),
        (OpenStackError("other", code="invalid_json"), "Could not load data from region-x"),
    ],
)
def test_friendly_cluster_error(exc, expected_snippet):
    summary, detail = friendly_cluster_error("region-x", exc)
    assert expected_snippet in summary
    assert "region-x" in summary
    assert detail == str(exc)
