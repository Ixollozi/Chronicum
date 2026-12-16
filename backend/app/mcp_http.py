"""Optional Streamable HTTP MCP mounted on the FastAPI app at /mcp."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlparse

from app.config import get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

_mcp: Any = None
_asgi: Any = None

_LOOPBACK_HOSTS: tuple[str, ...] = (
    "127.0.0.1",
    "127.0.0.1:*",
    "localhost",
    "localhost:*",
    "[::1]",
    "[::1]:*",
)
_LOOPBACK_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1",
    "http://127.0.0.1:*",
    "http://localhost",
    "http://localhost:*",
    "http://[::1]",
    "http://[::1]:*",
)
_TEST_HOSTS: tuple[str, ...] = ("test", "test:*", "testserver", "testserver:*")
_TEST_ORIGINS: tuple[str, ...] = (
    "http://test",
    "http://test:*",
    "http://testserver",
    "http://testserver:*",
)


def _append_unique(items: list[str], value: str) -> None:
    if value and value not in items:
        items.append(value)


def _format_host(hostname: str) -> str:
    h = hostname.strip().lower()
    if ":" in h and not h.startswith("["):
        return f"[{h}]"
    return h


def _add_host_variants(allowed_hosts: list[str], netloc: str, hostname: str | None = None, port: int | None = None) -> None:
    clean_netloc = netloc.strip().lower()
    if not clean_netloc or clean_netloc == "*":
        return
    _append_unique(allowed_hosts, clean_netloc)
    if port is None and not clean_netloc.endswith(":*"):
        base = _format_host(hostname) if hostname else clean_netloc
        _append_unique(allowed_hosts, base)
        _append_unique(allowed_hosts, f"{base}:*")


def _add_origin_variants(allowed_origins: list[str], origin: str) -> None:
    clean = origin.strip().rstrip("/")
    if not clean or clean == "*":
        return
    parsed = urlparse(clean)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return
    canonical = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"
    _append_unique(allowed_origins, canonical)
    if parsed.port is None and parsed.hostname:
        host = _format_host(parsed.hostname)
        _append_unique(allowed_origins, f"{parsed.scheme.lower()}://{host}:*")


def build_mcp_transport_security(settings: Any | None = None) -> Any:
    """Build TransportSecuritySettings from WEB_ORIGIN, CORS_ORIGINS, and MCP_ALLOWED_HOSTS.

    Includes both exact hosts (e.g. ``chronicum.neosamptech.uz`` for HTTPS on 443) and
    ``host:*`` wildcards because MCP's TransportSecurityMiddleware only matches ``:*`` when
    the incoming Host header carries an explicit port.
    """
    from mcp.server.transport_security import TransportSecuritySettings

    cfg = settings or get_settings()
    is_prod = bool(getattr(cfg, "is_production", False))

    allowed_hosts: list[str] = []
    allowed_origins: list[str] = []

    for h in _LOOPBACK_HOSTS:
        _append_unique(allowed_hosts, h)
    for o in _LOOPBACK_ORIGINS:
        _append_unique(allowed_origins, o)

    if not is_prod:
        for h in _TEST_HOSTS:
            _append_unique(allowed_hosts, h)
        for o in _TEST_ORIGINS:
            _append_unique(allowed_origins, o)

    raw_origins: list[str] = list(getattr(cfg, "cors_origin_list", []) or [])
    web_origin = (getattr(cfg, "web_origin", "") or "").strip().rstrip("/")
    if web_origin and web_origin not in raw_origins:
        raw_origins.append(web_origin)

    for origin in raw_origins:
        parsed = urlparse(origin)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        _add_origin_variants(allowed_origins, origin)
        _add_host_variants(allowed_hosts, parsed.netloc, parsed.hostname, parsed.port)

    for entry in getattr(cfg, "mcp_allowed_host_list", []) or []:
        raw = entry.strip()
        if not raw or raw == "*":
            if raw == "*":
                log.warning("mcp_allowed_hosts_wildcard_ignored")
            continue
        if raw.startswith(("http://", "https://")):
            parsed = urlparse(raw)
            if parsed.netloc:
                _add_origin_variants(allowed_origins, raw)
                _add_host_variants(allowed_hosts, parsed.netloc, parsed.hostname, parsed.port)
            continue
        # Bare host or host:port
        parsed = urlparse(f"https://{raw}")
        _add_host_variants(allowed_hosts, raw, parsed.hostname, parsed.port)
        if parsed.hostname:
            base_host = _format_host(parsed.hostname)
            if parsed.port is not None:
                _add_origin_variants(allowed_origins, f"https://{base_host}:{parsed.port}")
                if not is_prod:
                    _add_origin_variants(allowed_origins, f"http://{base_host}:{parsed.port}")
            else:
                _add_origin_variants(allowed_origins, f"https://{base_host}")
                if not is_prod:
                    _add_origin_variants(allowed_origins, f"http://{base_host}")

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


def _resolve_runtime_api_url(settings: Any) -> str | None:
    explicit = (getattr(settings, "chronicum_api_url", "") or "").strip().rstrip("/")
    if explicit:
        return explicit
    port = getattr(settings, "chronicum_api_port", None)
    if port:
        return f"http://127.0.0.1:{int(port)}"
    return None


def _sync_session_manager_security(settings: Any) -> None:
    manager = getattr(_mcp, "session_manager", None) if _mcp is not None else None
    if manager is not None and hasattr(manager, "security_settings"):
        try:
            manager.security_settings = build_mcp_transport_security(settings)
        except Exception as exc:
            log.warning("mcp_security_refresh_failed", error=str(exc)[:200])


def _current_mcp_auth_policy() -> tuple[str, bool]:
    settings = get_settings()
    token = (settings.web_api_token or "").strip()
    try:
        from chronicum_mcp.config import set_runtime_api_url, set_runtime_token

        set_runtime_token(token)
        set_runtime_api_url(_resolve_runtime_api_url(settings))
    except Exception:
        pass
    _sync_session_manager_security(settings)
    return token, bool(settings.allow_placeholder_secrets)


_VALID_TOKEN_TTL_SEC = 60.0
_valid_tokens: dict[str, float] = {}


async def validate_user_token(token: str) -> bool:
    """True when `token` is a live session JWT or personal API token (cached for 60 s)."""
    import hashlib
    import time

    from fastapi import HTTPException

    from app.api.deps import require_auth
    from app.db import SessionLocal

    key = hashlib.sha256(token.encode("utf-8")).hexdigest()
    now = time.monotonic()
    exp = _valid_tokens.get(key)
    if exp is not None and exp > now:
        return True
    async with SessionLocal() as session:
        try:
            auth = await require_auth(authorization=f"Bearer {token}", token=None, session=session)
        except HTTPException as exc:
            if exc.status_code == 401:
                _valid_tokens.pop(key, None)
                return False
            raise
    if not auth.user_id and not auth.is_admin:
        return False
    if len(_valid_tokens) > 2000:
        _valid_tokens.clear()
    _valid_tokens[key] = now + _VALID_TOKEN_TTL_SEC
    return True


def reset_token_cache() -> None:
    _valid_tokens.clear()


def build_mcp_asgi(*, force_rebuild: bool = False) -> tuple[Any, Any] | tuple[None, None]:
    global _mcp, _asgi
    if _mcp is not None and not force_rebuild:
        return _mcp, _asgi
    try:
        from chronicum_mcp.config import set_runtime_token
        from chronicum_mcp.http_auth import BearerAuthMiddleware
        from chronicum_mcp.tools import create_mcp
    except ImportError as exc:
        log.warning("mcp_package_missing", error=str(exc)[:200])
        return None, None

    try:
        settings = get_settings()
        token, allow_placeholders = _current_mcp_auth_policy()
        set_runtime_token(token)
        mcp = create_mcp()
        try:
            from app.services.mcp_upstreams import load_upstreams, register_upstream_tools

            if load_upstreams():
                register_upstream_tools(mcp)
        except Exception as exc:
            log.warning("mcp_upstreams_register_failed", error=str(exc)[:200])
        security_settings = build_mcp_transport_security(settings)
        # mcp 2.x: path and transport security are passed to streamable_http_app().
        # Mounted at /mcp, so the inner path is "/".
        app = mcp.streamable_http_app(streamable_http_path="/", transport_security=security_settings)
        if hasattr(app, "add_middleware"):
            app.add_middleware(
                BearerAuthMiddleware,
                token=token,
                allow_placeholder_secrets=allow_placeholders,
                token_provider=_current_mcp_auth_policy,
                token_validator=validate_user_token,
            )
        else:
            app = BearerAuthMiddleware(
                app,
                token=token,
                allow_placeholder_secrets=allow_placeholders,
                token_provider=_current_mcp_auth_policy,
                token_validator=validate_user_token,
            )
        _mcp, _asgi = mcp, app
        _sync_session_manager_security(settings)
        log.info(
            "mcp_http_ready",
            path="/mcp",
            allowed_hosts_count=len(getattr(security_settings, "allowed_hosts", [])),
        )
        return mcp, app
    except Exception as exc:
        log.warning("mcp_http_failed", error=str(exc)[:300])
        return None, None


def mcp_http_enabled() -> bool:
    return _asgi is not None
