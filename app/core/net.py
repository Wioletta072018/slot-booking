from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from urllib.parse import urlsplit


def _valid_ip(value: str) -> str | None:
    value = value.strip()
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        return None


def client_address(
    headers: Iterable[tuple[bytes, bytes]],
    peer: str,
    *,
    trusted_hops: int,
    client_ip_header: str | None,
) -> str:
    wanted = client_ip_header.lower().encode() if client_ip_header else None
    forwarded: list[str] = []
    for name, value in headers:
        if wanted is not None and name == wanted:
            return _valid_ip(value.decode("latin-1")) or peer
        if name == b"x-forwarded-for":
            forwarded.extend(value.decode("latin-1").split(","))
    if wanted is not None or trusted_hops <= 0:
        return peer
    hops = [part.strip() for part in forwarded if part.strip()]
    if len(hops) < trusted_hops:
        return peer
    return _valid_ip(hops[-trusted_hops]) or peer


def forwarded_scheme(headers: Iterable[tuple[bytes, bytes]]) -> str | None:
    for name, value in headers:
        if name == b"x-forwarded-proto":
            scheme = value.decode("latin-1").split(",")[-1].strip().lower()
            return scheme if scheme in {"http", "https"} else None
    return None


def same_origin(headers: Mapping[str, str]) -> bool:
    """CSRF check of a state-changing request, by ``Sec-Fetch-Site`` or, from older
    browsers, ``Origin`` (header names in lower case). A request with neither header
    doesn't come from a browser and so can't carry a victim's cookie."""
    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site in {"same-origin", "none"}
    origin = headers.get("origin")
    if origin is None:
        return True
    return bool(urlsplit(origin).netloc == headers.get("host"))
