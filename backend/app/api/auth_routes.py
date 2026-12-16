"""Google OAuth + session + personal API tokens (MCP)."""

from __future__ import annotations

import hmac
import ipaddress
import secrets
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthContext, require_auth
from app.config import get_settings
from app.db import get_session
from app.logging_setup import get_logger
from app.models import User
from app.services import auth as auth_svc

router = APIRouter(prefix="/api/auth", tags=["auth"])
log = get_logger(__name__)

OAUTH_STATE_COOKIE = "chr_oauth_state"
OAUTH_ORIGIN_COOKIE = "chr_oauth_origin"
OAUTH_REDIRECT_URI_COOKIE = "chr_oauth_redirect_uri"
_OAUTH_STATE_TTL = 600


def _allowed_web_origin(candidate: str | None, settings) -> str | None:
    """Return canonical scheme://netloc if candidate is an allowed web origin (no open redirect)."""
    if not candidate:
        return None
    try:
        p = urlparse(candidate.strip())
    except ValueError:
        return None
    if p.scheme not in {"http", "https"} or not p.netloc:
        return None
    origin = f"{p.scheme}://{p.netloc}".rstrip("/")
    allowed = {o.rstrip("/") for o in settings.cors_origin_list}
    if settings.web_origin:
        allowed.add(settings.web_origin.rstrip("/"))
    return origin if origin in allowed else None


class MeOut(BaseModel):
    id: str | None
    email: str | None
    email_verified: bool = False
    username: str | None = None
    name: str | None
    picture_url: str | None
    is_admin: bool
    is_owner: bool = False
    has_password: bool = False
    google_oauth_ready: bool


class PasswordRegisterIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class PasswordLoginIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=320)
    password: str = Field(..., min_length=1, max_length=256)


class PasswordSetIn(BaseModel):
    username: str | None = Field(default=None, max_length=64)
    new_password: str = Field(..., min_length=1, max_length=256)


class PasswordChangeIn(BaseModel):
    current_password: str | None = Field(default=None, max_length=256)
    new_password: str = Field(..., min_length=1, max_length=256)


class RecoveryResetIn(BaseModel):
    username: str = Field(..., min_length=1, max_length=320)
    recovery_code: str = Field(..., min_length=1, max_length=64)
    new_password: str = Field(..., min_length=1, max_length=256)


class SessionTokenOut(BaseModel):
    token: str
    token_type: str = "bearer"


class RegisterTokenOut(SessionTokenOut):
    recovery_codes: list[str]


class TokenCreate(BaseModel):
    label: str | None = Field(default=None, max_length=120)


class TokenOut(BaseModel):
    id: str
    label: str | None
    token_prefix: str
    created_at: str | None
    last_used_at: str | None


class TokenCreatedOut(TokenOut):
    token: str


def _canonical_netloc(scheme: str, netloc: str) -> str:
    """Normalize host[:port] by stripping default ports (80/443) for comparison."""
    clean = netloc.strip().lower()
    if scheme == "http" and clean.endswith(":80"):
        return clean[:-3]
    if scheme == "https" and clean.endswith(":443"):
        return clean[:-4]
    return clean


def _effective_request_origin(request: Request) -> tuple[str, str, str]:
    """Return (scheme, netloc, host) honoring reverse-proxy X-Forwarded-* headers."""
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",", 1)[0].strip()
    fwd_proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",", 1)[0].strip().lower()
    eff_netloc = fwd_host or request.url.netloc or (request.url.hostname or "")
    eff_scheme = fwd_proto if fwd_host else (request.url.scheme or "http").lower()
    eff_host = (urlparse(f"http://{eff_netloc}").hostname or "").lower() if eff_netloc else ""
    return eff_scheme, eff_netloc, eff_host


def _select_redirect_uri(eff_scheme: str, eff_netloc: str, eff_host: str, settings) -> str:
    """Pick the best allowed Google OAuth redirect URI for this request host/port."""
    allowed = settings.google_redirect_uri_list
    if not allowed:
        return settings.google_redirect_uri
    eff_norm = _canonical_netloc(eff_scheme, eff_netloc)
    for uri in allowed:
        p = urlparse(uri)
        if p.scheme.lower() == eff_scheme and _canonical_netloc(p.scheme.lower(), p.netloc) == eff_norm:
            return uri
    # Private IPv4 literal (e.g. 192.168.68.110:3000) -> prefer same-port <ip>.nip.io:<port>.
    if eff_host:
        eff_port = urlparse(f"http://{eff_netloc}").port
        nip_host = f"{eff_host}.nip.io"
        for uri in allowed:
            p = urlparse(uri)
            if (
                p.scheme.lower() == eff_scheme
                and (p.hostname or "").lower() == nip_host
                and (eff_port is None or p.port == eff_port)
            ):
                return uri
    return allowed[0]


def _resolve_callback_redirect_uri(request: Request, eff_scheme: str, eff_netloc: str, settings) -> str:
    """Resolve the exact allow-listed redirect_uri to send in Google token exchange."""
    allowed = settings.google_redirect_uri_list
    raw_cookie = request.cookies.get(OAUTH_REDIRECT_URI_COOKIE)
    if raw_cookie:
        cand = unquote(raw_cookie).strip()
        if cand in allowed:
            return cand
    eff_norm = _canonical_netloc(eff_scheme, eff_netloc)
    for uri in allowed:
        p = urlparse(uri)
        if p.scheme.lower() == eff_scheme and _canonical_netloc(p.scheme.lower(), p.netloc) == eff_norm:
            return uri
    return settings.google_redirect_uri


@router.get("/google")
async def google_login(request: Request, origin: str | None = None):
    settings = get_settings()
    if not settings.google_oauth_ready:
        log.warning("google_login_blocked", reason="oauth_not_configured")
        raise HTTPException(
            503,
            "Google OAuth not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.",
        )
    eff_scheme, eff_netloc, eff_host = _effective_request_origin(request)
    fwd_origin = f"{eff_scheme}://{eff_netloc}" if eff_netloc else None
    web_origin = (
        _allowed_web_origin(origin, settings)
        or _allowed_web_origin(request.headers.get("referer"), settings)
        or _allowed_web_origin(fwd_origin, settings)
    )
    chosen_redirect_uri = _select_redirect_uri(eff_scheme, eff_netloc, eff_host, settings)
    cb = urlparse(chosen_redirect_uri)
    cb_host = (cb.hostname or "").lower()
    if (
        eff_host not in {"", "test", "testserver"}
        and cb_host
        and cb.scheme
        and cb.netloc
        and _canonical_netloc(eff_scheme, eff_netloc) != _canonical_netloc(cb.scheme.lower(), cb.netloc)
    ):
        # Ensure the state cookie is always set on the exact host/origin Google will redirect back to.
        target = f"{cb.scheme}://{cb.netloc}/api/auth/google"
        if web_origin:
            target = f"{target}?origin={quote(web_origin, safe='')}"
        log.info("google_login_canonicalize_host", from_host=eff_netloc, to_host=cb.netloc)
        return RedirectResponse(target)
    log.info("google_login_redirect", callback_host=cb.netloc)
    state = secrets.token_urlsafe(24)
    secure_cookie = chosen_redirect_uri.lower().startswith("https://")
    resp = RedirectResponse(
        auth_svc.google_authorize_url(settings, state=state, redirect_uri=chosen_redirect_uri)
    )
    resp.set_cookie(
        OAUTH_STATE_COOKIE,
        state,
        max_age=_OAUTH_STATE_TTL,
        httponly=True,
        secure=secure_cookie,
        samesite="lax",
        path="/api/auth",
    )
    resp.set_cookie(
        OAUTH_REDIRECT_URI_COOKIE,
        quote(chosen_redirect_uri, safe=""),
        max_age=_OAUTH_STATE_TTL,
        httponly=True,
        secure=secure_cookie,
        samesite="lax",
        path="/api/auth",
    )
    if web_origin:
        resp.set_cookie(
            OAUTH_ORIGIN_COOKIE,
            quote(web_origin, safe=""),
            max_age=_OAUTH_STATE_TTL,
            httponly=True,
            secure=secure_cookie,
            samesite="lax",
            path="/api/auth",
        )
    return resp


@router.get("/google/callback")
async def google_callback(
    request: Request,
    code: str | None = None,
    error: str | None = None,
    state: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    eff_scheme, eff_netloc, _eff_host = _effective_request_origin(request)
    eff_origin = f"{eff_scheme}://{eff_netloc}" if eff_netloc else None
    raw_origin_cookie = request.cookies.get(OAUTH_ORIGIN_COOKIE)
    web = (
        _allowed_web_origin(unquote(raw_origin_cookie) if raw_origin_cookie else None, settings)
        or _allowed_web_origin(eff_origin, settings)
        or (settings.web_origin or "http://127.0.0.1:3000").rstrip("/")
    )
    expected_state = request.cookies.get(OAUTH_STATE_COOKIE) or ""
    callback_redirect_uri = _resolve_callback_redirect_uri(request, eff_scheme, eff_netloc, settings)

    def _redirect(fragment: str) -> RedirectResponse:
        resp = RedirectResponse(f"{web}/auth/callback#{fragment}")
        resp.delete_cookie(OAUTH_STATE_COOKIE, path="/api/auth")
        resp.delete_cookie(OAUTH_ORIGIN_COOKIE, path="/api/auth")
        resp.delete_cookie(OAUTH_REDIRECT_URI_COOKIE, path="/api/auth")
        return resp

    if error:
        log.warning("google_callback_denied", error=error[:120])
        return _redirect(f"error={quote(error[:120])}")
    if not code:
        log.warning("google_callback_denied", error="missing_code")
        return _redirect("error=missing_code")
    if not settings.google_oauth_ready:
        log.warning("google_callback_denied", error="oauth_not_configured")
        return _redirect("error=oauth_not_configured")
    if settings.oauth_state_check and not (
        expected_state
        and state
        and hmac.compare_digest(expected_state.encode("utf-8"), state.encode("utf-8"))
    ):
        # Login CSRF: a callback that this browser did not start must not sign it in.
        log.warning("google_callback_denied", error="state_mismatch", has_cookie=bool(expected_state))
        return _redirect("error=state_mismatch")
    try:
        if callback_redirect_uri == settings.google_redirect_uri:
            info = await auth_svc.exchange_google_code(code, settings)
        else:
            info = await auth_svc.exchange_google_code(code, settings, redirect_uri=callback_redirect_uri)
        user = await auth_svc.upsert_google_user(session, info)
        token = auth_svc.issue_session_jwt(user, settings)
    except auth_svc.AuthError as exc:
        log.warning("google_callback_denied", error=exc.code)
        return _redirect(f"error={quote(exc.code)}")
    except Exception as exc:  # noqa: BLE001
        google_err = None
        resp_obj = getattr(exc, "response", None)
        if resp_obj is not None:
            try:
                body = resp_obj.json()
                if isinstance(body, dict) and body.get("error"):
                    google_err = f"{body.get('error')}: {str(body.get('error_description') or '')[:120]}".strip(": ")
            except Exception:
                pass
        log.exception("google_callback_failed", error=str(exc)[:200], google_error=google_err)
        return _redirect("error=oauth_failed")
    log.info("google_callback_ok", user_id=user.id, email=user.email)
    return _redirect(f"token={quote(token)}")


@router.get("/me", response_model=MeOut)
async def auth_me(auth: AuthContext = Depends(require_auth)):
    settings = get_settings()
    return MeOut(
        id=auth.user_id,
        email=auth.email,
        email_verified=auth.email_verified,
        username=auth.username,
        name=auth.name,
        picture_url=auth.picture_url,
        is_admin=auth.is_admin,
        is_owner=auth.is_owner,
        has_password=auth.has_password,
        google_oauth_ready=settings.google_oauth_ready,
    )


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/register", response_model=RegisterTokenOut)
async def password_register(
    request: Request,
    body: PasswordRegisterIn,
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    _user, token, recovery_codes = await auth_svc.register_password_user(
        session,
        username=body.username,
        password=body.password,
        client_ip=_client_ip(request),
        settings=settings,
    )
    return RegisterTokenOut(token=token, recovery_codes=recovery_codes)


@router.post("/login", response_model=SessionTokenOut)
async def password_login(
    request: Request,
    body: PasswordLoginIn,
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    from app.services import server_account

    # Local install with a server: the account comes from the server (same user id everywhere).
    outcome = await server_account.login_via_server(
        session,
        username=body.username,
        password=body.password,
        settings=settings,
        proxied=bool(request.headers.get(server_account.PROXY_HEADER)),
    )
    if outcome.token:
        return SessionTokenOut(token=outcome.token)
    if outcome.error is not None and outcome.error.status_code == 429:
        raise outcome.error
    try:
        _user, token = await auth_svc.login_password_user(
            session,
            username=body.username,
            password=body.password,
            client_ip=_client_ip(request),
            settings=settings,
        )
    except auth_svc.AuthError:
        # Server refused and there is no matching local account either: report the server's answer.
        if outcome.error is not None:
            raise outcome.error from None
        raise
    return SessionTokenOut(token=token)


@router.post("/password/change", response_model=SessionTokenOut)
async def password_change(
    body: PasswordChangeIn,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    if not auth.user_id:
        raise HTTPException(400, "Admin/dev token cannot change a user password")
    user = await session.get(User, auth.user_id)
    if not user:
        raise HTTPException(404, "User not found")
    token = await auth_svc.change_user_password(
        session,
        user=user,
        current_password=body.current_password,
        new_password=body.new_password,
        settings=get_settings(),
    )
    return SessionTokenOut(token=token)


@router.post("/password/set", response_model=RegisterTokenOut)
async def password_set(
    body: PasswordSetIn,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    """Set login + password for an account without one (Google-only). Session JWT required."""
    if not auth.user_id or not auth.token_key:
        raise HTTPException(403, "A signed-in user session is required to set a password")
    user = await session.get(User, auth.user_id)
    if not user:
        raise HTTPException(404, "User not found")
    token, recovery_codes = await auth_svc.set_initial_password(
        session,
        user=user,
        username=body.username,
        new_password=body.new_password,
        settings=get_settings(),
    )
    return RegisterTokenOut(token=token, recovery_codes=recovery_codes)


@router.post("/recovery/reset", response_model=SessionTokenOut)
async def recovery_reset(
    request: Request,
    body: RecoveryResetIn,
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    _user, token = await auth_svc.reset_password_with_recovery(
        session,
        username=body.username,
        recovery_code=body.recovery_code,
        new_password=body.new_password,
        client_ip=_client_ip(request),
        settings=settings,
    )
    return SessionTokenOut(token=token)


@router.post("/logout")
async def auth_logout(
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    """Revoke only the presented session JWT; the user's other sessions stay valid."""
    if auth.token_key and auth.user_id:
        expires_at = datetime.fromtimestamp(
            auth.token_exp or int(datetime.now(timezone.utc).timestamp()) + 86400,
            tz=timezone.utc,
        )
        await auth_svc.revoke_session_token(
            session,
            token_key=auth.token_key,
            user_id=auth.user_id,
            expires_at=expires_at,
        )
        log.info("session_revoked", user_id=auth.user_id)
    return {"ok": True}


@router.get("/tokens", response_model=list[TokenOut])
async def list_tokens(
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    if not auth.user_id:
        raise HTTPException(400, "Admin/dev token cannot mint personal MCP tokens — sign in with Google")
    rows = await auth_svc.list_api_tokens(session, auth.user_id)
    return [
        TokenOut(
            id=r.id,
            label=r.label,
            token_prefix=r.token_prefix,
            created_at=r.created_at.isoformat() if r.created_at else None,
            last_used_at=r.last_used_at.isoformat() if r.last_used_at else None,
        )
        for r in rows
    ]


@router.post("/tokens", response_model=TokenCreatedOut)
async def create_token(
    body: TokenCreate,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    if not auth.user_id:
        raise HTTPException(400, "Sign in with Google to create a personal MCP token")
    row, raw = await auth_svc.create_api_token(session, auth.user_id, label=body.label)
    log.info("pat_created", user_id=auth.user_id, token_id=row.id, label=row.label)
    return TokenCreatedOut(
        id=row.id,
        label=row.label,
        token_prefix=row.token_prefix,
        created_at=row.created_at.isoformat() if row.created_at else None,
        last_used_at=None,
        token=raw,
    )


class McpKeyOut(BaseModel):
    token: str
    # Server MCP URL when the key was minted there; None = this instance's own /mcp.
    mcp_url: str | None = None
    minted_on: str


@router.post("/mcp-key", response_model=McpKeyOut)
async def mint_mcp_key(
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    """One click: a fresh MCP key valid where claude.ai connects (the server)."""
    if not auth.user_id:
        raise HTTPException(400, "Sign in to create an MCP key")
    from app.services import server_account
    from app.services import sync as sync_svc

    settings = get_settings()
    sess = sync_svc.load_remote_session()
    if sess and not settings.is_production:
        raw = await server_account.mint_server_mcp_key(sess)
        log.info("mcp_key_minted", user_id=auth.user_id, where="server")
        return McpKeyOut(token=raw, mcp_url=f"{sess['server']}/mcp", minted_on="server")
    row, raw = await auth_svc.create_api_token(session, auth.user_id, label=server_account.MCP_KEY_LABEL)
    log.info("mcp_key_minted", user_id=auth.user_id, token_id=row.id, where="local")
    return McpKeyOut(token=raw, minted_on="local")


@router.delete("/tokens/{token_id}")
async def delete_token(
    token_id: str,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    if not auth.user_id:
        raise HTTPException(400, "Sign in with Google")
    ok = await auth_svc.revoke_api_token(session, auth.user_id, token_id)
    if not ok:
        raise HTTPException(404, "Token not found")
    log.info("pat_revoked", user_id=auth.user_id, token_id=token_id)
    return {"ok": True}


_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def _is_loopback_or_rfc1918(raw_ip: str | None) -> bool:
    clean = (raw_ip or "").strip()
    if not clean:
        return False
    if clean.lower() in {"localhost", "testclient"}:
        return True
    # Strip optional IPv6 zone id or bracketed port
    if clean.startswith("[") and "]" in clean:
        clean = clean[1 : clean.index("]")]
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return True
    if isinstance(addr, ipaddress.IPv4Address):
        return any(addr in net for net in _RFC1918_NETWORKS)
    return False


def _is_loopback(raw_ip: str | None) -> bool:
    clean = (raw_ip or "").strip()
    if clean.lower() in {"localhost", "testclient"}:
        return True
    if clean.startswith("[") and "]" in clean:
        clean = clean[1 : clean.index("]")]
    try:
        addr = ipaddress.ip_address(clean.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_loopback


def _dev_auto_login_active(request: Request, settings) -> bool:
    """Passwordless owner login for local dev.

    By default only for this machine: loopback, or the PC's own LAN address (the browser on
    the same PC opening the LAN URL). Other devices on the Wi-Fi need DEV_AUTO_LOGIN_LAN=true,
    otherwise anyone on the network would get the owner's account.
    """
    if not bool(getattr(settings, "dev_auto_login_owner", False)):
        return False
    env_name = (getattr(settings, "app_env", "") or "").strip().lower()
    if env_name in {"production", "prod"}:
        return False
    allow_lan = bool(getattr(settings, "dev_auto_login_lan", False))
    server = request.scope.get("server") or ("", 0)
    own_ip = str(server[0] or "")

    def allowed(ip: str) -> bool:
        if allow_lan:
            return _is_loopback_or_rfc1918(ip)
        return _is_loopback(ip) or (bool(own_ip) and ip == own_ip and _is_loopback_or_rfc1918(ip))

    peer = request.client.host if request.client else ""
    if not allowed(peer):
        return False
    xff = (request.headers.get("x-forwarded-for") or "").strip()
    if xff:
        hops = [part.strip() for part in xff.split(",") if part.strip()]
        if not hops or not all(allowed(hop) for hop in hops):
            return False
    x_real_ip = (request.headers.get("x-real-ip") or "").strip()
    if x_real_ip and not allowed(x_real_ip):
        return False
    return True


@router.post("/dev-login", response_model=SessionTokenOut)
async def dev_auto_login(
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    settings = get_settings()
    if not _dev_auto_login_active(request, settings):
        raise HTTPException(status_code=404, detail="Not Found")
    owner = (
        await session.execute(select(User).where(User.is_owner.is_(True)).limit(1))
    ).scalars().first()
    if not owner:
        raise HTTPException(status_code=404, detail="Owner user not found")
    token = auth_svc.issue_session_jwt(owner, settings)
    log.warning("dev_auto_login_issued", user_id=owner.id)
    return SessionTokenOut(token=token)


@router.get("/status")
async def auth_status(request: Request):
    settings = get_settings()
    return {
        "google_oauth_ready": settings.google_oauth_ready,
        "password_enabled": settings.password_auth_enabled,
        "registration_open": settings.registration_open,
        "web_origin": settings.web_origin,
        "dev_auto_login": _dev_auto_login_active(request, settings),
    }
