"""Per-user row scoping for materials / clients."""

from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy.sql import ColumnElement

from app.api.deps import AuthContext, scope_user_id
from app.config import get_settings
from app.models import Client, Material


def owner_filter(column: ColumnElement, auth: AuthContext):
    """Admin sees all (incl. orphans). Users see only their rows. None = no extra WHERE."""
    if auth.is_admin:
        return None
    if auth.user_id:
        return column == auth.user_id
    from sqlalchemy import false

    return false()


def resolve_stamp_user_id(
    auth: AuthContext | None,
    *,
    existing: str | None = None,
    incoming: str | None = None,
) -> str | None:
    """Owner id to stamp on create/apply.

    Non-admin: always the authenticated user.
    Admin/auto-sync: never erase an existing owner; prefer payload user_id;
    fall back to CHRONICUM_DEFAULT_OWNER_USER_ID / auth.user_id.
    """
    scoped = scope_user_id(auth)
    if scoped:
        return scoped
    for candidate in (existing, incoming):
        uid = (str(candidate).strip() if candidate is not None else "") or None
        if uid:
            return uid
    # Signed in through the server: that account owns local creates (env default is legacy).
    from app.services.sync import session_user_id

    default = session_user_id() or (get_settings().chronicum_default_owner_user_id or "").strip() or None
    if default:
        return default
    if auth is not None and auth.user_id:
        return str(auth.user_id).strip() or None
    return None


def ensure_material_access(m: Material | None, auth: AuthContext) -> Material:
    if not m:
        raise HTTPException(404, "Not found")
    if auth.is_admin:
        return m
    if auth.user_id and m.user_id == auth.user_id:
        return m
    raise HTTPException(404, "Not found")


def ensure_client_access(c: Client | None, auth: AuthContext) -> Client:
    if not c:
        raise HTTPException(404, "Not found")
    if auth.is_admin:
        return c
    if auth.user_id and c.user_id == auth.user_id:
        return c
    raise HTTPException(404, "Not found")
