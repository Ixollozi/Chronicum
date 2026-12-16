"""Settings -> IDE: on/off switch and "Sync now" for this computer's Claude skills and rules."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import AuthContext, require_auth
from app.db import get_session
from app.services import claude_sync

router = APIRouter(prefix="/api/claude-sync", tags=["claude-sync"])


class ClaudeSyncPatch(BaseModel):
    enabled: bool


def _require_local_owner(auth: AuthContext) -> None:
    # A device feature: it reads and writes the Claude folder of the person running Chronicum here,
    # so only that person (the account this device is signed in with, or the owner/admin) may use it.
    from app.services.sync import session_user_id

    sess_uid = session_user_id()
    if auth.is_admin or auth.is_owner or (auth.user_id and sess_uid and auth.user_id == sess_uid):
        return
    raise HTTPException(status_code=403, detail="Only the owner of this Chronicum can sync Claude skills here")


@router.get("")
async def get_claude_sync(auth: AuthContext = Depends(require_auth), session: AsyncSession = Depends(get_session)):
    _require_local_owner(auth)
    return {"enabled": await claude_sync.is_enabled(session), **claude_sync.status_snapshot()}


@router.patch("")
async def patch_claude_sync(
    body: ClaudeSyncPatch,
    auth: AuthContext = Depends(require_auth),
    session: AsyncSession = Depends(get_session),
):
    _require_local_owner(auth)
    ok, why = claude_sync.availability()
    if body.enabled and not ok:
        raise HTTPException(
            status_code=409,
            detail="Сначала войдите в Chronicum через аккаунт сервера" if why == "not_signed_in" else "Недоступно на сервере",
        )
    await claude_sync.set_enabled(session, body.enabled)
    if body.enabled:
        try:
            await claude_sync.run_once("enabled")
        except RuntimeError:
            pass  # error is shown in the status
    return {"enabled": body.enabled, **claude_sync.status_snapshot()}


@router.post("/run")
async def run_claude_sync(auth: AuthContext = Depends(require_auth), session: AsyncSession = Depends(get_session)):
    _require_local_owner(auth)
    try:
        snap = await claude_sync.run_once("manual")
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"enabled": await claude_sync.is_enabled(session), **snap}
