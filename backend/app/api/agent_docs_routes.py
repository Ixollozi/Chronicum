"""Skills and rules API. On a device signed in to the Chronicum server the calls go to the server,
so every device and AI client reads and writes the same cloud copy."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthContext, require_auth
from app.config import get_settings
from app.db import get_session
from app.logging_setup import get_logger
from app.services import agent_docs as svc
from app.services.ownership import resolve_stamp_user_id

log = get_logger(__name__)

router = APIRouter(prefix="/api/agent-docs", tags=["agent-docs"])


class AgentDocIn(BaseModel):
    content: str = Field(max_length=svc.MAX_TOTAL_BYTES)
    files: dict[str, str] | None = None
    base_hash: str | None = Field(default=None, max_length=64)
    source: str | None = Field(default=None, max_length=120)


def _owner(auth: AuthContext) -> str:
    uid = resolve_stamp_user_id(auth)
    if not uid:
        raise HTTPException(status_code=403, detail="Sign in with a Chronicum account to use skills and rules")
    return uid


def _forward_target(auth: AuthContext) -> tuple[str, dict[str, str]] | None:
    """Server URL + headers when this local device should use the cloud copy instead of its own DB."""
    if get_settings().is_production:
        return None
    from app.services.sync import _remote_base, _remote_headers, load_remote_session

    sess = load_remote_session()
    if not sess:
        return None
    if not (auth.is_admin or (auth.user_id and auth.user_id == sess.get("user_id"))):
        return None
    return _remote_base(), _remote_headers()


async def _forward(request: Request, target: tuple[str, dict[str, str]]) -> JSONResponse:
    base, headers = target
    url = f"{base}{request.url.path}"
    body = await request.body()
    try:
        async with httpx.AsyncClient(timeout=30.0) as http:
            resp = await http.request(
                request.method, url, params=dict(request.query_params), content=body or None, headers=headers
            )
    except httpx.HTTPError as exc:
        log.warning("agent_docs_forward_failed", error=type(exc).__name__)
        raise HTTPException(status_code=502, detail="Сервер Chronicum недоступен, скиллы и правила не загружены")
    if resp.status_code == 401:
        from app.services.sync import _drop_expired_session

        _drop_expired_session(401)
        raise HTTPException(status_code=409, detail="Вход на сервер истёк: войдите в Chronicum снова")
    try:
        data: Any = resp.json()
    except ValueError:
        data = {"detail": resp.text[:300]}
    if isinstance(data, dict) and request.method == "GET" and request.url.path.rstrip("/") == "/api/agent-docs":
        data["source"] = "server"
    return JSONResponse(data, status_code=resp.status_code)


def _raise(exc: svc.AgentDocError) -> None:
    detail: Any = str(exc)
    if exc.current is not None:
        detail = {"message": str(exc), "current": exc.current}
    raise HTTPException(status_code=exc.status_code, detail=detail)


def _parse_since(since: str | None) -> datetime | None:
    if not since:
        return None
    try:
        dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="since must be an ISO-8601 time")
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@router.get("")
async def list_agent_docs(
    request: Request,
    kind: str | None = Query(default=None),
    since: str | None = Query(default=None),
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    target = _forward_target(auth)
    if target:
        return await _forward(request, target)
    try:
        k = svc.validate_kind(kind) if kind else None
    except svc.AgentDocError as exc:
        _raise(exc)
    rows = await svc.list_docs(session, _owner(auth), kind=k, since=_parse_since(since))
    return {
        "items": [svc.summary(r) for r in rows],
        "server_time": datetime.now(timezone.utc).isoformat(),
        "source": "local",
    }


@router.get("/rules/bundle")
async def rules_bundle(
    request: Request,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    target = _forward_target(auth)
    if target:
        return await _forward(request, target)
    rows = await svc.list_docs(session, _owner(auth), kind="rule")
    return {"count": len(rows), "names": [r.name for r in rows], "text": svc.rules_bundle(rows)}


@router.get("/{kind}/{name}")
async def get_agent_doc(
    kind: str,
    name: str,
    request: Request,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    target = _forward_target(auth)
    if target:
        return await _forward(request, target)
    try:
        row = await svc.get_doc(session, _owner(auth), svc.validate_kind(kind), svc.validate_name(name))
    except svc.AgentDocError as exc:
        _raise(exc)
    if row is None or row.deleted_at is not None:
        raise HTTPException(status_code=404, detail=f"{kind} '{name}' not found")
    return svc.full(row)


@router.put("/{kind}/{name}")
async def put_agent_doc(
    kind: str,
    name: str,
    body: AgentDocIn,
    request: Request,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    target = _forward_target(auth)
    if target:
        return await _forward(request, target)
    try:
        row, changed = await svc.save_doc(
            session,
            _owner(auth),
            kind=kind,
            name=name,
            content=body.content,
            files=body.files,
            base_hash=body.base_hash,
            source=body.source,
        )
    except svc.AgentDocError as exc:
        _raise(exc)
    log.info("agent_doc_saved", kind=row.kind, name=row.name, version=row.version, changed=changed)
    return {**svc.summary(row), "changed": changed}


@router.delete("/{kind}/{name}")
async def delete_agent_doc(
    kind: str,
    name: str,
    request: Request,
    source: str | None = Query(default=None, max_length=120),
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    target = _forward_target(auth)
    if target:
        return await _forward(request, target)
    try:
        ok = await svc.delete_doc(session, _owner(auth), kind, name, source=source)
    except svc.AgentDocError as exc:
        _raise(exc)
    if not ok:
        raise HTTPException(status_code=404, detail=f"{kind} '{name}' not found")
    return {"ok": True}
