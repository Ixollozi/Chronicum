"""Helpers to record hard-delete tombstones for sync."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import SyncTombstone


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def record_tombstone(
    session: AsyncSession,
    *,
    entity_type: str,
    entity_id: str,
    user_id: str | None,
    deleted_at: datetime | None = None,
    commit: bool = False,
) -> SyncTombstone:
    et = (entity_type or "").strip().lower()
    eid = (entity_id or "").strip()
    if et not in {"material", "client", "message"} or not eid:
        raise ValueError("invalid tombstone")
    when = _as_utc(deleted_at) or datetime.now(timezone.utc)
    existing = (
        await session.execute(
            select(SyncTombstone).where(
                SyncTombstone.entity_type == et,
                SyncTombstone.entity_id == eid,
            )
        )
    ).scalars().first()
    if existing:
        prev = _as_utc(existing.deleted_at) or when
        if when >= prev:
            existing.deleted_at = when
            existing.user_id = user_id
        if commit:
            await session.commit()
        return existing
    row = SyncTombstone(
        entity_type=et,
        entity_id=eid,
        user_id=user_id,
        deleted_at=when,
    )
    session.add(row)
    if commit:
        await session.commit()
    return row
