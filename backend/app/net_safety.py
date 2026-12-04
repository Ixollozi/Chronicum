"""SSRF guard for every outbound fetch of a user/LLM-supplied URL.

Only public http(s) hosts are allowed: loopback, RFC1918, link-local (169.254.x — cloud
metadata), CGNAT, multicast/reserved ranges, `file://` and other schemes are rejected.
The check runs on the initial URL and again on every redirect hop (httpx request hooks fire
per hop), and DNS answers are validated too, so a public name pointing at 127.0.0.1 is blocked.

Residual risk: the HTTP client resolves the name again after the check (DNS rebinding window).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse

import httpx

BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "ip6-localhost",
        "ip6-loopback",
        "metadata.google.internal",
        "metadata",
        "instance-data",
    }
)
_BLOCKED_SUFFIXES = (".local", ".internal", ".localhost", ".localdomain", ".home.arpa")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


class UnsafeURLError(ValueError):
    """Raised when a URL targets a non-HTTP scheme or private/internal network host."""


def is_public_ip(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET:
        return False
    return bool(ip.is_global) and not ip.is_multicast


def resolve_host(host: str, port: int) -> set[str]:
    """All addresses `host` resolves to (module-level so tests can stub DNS)."""
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    return {info[4][0] for info in infos if info and info[4]}


def _precheck(url: str) -> tuple[str, str, int] | str:
    """Scheme/hostname/IP-literal checks. Returns the URL when no DNS check is needed."""
    raw = (url or "").strip()
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise UnsafeURLError(f"Unsupported URL scheme: {parsed.scheme or '(empty)'}")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise UnsafeURLError("URL is missing a hostname")
    if host in BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_SUFFIXES):
        raise UnsafeURLError(f"Blocked internal host: {host}")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        pass
    else:
        if not is_public_ip(host):
            raise UnsafeURLError(f"Blocked non-public IP address: {host}")
        return raw
    # Decimal / hex / octal IPv4 shorthands ("2130706433", "0x7f.1") are resolved by libc.
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise UnsafeURLError(f"Invalid port in URL: {raw[:120]}") from exc
    return raw, host, port


def _check_addrs(host: str, addrs: set[str]) -> None:
    if not addrs:
        raise UnsafeURLError(f"No DNS addresses for host: {host}")
    for addr in addrs:
        if not is_public_ip(addr):
            raise UnsafeURLError(f"Blocked non-public resolved address for {host}: {addr}")


def validate_public_http_url_sync(url: str) -> str:
    pre = _precheck(url)
    if isinstance(pre, str):
        return pre
    raw, host, port = pre
    try:
        addrs = resolve_host(host, port)
    except OSError as exc:
        raise UnsafeURLError(f"Could not resolve host {host}: {exc}") from exc
    _check_addrs(host, addrs)
    return raw


async def validate_public_http_url(url: str) -> str:
    """Validate that `url` is a public http/https URL and resolves only to globally routable IPs."""
    pre = _precheck(url)
    if isinstance(pre, str):
        return pre
    raw, host, port = pre
    try:
        addrs = await asyncio.to_thread(resolve_host, host, port)
    except OSError as exc:
        raise UnsafeURLError(f"Could not resolve host {host}: {exc}") from exc
    _check_addrs(host, addrs)
    return raw


async def ssrf_request_hook(request: httpx.Request) -> None:
    await validate_public_http_url(str(request.url))


def ssrf_request_hook_sync(request: httpx.Request) -> None:
    validate_public_http_url_sync(str(request.url))


def guarded_async_client_kwargs(**kwargs: Any) -> dict[str, Any]:
    """kwargs for httpx.AsyncClient that validate every request (incl. redirect hops)."""
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    hooks["request"] = [ssrf_request_hook, *hooks.get("request", [])]
    return {**kwargs, "event_hooks": hooks}


def guarded_sync_client_kwargs(**kwargs: Any) -> dict[str, Any]:
    hooks = dict(kwargs.pop("event_hooks", None) or {})
    hooks["request"] = [ssrf_request_hook_sync, *hooks.get("request", [])]
    return {**kwargs, "event_hooks": hooks}
