"""Resolve platform identity using configured networks and the actual TCP peer."""

from ipaddress import IPv4Network, IPv6Address, IPv6Network, ip_address
from re import fullmatch

from fastapi import Request

from app.services.consultation.identity import PlatformAuthenticationRequired, PlatformPrincipal

type PlatformNetwork = IPv4Network | IPv6Network

LOOPBACK_NETWORKS: tuple[PlatformNetwork, ...] = (IPv4Network("127.0.0.0/8"), IPv6Network("::1/128"))


def platform_principal(
    request: Request, scope: tuple[str, str], networks: tuple[PlatformNetwork, ...]
) -> PlatformPrincipal:
    """Trust identity headers only from explicitly configured platform peers."""
    subjects = request.headers.getlist("x-consultation-subject")
    if request.client is None or len(subjects) != 1 or fullmatch(r"[A-Za-z0-9._:-]{1,128}", subjects[0]) is None:
        raise PlatformAuthenticationRequired
    try:
        peer = ip_address(request.client.host)
    except ValueError:
        raise PlatformAuthenticationRequired from None
    mapped_peer = peer.ipv4_mapped if isinstance(peer, IPv6Address) else None
    if not any(peer in network or (mapped_peer is not None and mapped_peer in network) for network in networks):
        raise PlatformAuthenticationRequired
    return PlatformPrincipal(*scope, subjects[0])
