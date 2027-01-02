import ipaddress
import logging

import pytest
from werkzeug.datastructures import Headers

from app.security.network import get_client_ip, parse_trusted_proxies, resolve_client_ip


def test_parse_trusted_proxies_empty_and_whitespace():
    assert parse_trusted_proxies("") == ()
    assert parse_trusted_proxies("   ,  , ") == ()
    assert parse_trusted_proxies(None) == ()


def test_parse_trusted_proxies_valid_entries():
    networks = parse_trusted_proxies("127.0.0.1, 172.16.0.0/12, 2001:db8::/32")
    assert networks == (
        ipaddress.ip_network("127.0.0.1/32"),
        ipaddress.ip_network("172.16.0.0/12"),
        ipaddress.ip_network("2001:db8::/32"),
    )


@pytest.mark.parametrize(
    "raw",
    [
        "not-an-ip",
        "10.0.0.999",
        "10.0.0.0/99",
        "127.0.0.1, invalid",
        "fe80::1%eth0",
        "fe80::/64%eth0",
        12345,
    ],
)
def test_parse_trusted_proxies_rejects_invalid_entries(raw):
    with pytest.raises(ValueError, match="TRUSTED_PROXIES"):
        parse_trusted_proxies(raw)


def test_parse_trusted_proxies_normalizes_ipv4_mapped_ipv6():
    assert parse_trusted_proxies("::ffff:10.0.0.1") == (ipaddress.ip_network("10.0.0.1/32"),)
    assert parse_trusted_proxies("::ffff:10.0.0.0/104") == (ipaddress.ip_network("10.0.0.0/8"),)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.0.0.0/0", "0.0.0.0/0"),
        ("::/0", "::/0"),
        ("::ffff:0:0/96", "0.0.0.0/0"),
    ],
)
def test_parse_trusted_proxies_warns_on_prefixlen_zero(caplog, raw, expected):
    parse_trusted_proxies.cache_clear()
    with caplog.at_level(logging.WARNING, logger="app.security.network"):
        networks = parse_trusted_proxies(raw)
    assert networks == (ipaddress.ip_network(expected),)
    assert any(expected in rec.message and "prefixlen 0" in rec.message for rec in caplog.records)


@pytest.mark.parametrize("raw", ["172.18.0.1", "10.0.0.0/8", "2001:db8::/32"])
def test_parse_trusted_proxies_does_not_warn_on_normal_entries(caplog, raw):
    parse_trusted_proxies.cache_clear()
    with caplog.at_level(logging.WARNING, logger="app.security.network"):
        parse_trusted_proxies(raw)
    assert caplog.records == []


def test_empty_trusted_proxies_ignores_xff():
    assert (
        resolve_client_ip(
            "203.0.113.5",
            x_forwarded_for="198.51.100.20",
            trusted_proxies="",
        )
        == "203.0.113.5"
    )


def test_untrusted_direct_peer_ignores_xff():
    assert (
        resolve_client_ip(
            "203.0.113.5",
            x_forwarded_for="1.2.3.4, 198.51.100.20",
            trusted_proxies="10.0.0.1",
        )
        == "203.0.113.5"
    )


def test_single_trusted_proxy_ignores_spoofed_leftmost_xff():
    assert (
        resolve_client_ip(
            "10.0.0.1",
            x_forwarded_for="1.2.3.4, 198.51.100.20",
            trusted_proxies="10.0.0.1",
        )
        == "198.51.100.20"
    )


def test_multi_hop_trusted_proxy_chain_peels_right_to_left():
    assert (
        resolve_client_ip(
            "10.0.0.1",
            x_forwarded_for="1.2.3.4, 198.51.100.20, 10.0.0.2",
            trusted_proxies="10.0.0.0/8",
        )
        == "198.51.100.20"
    )


def test_all_hops_trusted_falls_back_to_remote_addr():
    assert (
        resolve_client_ip(
            "10.0.0.1",
            x_forwarded_for="10.0.0.3, 10.0.0.2",
            trusted_proxies="10.0.0.0/8",
        )
        == "10.0.0.1"
    )


@pytest.mark.parametrize(
    "spoofed_xff",
    [
        "x" * 120,
        "198.51.100.20, not-an-ip",
        "198.51.100.20, ",
        "198.51.100.20, 2001:db8::1%eth0",
        "198.51.100.20:443",
        "[2001:db8::1]",
        '"198.51.100.20"',
    ],
)
def test_malformed_or_oversized_xff_falls_back_to_remote_addr(spoofed_xff):
    assert (
        resolve_client_ip(
            "10.0.0.1",
            x_forwarded_for=spoofed_xff,
            trusted_proxies="10.0.0.1",
        )
        == "10.0.0.1"
    )


def test_ipv6_canonicalization_and_ipv4_mapped_matching():
    assert (
        resolve_client_ip(
            "::ffff:10.0.0.1",
            x_forwarded_for="2001:0db8:0000:0000::0001",
            trusted_proxies="10.0.0.0/8",
        )
        == "2001:db8::1"
    )
    assert (
        resolve_client_ip(
            "::1",
            x_forwarded_for="::ffff:198.51.100.42",
            trusted_proxies="::1, 127.0.0.1",
        )
        == "198.51.100.42"
    )


@pytest.mark.parametrize("remote_addr", [None, "", "not-an-ip", "x" * 100, "fe80::1%en0"])
def test_invalid_remote_addr_returns_none(remote_addr):
    assert resolve_client_ip(remote_addr, x_forwarded_for="198.51.100.20", trusted_proxies="10.0.0.1") is None


def test_get_client_ip_joins_separate_xff_header_entries(app, monkeypatch):
    app.config["TRUSTED_PROXIES"] = "10.0.0.1"
    multi_headers = Headers(
        [
            ("X-Forwarded-For", "1.2.3.4"),
            ("X-Forwarded-For", "198.51.100.20"),
        ]
    )
    with app.test_request_context("/login", environ_base={"REMOTE_ADDR": "10.0.0.1"}) as ctx:
        monkeypatch.setattr(ctx.request, "headers", multi_headers)
        assert ctx.request.headers.getlist("X-Forwarded-For") == ["1.2.3.4", "198.51.100.20"]
        assert get_client_ip() == "198.51.100.20"
