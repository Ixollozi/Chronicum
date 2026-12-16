"""OAuth 2.1 authorization server for the Chronicum MCP endpoint.

One link (``https://<host>/mcp``) is enough for any MCP client (claude.ai, ChatGPT, Gemini,
Cursor, VS Code, Claude Code): the client discovers this server through protected-resource
metadata, registers itself (Dynamic Client Registration or a Client ID Metadata Document),
sends the user to the Chronicum consent page and exchanges the code (PKCE S256) for a token.

The access token is an ordinary Chronicum personal API token labelled ``MCP: <client>``,
so it shows up in Settings and can be revoked there like any other key.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_setup import get_logger
from app.models import OAuthClient, OAuthCode, User
from app.net_safety import UnsafeURLError, guarded_async_client_kwargs, validate_public_http_url

log = get_logger(__name__)

SCOPE = "chronicum"
CODE_TTL = timedelta(minutes=5)
CIMD_REFRESH = timedelta(hours=24)
TOKEN_LABEL_PREFIX = "MCP: "
_MAX_REDIRECT_URIS = 10
_MAX_URI_LEN = 2000
_MAX_CIMD_BYTES = 64 * 1024
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "[::1]", "::1"}
_FORBIDDEN_SCHEMES = {"javascript", "data", "file", "vbscript", "about", "blob", "ftp", "ws", "wss"}


class OAuthError(Exception):
    """An OAuth protocol error (RFC 6749 §5.2 / RFC 7591 §3.2.2)."""

    def __init__(self, error: str, description: str, status_code: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code

    def payload(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


# --------------------------------------------------------------------------- URLs and metadata


def public_base(headers: dict[str, str], scheme: str, host: str | None) -> str:
    """Origin the client used (``X-Forwarded-*`` from nginx/Next, else the raw request)."""
    proto = (headers.get("x-forwarded-proto") or scheme or "http").split(",")[0].strip().lower()
    fwd_host = (headers.get("x-forwarded-host") or "").split(",")[0].strip()
    netloc = fwd_host or (headers.get("host") or host or "127.0.0.1").strip()
    if proto not in {"http", "https"}:
        proto = "http"
    return f"{proto}://{netloc}".rstrip("/")


def resource_url(base: str) -> str:
    return f"{base}/mcp"


def resource_metadata_url(base: str) -> str:
    return f"{base}/.well-known/oauth-protected-resource/mcp"


def protected_resource_metadata(base: str) -> dict[str, Any]:
    return {
        "resource": resource_url(base),
        "authorization_servers": [base],
        "scopes_supported": [SCOPE],
        "bearer_methods_supported": ["header"],
        "resource_name": "Chronicum",
    }


def consent_origin(base: str, web_origin: str | None) -> str:
    """Where the consent page (web app) lives. Same host as the API behind nginx in production;
    on a local install the API (:8010) and the web app (:3000) are different origins."""
    web = (web_origin or "").strip().rstrip("/")
    if web.startswith(("http://", "https://")):
        return web
    return base


def authorization_server_metadata(base: str, web_origin: str | None = None) -> dict[str, Any]:
    return {
        "issuer": base,
        # Consent page lives in the web app (login + "Allow"), the API does the protocol.
        "authorization_endpoint": f"{consent_origin(base, web_origin)}/oauth/authorize",
        "token_endpoint": f"{base}/api/oauth/token",
        "registration_endpoint": f"{base}/api/oauth/register",
        "scopes_supported": [SCOPE],
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "client_id_metadata_document_supported": True,
    }


# --------------------------------------------------------------------------- redirect URIs


def _is_loopback_http(parsed) -> bool:
    return parsed.scheme == "http" and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS


def validate_redirect_uri(uri: str) -> str:
    """https, http on loopback (native apps) or a private-use scheme like ``cursor://``."""
    raw = (uri or "").strip()
    if not raw or len(raw) > _MAX_URI_LEN:
        raise OAuthError("invalid_redirect_uri", "redirect_uri is empty or too long")
    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if parsed.fragment:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must not contain a fragment")
    if scheme == "https":
        if not parsed.hostname:
            raise OAuthError("invalid_redirect_uri", "redirect_uri has no host")
        return raw
    if scheme == "http":
        if _is_loopback_http(parsed):
            return raw
        raise OAuthError("invalid_redirect_uri", "http redirect_uri is allowed only on localhost")
    if not scheme or scheme in _FORBIDDEN_SCHEMES or len(scheme) < 2:
        raise OAuthError("invalid_redirect_uri", f"redirect_uri scheme '{scheme or '-'}' is not allowed")
    return raw


def redirect_uri_matches(registered: list[str], requested: str) -> bool:
    """Exact match; loopback http URIs may use any port (RFC 8252 §7.3)."""
    req = (requested or "").strip()
    if req in registered:
        return True
    rp = urlparse(req)
    if not _is_loopback_http(rp):
        return False
    for uri in registered:
        p = urlparse(uri)
        if (
            _is_loopback_http(p)
            and (p.hostname or "").lower() == (rp.hostname or "").lower()
            and p.path == rp.path
            and p.query == rp.query
        ):
            return True
    return False


# --------------------------------------------------------------------------- clients


def _clean_name(raw: Any, fallback: str = "MCP client") -> str:
    name = " ".join(str(raw or "").split())[:120]
    return name or fallback


async def register_client(session: AsyncSession, payload: dict[str, Any]) -> dict[str, Any]:
    """RFC 7591 dynamic registration. Public client: PKCE replaces the client secret."""
    uris = payload.get("redirect_uris")
    if not isinstance(uris, list) or not uris:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty list")
    if len(uris) > _MAX_REDIRECT_URIS:
        raise OAuthError("invalid_redirect_uri", "too many redirect_uris")
    clean = [validate_redirect_uri(str(u)) for u in uris]
    grants = payload.get("grant_types") or ["authorization_code"]
    if "authorization_code" not in grants:
        raise OAuthError("invalid_client_metadata", "grant_types must include authorization_code")

    client_id = "chr_client_" + secrets.token_urlsafe(18)
    row = OAuthClient(
        client_id=client_id,
        client_name=_clean_name(payload.get("client_name")),
        redirect_uris=clean,
        kind="dcr",
    )
    session.add(row)
    await session.commit()
    log.info("oauth_client_registered", client_id=client_id, client_name=row.client_name)
    return {
        "client_id": client_id,
        "client_id_issued_at": int(datetime.now(timezone.utc).timestamp()),
        "client_name": row.client_name,
        "redirect_uris": clean,
        "grant_types": ["authorization_code"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": SCOPE,
    }


async def _fetch_client_metadata_document(client_id: str) -> dict[str, Any]:
    """Client ID Metadata Document: the client_id is an https URL serving its own metadata."""
    try:
        await validate_public_http_url(client_id)
    except UnsafeURLError as exc:
        raise OAuthError("invalid_client", f"client_id URL is not allowed: {exc}") from exc
    try:
        async with httpx.AsyncClient(
            **guarded_async_client_kwargs(timeout=8.0, follow_redirects=False)
        ) as http:
            resp = await http.get(client_id, headers={"Accept": "application/json"})
    except (httpx.HTTPError, UnsafeURLError) as exc:
        raise OAuthError("invalid_client", f"could not fetch client metadata: {type(exc).__name__}") from exc
    if resp.status_code != 200 or len(resp.content) > _MAX_CIMD_BYTES:
        raise OAuthError("invalid_client", f"client metadata document returned {resp.status_code}")
    try:
        doc = json.loads(resp.content)
    except ValueError as exc:
        raise OAuthError("invalid_client", "client metadata document is not JSON") from exc
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise OAuthError("invalid_client", "client metadata client_id does not match its URL")
    return doc


async def resolve_client(session: AsyncSession, client_id: str) -> OAuthClient:
    cid = (client_id or "").strip()
    if not cid or len(cid) > 512:
        raise OAuthError("invalid_client", "unknown client_id", 401)
    row = await session.get(OAuthClient, cid)
    if not cid.startswith("https://"):
        if row is None:
            raise OAuthError("invalid_client", "unknown client_id", 401)
        return row

    now = datetime.now(timezone.utc)
    if row is not None and row.updated_at is not None:
        updated = row.updated_at if row.updated_at.tzinfo else row.updated_at.replace(tzinfo=timezone.utc)
        if now - updated < CIMD_REFRESH:
            return row
    doc = await _fetch_client_metadata_document(cid)
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or len(uris) > _MAX_REDIRECT_URIS:
        raise OAuthError("invalid_client", "client metadata has no valid redirect_uris")
    clean = [validate_redirect_uri(str(u)) for u in uris]
    if row is None:
        row = OAuthClient(client_id=cid, kind="cimd")
        session.add(row)
    row.client_name = _clean_name(doc.get("client_name"), fallback=urlparse(cid).hostname or "MCP client")
    row.redirect_uris = clean
    row.updated_at = now
    await session.commit()
    return row


# --------------------------------------------------------------------------- authorization codes


@dataclass(frozen=True)
class AuthorizeRequest:
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    state: str | None = None
    resource: str | None = None
    scope: str | None = None
    response_type: str = "code"


async def check_authorize_request(session: AsyncSession, req: AuthorizeRequest) -> OAuthClient:
    """Validate client + redirect first: errors here must NOT redirect (open-redirect guard)."""
    client = await resolve_client(session, req.client_id)
    if not redirect_uri_matches(list(client.redirect_uris or []), req.redirect_uri):
        raise OAuthError("invalid_request", "redirect_uri is not registered for this client")
    return client


def redirect_error_params(req: AuthorizeRequest) -> OAuthError | None:
    """Errors that are reported back to the client through its redirect_uri."""
    if req.response_type != "code":
        return OAuthError("unsupported_response_type", "only response_type=code is supported")
    if req.code_challenge_method != "S256" or not req.code_challenge:
        return OAuthError("invalid_request", "PKCE with code_challenge_method=S256 is required")
    if not (43 <= len(req.code_challenge) <= 128):
        return OAuthError("invalid_request", "code_challenge has an invalid length")
    return None


def build_redirect(redirect_uri: str, params: dict[str, str | None]) -> str:
    clean = {k: v for k, v in params.items() if v is not None}
    sep = "&" if urlparse(redirect_uri).query else "?"
    return f"{redirect_uri}{sep}{urlencode(clean)}"


def _hash(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def issue_code(session: AsyncSession, req: AuthorizeRequest, user_id: str) -> str:
    raw = secrets.token_urlsafe(32)
    now = datetime.now(timezone.utc)
    await session.execute(delete(OAuthCode).where(OAuthCode.expires_at < now - timedelta(hours=1)))
    session.add(
        OAuthCode(
            code_hash=_hash(raw),
            client_id=req.client_id,
            user_id=user_id,
            redirect_uri=req.redirect_uri,
            code_challenge=req.code_challenge,
            resource=(req.resource or None),
            scope=(req.scope or SCOPE)[:200],
            expires_at=now + CODE_TTL,
        )
    )
    await session.commit()
    return raw


def _pkce_ok(verifier: str, challenge: str) -> bool:
    if not (43 <= len(verifier or "") <= 128):
        return False
    digest = hashlib.sha256(verifier.encode("ascii", errors="ignore")).digest()
    expected = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
    return secrets.compare_digest(expected, challenge)


def _resource_ok(resource: str | None, base: str) -> bool:
    if not resource:
        return True
    want = resource_url(base).rstrip("/")
    got = resource.strip().rstrip("/")
    if got == want:
        return True
    # Behind a proxy the scheme/host the client saw may differ from what we reconstruct:
    # accept any URL whose path is the MCP endpoint of this server.
    return urlparse(got).path.rstrip("/") == "/mcp"


async def exchange_code(
    session: AsyncSession,
    *,
    client_id: str,
    code: str,
    redirect_uri: str,
    code_verifier: str,
    resource: str | None,
    base: str,
) -> dict[str, Any]:
    from app.services.auth import create_api_token

    if not code or not code_verifier:
        raise OAuthError("invalid_request", "code and code_verifier are required")
    row = await session.get(OAuthCode, _hash(code))
    now = datetime.now(timezone.utc)
    if row is None:
        raise OAuthError("invalid_grant", "authorization code is invalid")
    expires = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if row.used_at is not None or expires < now:
        raise OAuthError("invalid_grant", "authorization code is expired or already used")
    if row.client_id != (client_id or "").strip():
        raise OAuthError("invalid_grant", "authorization code was issued to another client")
    if row.redirect_uri != (redirect_uri or "").strip():
        raise OAuthError("invalid_grant", "redirect_uri does not match the authorization request")
    if not _pkce_ok(code_verifier, row.code_challenge):
        raise OAuthError("invalid_grant", "PKCE verification failed")
    if not _resource_ok(resource or row.resource, base):
        raise OAuthError("invalid_target", "resource is not this MCP server")
    user = await session.get(User, row.user_id)
    if user is None:
        raise OAuthError("invalid_grant", "user no longer exists")

    row.used_at = now
    await session.commit()

    client = await session.get(OAuthClient, row.client_id)
    label = (TOKEN_LABEL_PREFIX + _clean_name(client.client_name if client else None))[:120]
    _tok, raw = await create_api_token(session, user.id, label=label)
    log.info("oauth_token_issued", client_id=row.client_id, user_id=user.id)
    return {"access_token": raw, "token_type": "Bearer", "scope": row.scope or SCOPE}


async def client_for_display(session: AsyncSession, client_id: str) -> OAuthClient | None:
    try:
        return await resolve_client(session, client_id)
    except OAuthError:
        return None
