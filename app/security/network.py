"""Client IP resolution and trusted-proxy validation helpers."""
from functools import lru_cache
import ipaddress
import logging

from flask import current_app, request

logger = logging.getLogger(__name__)
MAX_IP_LENGTH = 64


def _parse_ip(raw):
    """Parse and canonicalize a single IP literal, rejecting zone IDs and invalid values."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or "%" in text:
        return None
    try:
        addr = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr


def _format_ip(addr):
    if addr is None:
        return None
    text = str(addr)
    return text if len(text) <= MAX_IP_LENGTH else None


def _is_trusted(addr, networks):
    return any(addr in network for network in networks)


@lru_cache(maxsize=32)
def parse_trusted_proxies(raw):
    """Parse comma-separated trusted proxy IPs/CIDRs into IP network objects."""
    if raw is None:
        return ()
    if not isinstance(raw, str):
        raise ValueError(
            "TRUSTED_PROXIES must be a comma-separated string of IP addresses or CIDR ranges."
        )
    networks = []
    for entry in raw.split(","):
        token = entry.strip()
        if not token:
            continue
        if "%" in token:
            raise ValueError(
                f"Invalid TRUSTED_PROXIES entry {token!r}: IPv6 zone identifiers are not allowed."
            )
        try:
            network = ipaddress.ip_network(token, strict=False)
        except ValueError:
            raise ValueError(
                f"Invalid TRUSTED_PROXIES entry {token!r}: must be a valid IP address or CIDR range."
            ) from None
        if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
            mapped_prefixlen = max(0, network.prefixlen - 96)
            network = ipaddress.IPv4Network(
                (network.network_address.ipv4_mapped, mapped_prefixlen),
                strict=False,
            )
        if network.prefixlen == 0:
            logger.warning(
                "TRUSTED_PROXIES includes %s (prefixlen 0), which trusts X-Forwarded-For from every peer IP.",
                network,
            )
        networks.append(network)
    return tuple(networks)


def resolve_client_ip(remote_addr, x_forwarded_for=None, trusted_proxies=""):
    """Resolve the client IP safely by peeling trusted proxies from right to left.

    When trusted_proxies is empty, or when remote_addr is not inside trusted_proxies,
    X-Forwarded-For is ignored and only validated remote_addr is returned.
    """
    direct_addr = _parse_ip(remote_addr)
    if direct_addr is None:
        return None

    networks = parse_trusted_proxies(trusted_proxies)
    if not networks or not _is_trusted(direct_addr, networks):
        return _format_ip(direct_addr)

    if not x_forwarded_for or not isinstance(x_forwarded_for, str):
        return _format_ip(direct_addr)

    for raw_hop in reversed(x_forwarded_for.split(",")):
        hop_addr = _parse_ip(raw_hop)
        if hop_addr is None:
            return _format_ip(direct_addr)
        if not _is_trusted(hop_addr, networks):
            return _format_ip(hop_addr)

    return _format_ip(direct_addr)


def get_client_ip():
    """Return the validated client IP for the active Flask request."""
    forwarded_headers = request.headers.getlist("X-Forwarded-For")
    x_forwarded_for = ",".join(forwarded_headers) if forwarded_headers else None
    return resolve_client_ip(
        request.remote_addr,
        x_forwarded_for=x_forwarded_for,
        trusted_proxies=current_app.config.get("TRUSTED_PROXIES", ""),
    )
