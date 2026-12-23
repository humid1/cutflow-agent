"""Resolve the client source used for login rate limiting without trusting spoofed headers."""
from __future__ import annotations

import ipaddress
from ipaddress import IPv4Network, IPv6Network


def parse_trusted_proxies(value: str | None) -> tuple[IPv4Network | IPv6Network, ...]:
    if not value:
        return ()
    networks = []
    for raw in value.split(','):
        token = raw.strip()
        if not token:
            continue
        try:
            networks.append(ipaddress.ip_network(token, strict=False))
        except ValueError as exc:
            raise ValueError('Invalid CUTFLOW_TRUSTED_PROXIES entry') from exc
    return tuple(networks)


def _trusted(address: str, networks: tuple[IPv4Network | IPv6Network, ...]) -> bool:
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    return any(parsed.version == network.version and parsed in network for network in networks)


def resolve_client_source(peer: str | None, forwarded_for: str | None,
                          trusted_proxies: tuple[IPv4Network | IPv6Network, ...]) -> str | None:
    if not peer:
        return None
    if not trusted_proxies or not _trusted(peer, trusted_proxies):
        return peer
    if not forwarded_for:
        return peer
    parts = [part.strip() for part in forwarded_for.split(',')]
    if not parts or any(not part for part in parts):
        return peer
    addresses = []
    for part in parts:
        try:
            addresses.append(str(ipaddress.ip_address(part)))
        except ValueError:
            return peer
    for address in reversed(addresses + [peer]):
        if not _trusted(address, trusted_proxies):
            return address
    return addresses[0]
