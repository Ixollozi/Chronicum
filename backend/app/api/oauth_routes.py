"""OAuth endpoints for MCP clients: discovery metadata, registration, consent, token."""

from __future__ import annotations

import base64
from typing import Any
from urllib.parse import unquote, urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthContext, require_auth
from app.config import get_settings
from app.db import get_session
from app.logging_setup import get_logger
from app.services import oauth as oauth_svc
from app.services.oauth import AuthorizeRequest, OAuthError

log = get_logger(__name__)

router = APIRouter(tags=["oauth"])

_NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
_CORS = {"Access-Control-Allow-Origin": "*"}


def _base(request: Request) -> str:
    headers = {k.lower(): v for k, v in request.headers.items()}
    return oauth_svc.public_base(headers, request.url.scheme, request.url.netloc)


def _error(exc: OAuthError) -> JSONResponse:
    return JSONResponse(exc.payload(), status_code=exc.status_code, headers={**_NO_STORE, **_CORS})


# --------------------------------------------------------------------------- discovery (public)


@router.get("/.well-known/oauth-protected-resource")
@router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource(request: Request) -> JSONResponse:
    return JSONResponse(oauth_svc.protected_resource_metadata(_base(request)), headers=_CORS)


@router.get("/.well-known/oauth-authorization-server")
@router.get("/.well-known/oauth-authorization-server/mcp")
@router.get("/.well-known/openid-configuration")
async def authorization_server(request: Request) -> JSONResponse:
    meta = oauth_svc.authorization_server_metadata(_base(request), _web_origin(request))
    return JSONResponse(meta, headers=_CORS)


def _web_origin(request: Request) -> str | None:
    """Configured web app origin, unless the request already came through the public site."""
    base = _base(request)
    web = (get_settings().web_origin or "").strip().rstrip("/")
    loopback = {"127.0.0.1", "localhost"}
    web_is_local = urlparse(web).hostname in loopback
    request_is_local = urlparse(base).hostname in loopback
    if not web or (web_is_local and not request_is_local):
        return base  # public host (e.g. via nginx): the consent page is on the same origin
    return web


@router.get("/oauth/authorize")
async def authorize_page_redirect(request: Request) -> RedirectResponse:
    """Client opened the consent URL on the API origin: send it to the web app page."""
    target = oauth_svc.consent_origin(_base(request), _web_origin(request))
    if urlparse(target).netloc == urlparse(_base(request)).netloc:
        return RedirectResponse("/", status_code=302)  # same origin and no page here: avoid a loop
    query = request.url.query
    return RedirectResponse(f"{target}/oauth/authorize" + (f"?{query}" if query else ""), status_code=302)


# --------------------------------------------------------------------------- registration


@router.post("/api/oauth/register")
async def register(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    try:
        payload = await request.json()
    except Exception:
        return _error(OAuthError("invalid_client_metadata", "body must be JSON"))
    if not isinstance(payload, dict):
        return _error(OAuthError("invalid_client_metadata", "body must be a JSON object"))
    try:
        data = await oauth_svc.register_client(session, payload)
    except OAuthError as exc:
        return _error(exc)
    return JSONResponse(data, status_code=201, headers={**_NO_STORE, **_CORS})


# --------------------------------------------------------------------------- consent (web page → API)


class AuthorizeIn(BaseModel):
    client_id: str = Field(max_length=512)
    redirect_uri: str = Field(max_length=2000)
    response_type: str = "code"
    code_challenge: str = Field(default="", max_length=256)
    code_challenge_method: str = ""
    state: str | None = Field(default=None, max_length=2000)
    resource: str | None = Field(default=None, max_length=2000)
    scope: str | None = Field(default=None, max_length=200)
    approve: bool = True

    def to_request(self) -> AuthorizeRequest:
        return AuthorizeRequest(
            client_id=self.client_id.strip(),
            redirect_uri=self.redirect_uri.strip(),
            code_challenge=self.code_challenge.strip(),
            code_challenge_method=self.code_challenge_method.strip(),
            state=self.state,
            resource=(self.resource or None),
            scope=(self.scope or None),
            response_type=self.response_type.strip(),
        )


@router.post("/api/oauth/authorize/check")
async def authorize_check(body: AuthorizeIn, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """What the consent page shows: client name and where it will return. No login needed."""
    req = body.to_request()
    try:
        client = await oauth_svc.check_authorize_request(session, req)
    except OAuthError as exc:
        return _error(exc)
    problem = oauth_svc.redirect_error_params(req)
    return JSONResponse(
        {
            "client_name": client.client_name,
            "redirect_host": _host_of(req.redirect_uri),
            "error": problem.payload() if problem else None,
        },
        headers=_NO_STORE,
    )


def _host_of(uri: str) -> str:
    p = urlparse(uri)
    return p.hostname or f"{p.scheme}://"


@router.post("/api/oauth/authorize")
async def authorize(
    body: AuthorizeIn,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """The signed-in user allows (or denies) the client. Returns the URL to send the browser to."""
    if not auth.user_id:
        return _error(OAuthError("access_denied", "sign in with your Chronicum account", 403))
    req = body.to_request()
    try:
        await oauth_svc.check_authorize_request(session, req)
    except OAuthError as exc:
        return _error(exc)

    problem = oauth_svc.redirect_error_params(req)
    if problem is not None:
        url = oauth_svc.build_redirect(
            req.redirect_uri,
            {"error": problem.error, "error_description": problem.description, "state": req.state},
        )
        return JSONResponse({"redirect_to": url}, headers=_NO_STORE)
    if not body.approve:
        url = oauth_svc.build_redirect(
            req.redirect_uri,
            {"error": "access_denied", "error_description": "The user denied access", "state": req.state},
        )
        return JSONResponse({"redirect_to": url}, headers=_NO_STORE)

    code = await oauth_svc.issue_code(session, req, auth.user_id)
    log.info("oauth_code_issued", client_id=req.client_id, user_id=auth.user_id)
    url = oauth_svc.build_redirect(req.redirect_uri, {"code": code, "state": req.state})
    return JSONResponse({"redirect_to": url}, headers=_NO_STORE)


# --------------------------------------------------------------------------- token


def _basic_client_id(request: Request) -> str | None:
    header = request.headers.get("authorization") or ""
    if not header.lower().startswith("basic "):
        return None
    try:
        decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
    except Exception:
        return None
    return unquote(decoded.split(":", 1)[0]) or None


@router.post("/api/oauth/token")
async def token(request: Request, session: AsyncSession = Depends(get_session)) -> JSONResponse:
    try:
        form: dict[str, Any] = dict(await request.form())
    except Exception:
        return _error(OAuthError("invalid_request", "body must be application/x-www-form-urlencoded"))
    grant_type = str(form.get("grant_type") or "")
    if grant_type != "authorization_code":
        return _error(OAuthError("unsupported_grant_type", "only authorization_code is supported"))
    client_id = str(form.get("client_id") or "") or (_basic_client_id(request) or "")
    try:
        data = await oauth_svc.exchange_code(
            session,
            client_id=client_id,
            code=str(form.get("code") or ""),
            redirect_uri=str(form.get("redirect_uri") or ""),
            code_verifier=str(form.get("code_verifier") or ""),
            resource=(str(form.get("resource")) if form.get("resource") else None),
            base=_base(request),
        )
    except OAuthError as exc:
        return _error(exc)
    return JSONResponse(data, headers={**_NO_STORE, **_CORS})
