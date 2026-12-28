"""HTTP API for bidirectional Chronicum sync."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthContext, require_auth
from app.db import get_session
from app.services import sync as sync_svc

router = APIRouter(prefix="/api/sync", tags=["sync"])


class SyncPushBody(BaseModel):
    device_id: str | None = None
    materials: list[dict] = Field(default_factory=list)
    clients: list[dict] = Field(default_factory=list)
    tombstones: list[dict] = Field(default_factory=list)
    # All material ids the device has: tells real twin cards from the same card under two ids.
    peer_ids: list[str] = Field(default_factory=list)


class SyncFetchBody(BaseModel):
    materials: list[str] = Field(default_factory=list, max_length=200)
    clients: list[str] = Field(default_factory=list, max_length=200)


@router.get("/status")
async def sync_status(
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    _ = auth
    return await sync_svc.sync_status(session)


@router.get("/manifest")
async def sync_manifest(
    known: str | None = Query(default=None, max_length=64),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    manifest = await sync_svc.build_manifest(session, auth)
    if known and known == manifest["digest"]:
        return {"unchanged": True, "digest": known}
    return manifest


@router.post("/fetch")
async def sync_fetch(
    body: SyncFetchBody,
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    return await sync_svc.collect_by_ids(session, auth, materials=body.materials, clients=body.clients)


@router.get("/pull")
async def sync_pull(
    since: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    return await sync_svc.collect_changes_since(session, auth, since=since, limit=limit)


@router.post("/push")
async def sync_push(
    body: SyncPushBody,
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    result = await sync_svc.apply_remote_batch(
        session,
        auth,
        {
            "materials": body.materials,
            "clients": body.clients,
            "tombstones": body.tombstones,
        },
        prefer_incoming_on_tie=True,
        peer_ids=set(body.peer_ids),
    )
    return {"ok": True, "device_id": body.device_id, **result}


@router.post("/run")
async def sync_run(
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    # Share lock with background auto-sync so tray + loop never overlap.
    if sync_svc.sync_busy():
        raise HTTPException(status_code=409, detail="sync already running")
    try:
        async with sync_svc.sync_lock():
            return await sync_svc.run_sync(session, auth)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"sync failed: {e}") from e


@router.get("/files/{material_id}")
async def sync_get_file(
    material_id: str,
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
):
    try:
        data, name = await sync_svc.read_material_bytes(session, material_id, auth)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return Response(
        content=data,
        media_type="application/octet-stream",
        headers={"X-Filename": name, "Content-Disposition": f'attachment; filename="{name}"'},
    )


@router.put("/files/{material_id}")
async def sync_put_file(
    material_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    auth: AuthContext = Depends(require_auth),
    x_filename: str | None = Header(default=None, alias="X-Filename"),
):
    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="empty body")
    try:
        m = await sync_svc.write_material_bytes(
            session, material_id, auth, data, filename=x_filename
        )
        # Without this the file lands on disk but the card never learns about it.
        await session.commit()
    except Exception as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    return {"ok": True, "id": m.id, "content_hash": m.content_hash, "has_file": True}
