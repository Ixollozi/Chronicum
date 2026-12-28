"""Bidirectional sync between Chronicum nodes (local ↔ remote).

LWW on updated_at; equal timestamps prefer the incoming (remote-on-pull / push payload).
Never overwrite local done/failed with incoming queued/processing.
Never overwrite local queued/processing mid-job (tag UNIQUE race).
Tombstones are LWW vs material/client updated_at — a newer live row beats a stale delete.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import AuthContext, scope_user_id
from app.config import get_settings, resolve_storage_root
from app.logging_setup import get_logger
from app.models import (
    Category,
    Client,
    ClientMessage,
    Material,
    MaterialTag,
    ProcessingStatus,
    SyncPeerState,
    SyncTombstone,
    Tag,
)
from app.services.ownership import owner_filter, resolve_stamp_user_id
from app.services.storage import ensure_storage
from app.services.sync_plan import build_plan, file_transfers, manifest_digest
from app.services.sync_tombstones import record_tombstone

log = get_logger(__name__)

# Cap work per run so auto-sync stays responsive; next interval continues.
_MAX_SYNC_PAGES = 8
_auto_sync_lock = asyncio.Lock()
_auto_sync_task: asyncio.Task | None = None
_dirty = False
_dirty_reason: str = ""
_debounce_task: asyncio.Task | None = None


def sync_busy() -> bool:
    return _auto_sync_lock.locked()


def sync_lock() -> asyncio.Lock:
    return _auto_sync_lock


def mark_local_change(reason: str = "") -> None:
    """Mark local data dirty and schedule a debounced sync (hybrid event-driven).

    Safe to call from request handlers / queue workers. No-op when auto-sync or
    remote is disabled. Does not run sync inline — coalesces bursts via debounce.
    """
    global _dirty, _dirty_reason, _debounce_task
    s = get_settings()
    if not s.chronicum_sync_auto or not remote_configured():
        return
    _dirty = True
    if reason:
        _dirty_reason = reason[:80]
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    delay = int(s.chronicum_sync_debounce_sec or 5)
    delay = max(2, min(10, delay))

    if _debounce_task is not None and not _debounce_task.done():
        _debounce_task.cancel()

    async def _fire() -> None:
        global _dirty, _dirty_reason
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        if not _dirty:
            return
        why = _dirty_reason or "local_change"
        _dirty = False
        _dirty_reason = ""
        log.info("sync_debounce_fire", reason=why, delay_sec=delay)
        try:
            await run_auto_sync_once()
        except Exception as exc:
            log.warning("sync_debounce_failed", error=str(exc)[:300])

    _debounce_task = loop.create_task(_fire(), name="chronicum-sync-debounce")

_DONEISH = {
    ProcessingStatus.DONE.value,
    ProcessingStatus.FAILED.value,
    ProcessingStatus.PREVIEW.value,
    ProcessingStatus.AWAITING_FULL.value,
}
_EPHEMERAL = {
    ProcessingStatus.QUEUED.value,
    ProcessingStatus.PROCESSING.value,
}

_MATERIAL_FIELDS = (
    "title",
    "source_type",
    "entry_kind",
    "source_url",
    "content_hash",
    "telegram_chat_id",
    "created_at",
    "updated_at",
    "raw_text",
    "summary",
    "main_idea",
    "digest",
    "detailed_explanation",
    "objective_evaluation",
    "ai_opinion",
    "ai_opinion_sources",
    "ai_opinion_at",
    "key_moments",
    "code_blocks",
    "key_ideas",
    "practical_takeaways",
    "tools",
    "technologies",
    "links",
    "usefulness_score",
    "analysis_confidence",
    "trust_level",
    "evidence",
    "locked_fields",
    "usefulness_reason",
    "usefulness_updated_at",
    "processing_status",
    "processing_stage",
    "error_message",
    "duration_seconds",
    "media_state",
    "media_purged_at",
    "usage_tokens_in",
    "usage_tokens_out",
    "usage_audio_seconds",
    "usage_meta",
)


def _utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime | None) -> str | None:
    d = _utc(dt)
    return d.isoformat() if d else None


def _parse_dt(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _utc(value)
    try:
        raw = str(value).replace("Z", "+00:00")
        return _utc(datetime.fromisoformat(raw))
    except Exception:
        return None


def _cursor_key(dt: datetime | None, entity_id: str) -> str:
    stamp = _iso(dt) or ""
    return f"{stamp}|{entity_id}"


def _next_cursor_point(lists: list[tuple[list[tuple[datetime, str]], bool]]) -> str | None:
    """Cursor that never skips rows.

    Each entry is (points sorted in query order, was_truncated_by_limit).
    If any list was truncated, the cursor must stop at the EARLIEST of the
    truncated lists' last points: rows of other lists beyond that point were
    not returned yet and must be fetched on the next page. Only when no list
    was truncated may the cursor advance to the latest point seen.
    """
    truncated_last = [max(pts) for pts, truncated in lists if truncated and pts]
    if truncated_last:
        last_dt, last_id = min(truncated_last)
    else:
        all_pts = [p for pts, _ in lists for p in pts]
        if not all_pts:
            return None
        last_dt, last_id = max(all_pts)
    return _cursor_key(last_dt, last_id)


def parse_cursor(cursor: str | None) -> tuple[datetime | None, str]:
    raw = (cursor or "").strip()
    if not raw:
        return None, ""
    if "|" not in raw:
        return _parse_dt(raw), ""
    left, right = raw.split("|", 1)
    return _parse_dt(left), right.strip()


def device_id() -> str:
    s = get_settings()
    if (s.chronicum_sync_device_id or "").strip():
        return s.chronicum_sync_device_id.strip()
    path = resolve_storage_root() / ".sync_device_id"
    try:
        if path.exists():
            val = path.read_text(encoding="utf-8").strip()
            if val:
                return val
    except Exception:
        pass
    val = uuid.uuid4().hex
    try:
        ensure_storage()
        path.write_text(val, encoding="utf-8")
    except Exception:
        pass
    return val


def _has_file(material: Material) -> bool:
    return _path_has_file(material.file_path)


def _path_has_file(file_path: str | None) -> bool:
    if not file_path:
        return False
    p = Path(file_path)
    if not p.is_absolute():
        p = resolve_storage_root() / p
    try:
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def serialize_material(m: Material) -> dict[str, Any]:
    tags = []
    for link in m.tags or []:
        if link.tag is None:
            continue
        tags.append(
            {
                "name": link.tag.name,
                "status": link.tag.status,
                "proposed": bool(link.proposed),
            }
        )
    payload = {k: getattr(m, k) for k in _MATERIAL_FIELDS}
    for key in ("created_at", "updated_at", "ai_opinion_at", "usefulness_updated_at", "media_purged_at"):
        payload[key] = _iso(payload.get(key))
    category_name = None
    if m.category is not None:
        category_name = m.category.name
    elif m.category_id is not None:
        category_name = None
    return {
        "id": m.id,
        "user_id": m.user_id,
        "category_name": category_name,
        "tags": tags,
        "has_file": _has_file(m),
        "file_content_hash": m.content_hash if _has_file(m) else None,
        **payload,
    }


def serialize_client(c: Client) -> dict[str, Any]:
    messages = []
    for msg in c.messages or []:
        messages.append(
            {
                "id": msg.id,
                "body": msg.body,
                "source": msg.source,
                "speaker": msg.speaker,
                "speaker_name": msg.speaker_name,
                "kind": msg.kind,
                "event_at": _iso(msg.event_at),
                "content_hash": msg.content_hash,
                "created_at": _iso(msg.created_at),
            }
        )
    return {
        "id": c.id,
        "user_id": c.user_id,
        "display_name": c.display_name,
        "aliases": c.aliases or [],
        "contacts": c.contacts or {},
        "context_line": c.context_line,
        "canon_facts": c.canon_facts,
        "summary": c.summary,
        "summary_version": c.summary_version,
        "summary_updated_at": _iso(c.summary_updated_at),
        "summary_up_to_message_id": c.summary_up_to_message_id,
        "created_at": _iso(c.created_at),
        "updated_at": _iso(c.updated_at),
        "messages": messages,
    }


def serialize_tombstone(t: SyncTombstone) -> dict[str, Any]:
    return {
        "entity_type": t.entity_type,
        "entity_id": t.entity_id,
        "user_id": t.user_id,
        "deleted_at": _iso(t.deleted_at),
    }


def _incoming_loses_to_done(local: Material, incoming_status: str | None) -> bool:
    """Skip remote apply when it would clobber local progress or settled results.

    Also skip while local is queued/processing: concurrent tag rewrite from sync
    races with process_material and blows up on material_tags UNIQUE.
    """
    local_st = (local.processing_status or "").lower()
    inc_st = (incoming_status or "").lower()
    if local_st in _EPHEMERAL:
        return True
    return local_st in {
        ProcessingStatus.DONE.value,
        ProcessingStatus.FAILED.value,
    } and inc_st in _EPHEMERAL


def _tombstone_beats_live(deleted_at: datetime | None, live_updated: datetime | None) -> bool:
    """True when a delete marker is at least as new as the live row."""
    when = _utc(deleted_at)
    live = _utc(live_updated)
    if when is None:
        return True
    if live is None:
        return True
    return when >= live


def _dedupe_live_vs_tombstones(
    materials: list[Material],
    clients: list[Client],
    tombs: list[SyncTombstone],
) -> tuple[list[Material], list[Client], list[SyncTombstone]]:
    """Export only one outcome per entity id: newer live row OR newer tombstone."""
    mat_by_id = {m.id: m for m in materials}
    cli_by_id = {c.id: c for c in clients}
    out_tombs: list[SyncTombstone] = []
    for t in tombs:
        et = (t.entity_type or "").lower()
        eid = t.entity_id
        if et == "material" and eid in mat_by_id:
            live = mat_by_id[eid]
            if _tombstone_beats_live(t.deleted_at, live.updated_at):
                mat_by_id.pop(eid, None)
                out_tombs.append(t)
            # else: live wins — drop stale tombstone from export
            continue
        if et == "client" and eid in cli_by_id:
            live = cli_by_id[eid]
            if _tombstone_beats_live(t.deleted_at, live.updated_at):
                cli_by_id.pop(eid, None)
                out_tombs.append(t)
            continue
        out_tombs.append(t)
    return (
        [m for m in materials if m.id in mat_by_id],
        [c for c in clients if c.id in cli_by_id],
        out_tombs,
    )


def _resolve_batch_entity_conflicts(batch: dict[str, Any]) -> dict[str, Any]:
    """Within one apply batch, keep newer of material/client vs tombstone per id."""
    mats = list(batch.get("materials") or [])
    clients = list(batch.get("clients") or [])
    tombs = list(batch.get("tombstones") or [])
    mat_by_id: dict[str, dict[str, Any]] = {}
    for raw in mats:
        mid = str(raw.get("id") or "").strip()
        if mid:
            mat_by_id[mid] = raw
    cli_by_id: dict[str, dict[str, Any]] = {}
    for raw in clients:
        cid = str(raw.get("id") or "").strip()
        if cid:
            cli_by_id[cid] = raw
    out_tombs: list[dict[str, Any]] = []
    for raw in tombs:
        et = str(raw.get("entity_type") or "").strip().lower()
        eid = str(raw.get("entity_id") or "").strip()
        when = _parse_dt(raw.get("deleted_at"))
        if et == "material" and eid in mat_by_id:
            live_upd = _parse_dt(mat_by_id[eid].get("updated_at"))
            if _tombstone_beats_live(when, live_upd):
                mat_by_id.pop(eid, None)
                out_tombs.append(raw)
            continue
        if et == "client" and eid in cli_by_id:
            live_upd = _parse_dt(cli_by_id[eid].get("updated_at"))
            if _tombstone_beats_live(when, live_upd):
                cli_by_id.pop(eid, None)
                out_tombs.append(raw)
            continue
        out_tombs.append(raw)
    return {
        **batch,
        "materials": list(mat_by_id.values()),
        "clients": list(cli_by_id.values()),
        "tombstones": out_tombs,
    }


def _should_apply(local_updated: datetime | None, incoming_updated: datetime | None, *, prefer_incoming_on_tie: bool) -> bool:
    loc = _utc(local_updated)
    inc = _utc(incoming_updated)
    if loc is None:
        return True
    if inc is None:
        return False
    if inc > loc:
        return True
    if inc < loc:
        return False
    return prefer_incoming_on_tie


async def _ensure_category(session: AsyncSession, name: str | None) -> int | None:
    cleaned = (name or "").strip()
    if not cleaned:
        return None
    row = (await session.execute(select(Category).where(Category.name == cleaned))).scalars().first()
    if row:
        return row.id
    row = Category(name=cleaned)
    session.add(row)
    await session.flush()
    return row.id


async def _set_material_tags(session: AsyncSession, material: Material, tags: list[dict[str, Any]] | None) -> None:
    # Explicit query — never touch material.tags (lazy load breaks AsyncSession).
    existing = list(
        (
            await session.execute(select(MaterialTag).where(MaterialTag.material_id == material.id))
        ).scalars().all()
    )
    for link in existing:
        await session.delete(link)
    await session.flush()
    seen_tag_ids: set[int] = set()
    for item in tags or []:
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        tag = (await session.execute(select(Tag).where(Tag.name == name))).scalars().first()
        if not tag:
            tag = Tag(name=name, status=str(item.get("status") or "pending"))
            session.add(tag)
            await session.flush()
        if tag.id in seen_tag_ids:
            continue
        seen_tag_ids.add(tag.id)
        session.add(
            MaterialTag(
                material_id=material.id,
                tag_id=tag.id,
                proposed=bool(item.get("proposed", False)),
            )
        )


async def collect_changes_since(
    session: AsyncSession,
    auth: AuthContext,
    *,
    since: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    limit = max(1, min(int(limit or 100), 200))
    since_dt, since_id = parse_cursor(since)
    uid = scope_user_id(auth)

    mat_q = (
        select(Material)
        .options(selectinload(Material.tags).selectinload(MaterialTag.tag), selectinload(Material.category))
        .order_by(Material.updated_at.asc(), Material.id.asc())
    )
    cli_q = (
        select(Client)
        .options(selectinload(Client.messages))
        .order_by(Client.updated_at.asc(), Client.id.asc())
    )
    tomb_q = select(SyncTombstone).order_by(SyncTombstone.deleted_at.asc(), SyncTombstone.entity_id.asc())

    of_m = owner_filter(Material.user_id, auth)
    of_c = owner_filter(Client.user_id, auth)
    of_t = owner_filter(SyncTombstone.user_id, auth)
    if of_m is not None:
        mat_q = mat_q.where(of_m)
    if of_c is not None:
        cli_q = cli_q.where(of_c)
    if of_t is not None:
        tomb_q = tomb_q.where(or_(of_t, SyncTombstone.user_id.is_(None)))

    if since_dt is not None:
        mat_q = mat_q.where(
            or_(
                Material.updated_at > since_dt,
                (Material.updated_at == since_dt) & (Material.id > since_id),
            )
        )
        cli_q = cli_q.where(
            or_(
                Client.updated_at > since_dt,
                (Client.updated_at == since_dt) & (Client.id > since_id),
            )
        )
        tomb_q = tomb_q.where(
            or_(
                SyncTombstone.deleted_at > since_dt,
                (SyncTombstone.deleted_at == since_dt) & (SyncTombstone.entity_id > since_id),
            )
        )

    materials = list((await session.execute(mat_q.limit(limit))).scalars().unique().all())
    clients = list((await session.execute(cli_q.limit(limit))).scalars().unique().all())
    tombs = list((await session.execute(tomb_q.limit(limit))).scalars().all())

    # Per entity id export only the newer of live row vs tombstone (never both).
    materials, clients, tombs = _dedupe_live_vs_tombstones(materials, clients, tombs)

    # Prefer exporting settled materials; still include others for completeness.
    mat_payload = [serialize_material(m) for m in materials]
    cli_payload = [serialize_client(c) for c in clients]
    tomb_payload = [serialize_tombstone(t) for t in tombs]

    mat_pts = [(_utc(m.updated_at), m.id) for m in materials if m.updated_at]
    cli_pts = [(_utc(c.updated_at), c.id) for c in clients if c.updated_at]
    tomb_pts = [(_utc(t.deleted_at), t.entity_id) for t in tombs if t.deleted_at]
    next_cursor = _next_cursor_point(
        [
            (mat_pts, len(materials) >= limit),
            (cli_pts, len(clients) >= limit),
            (tomb_pts, len(tombs) >= limit),
        ]
    )

    has_more = len(materials) >= limit or len(clients) >= limit or len(tombs) >= limit
    return {
        "materials": mat_payload,
        "clients": cli_payload,
        "tombstones": tomb_payload,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "server_time": _iso(datetime.now(timezone.utc)),
        "user_scope": uid,
    }


async def apply_tombstones(
    session: AsyncSession,
    auth: AuthContext,
    tombstones: list[dict[str, Any]],
) -> dict[str, int]:
    applied = skipped = 0
    owner = scope_user_id(auth)
    for raw in tombstones or []:
        et = str(raw.get("entity_type") or "").strip().lower()
        eid = str(raw.get("entity_id") or "").strip()
        when = _parse_dt(raw.get("deleted_at")) or datetime.now(timezone.utc)
        if not et or not eid:
            skipped += 1
            continue
        if et == "material":
            m = (await session.execute(select(Material).where(Material.id == eid))).scalars().first()
            if m and not _tombstone_beats_live(when, m.updated_at):
                # Stale delete — live row is newer (recreated/edited after tombstone).
                skipped += 1
                continue
            await record_tombstone(session, entity_type=et, entity_id=eid, user_id=owner, deleted_at=when)
            if m and (auth.is_admin or m.user_id == owner):
                from app.services.delete_material import cleanup_material_files

                cleanup_material_files(m)
                await session.delete(m)
                applied += 1
            elif m is None:
                applied += 1
            else:
                skipped += 1
        elif et == "client":
            c = (await session.execute(select(Client).where(Client.id == eid))).scalars().first()
            if c and not _tombstone_beats_live(when, c.updated_at):
                skipped += 1
                continue
            await record_tombstone(session, entity_type=et, entity_id=eid, user_id=owner, deleted_at=when)
            if c and (auth.is_admin or c.user_id == owner):
                await session.delete(c)
                applied += 1
            elif c is None:
                applied += 1
            else:
                skipped += 1
        elif et == "message":
            msg = (await session.execute(select(ClientMessage).where(ClientMessage.id == eid))).scalars().first()
            await record_tombstone(session, entity_type=et, entity_id=eid, user_id=owner, deleted_at=when)
            if msg:
                await session.delete(msg)
                applied += 1
            else:
                applied += 1
        else:
            skipped += 1
    return {"applied": applied, "skipped": skipped}


async def apply_materials(
    session: AsyncSession,
    auth: AuthContext,
    materials: list[dict[str, Any]],
    *,
    prefer_incoming_on_tie: bool = True,
    peer_ids: set[str] | None = None,
) -> dict[str, int]:
    applied = skipped = 0
    owner = scope_user_id(auth)
    for raw in materials or []:
        mid = str(raw.get("id") or "").strip()
        if not mid:
            skipped += 1
            continue
        incoming_updated = _parse_dt(raw.get("updated_at"))
        incoming_status = raw.get("processing_status")
        local = (
            await session.execute(
                select(Material)
                .options(selectinload(Material.tags).selectinload(MaterialTag.tag))
                .where(Material.id == mid)
            )
        ).scalars().first()
        # Same note body under another id (peer created a duplicate) → keep local id.
        incoming_uid = str(raw.get("user_id") or "").strip() or None
        if local is None:
            ch = str(raw.get("content_hash") or "").strip()
            if ch:
                from app.services.processing import find_duplicate

                # Admin sync must not scope to NULL-only (that only finds orphans).
                dup_uid = owner or incoming_uid
                if dup_uid:
                    by_hash = await find_duplicate(session, ch, user_id=dup_uid, scope_user=True)
                else:
                    by_hash = await find_duplicate(session, ch, user_id=None, scope_user=False)
                # The peer holds both ids → they are two real cards, keep both here too.
                if by_hash is not None and by_hash.id not in (peer_ids or set()):
                    local = by_hash
        if local is not None:
            if not auth.is_admin and local.user_id not in (None, owner) and local.user_id != owner:
                skipped += 1
                continue
            if _incoming_loses_to_done(local, incoming_status):
                skipped += 1
                continue
            if not _should_apply(local.updated_at, incoming_updated, prefer_incoming_on_tie=prefer_incoming_on_tie):
                skipped += 1
                continue
            target = local
        else:
            target = Material(id=mid, source_type=str(raw.get("source_type") or "note"))
            session.add(target)

        existing_uid = getattr(local, "user_id", None) if local is not None else getattr(target, "user_id", None)
        for field in _MATERIAL_FIELDS:
            if field in {"created_at", "updated_at", "ai_opinion_at", "usefulness_updated_at", "media_purged_at", "user_id"}:
                continue
            if field not in raw:
                continue
            val = raw.get(field)
            # Partial payloads must not null out local card fields.
            if val is None and local is not None and getattr(target, field, None) is not None:
                continue
            if field == "summary" and local is not None and val != target.summary:
                # Claims are local-only; a new text from another device makes them wrong.
                target.claims = []
                target.self_conflict = None
            setattr(target, field, val)
        target.created_at = _parse_dt(raw.get("created_at")) or target.created_at or datetime.now(timezone.utc)
        target.updated_at = incoming_updated or datetime.now(timezone.utc)
        # Same value is "no change" to the ORM and onupdate would stamp now() instead.
        flag_modified(target, "updated_at")
        if "ai_opinion_at" in raw:
            target.ai_opinion_at = _parse_dt(raw.get("ai_opinion_at"))
        if "usefulness_updated_at" in raw:
            target.usefulness_updated_at = _parse_dt(raw.get("usefulness_updated_at"))
        if "media_purged_at" in raw:
            target.media_purged_at = _parse_dt(raw.get("media_purged_at"))
        # Never wipe ownership under admin/auto-sync (null = invisible in Google archive).
        target.user_id = resolve_stamp_user_id(auth, existing=existing_uid, incoming=incoming_uid)
        # Keep existing file_path locally; blob sync handles bytes separately.
        if "category_name" in raw:
            target.category_id = await _ensure_category(session, raw.get("category_name"))
        await session.flush()
        if "tags" in raw:
            await _set_material_tags(session, target, raw.get("tags"))
        applied += 1
    return {"applied": applied, "skipped": skipped}


async def apply_clients(
    session: AsyncSession,
    auth: AuthContext,
    clients: list[dict[str, Any]],
    *,
    prefer_incoming_on_tie: bool = True,
) -> dict[str, int]:
    applied = skipped = 0
    owner = scope_user_id(auth)
    for raw in clients or []:
        cid = str(raw.get("id") or "").strip()
        if not cid:
            skipped += 1
            continue
        incoming_updated = _parse_dt(raw.get("updated_at"))
        local = (
            await session.execute(
                select(Client).options(selectinload(Client.messages)).where(Client.id == cid)
            )
        ).scalars().first()
        if local is not None:
            if not auth.is_admin and local.user_id not in (None, owner) and local.user_id != owner:
                skipped += 1
                continue
            if not _should_apply(local.updated_at, incoming_updated, prefer_incoming_on_tie=prefer_incoming_on_tie):
                skipped += 1
                continue
            target = local
        else:
            target = Client(id=cid, display_name=str(raw.get("display_name") or "Unknown"))
            session.add(target)

        target.display_name = str(raw.get("display_name") or target.display_name or "Unknown")
        target.aliases = raw.get("aliases") or []
        target.contacts = raw.get("contacts") or {}
        target.context_line = raw.get("context_line")
        target.canon_facts = raw.get("canon_facts")
        target.summary = raw.get("summary")
        target.summary_version = int(raw.get("summary_version") or 0)
        target.summary_updated_at = _parse_dt(raw.get("summary_updated_at"))
        target.summary_up_to_message_id = raw.get("summary_up_to_message_id")
        target.created_at = _parse_dt(raw.get("created_at")) or target.created_at or datetime.now(timezone.utc)
        target.updated_at = incoming_updated or datetime.now(timezone.utc)
        flag_modified(target, "updated_at")
        existing_uid = getattr(local, "user_id", None) if local is not None else getattr(target, "user_id", None)
        incoming_uid = str(raw.get("user_id") or "").strip() or None
        target.user_id = resolve_stamp_user_id(auth, existing=existing_uid, incoming=incoming_uid)
        await session.flush()

        for msg_raw in raw.get("messages") or []:
            mid = str(msg_raw.get("id") or "").strip()
            if not mid:
                continue
            msg = (
                await session.execute(select(ClientMessage).where(ClientMessage.id == mid))
            ).scalars().first()
            if msg is None:
                msg = ClientMessage(id=mid, client_id=cid, body=str(msg_raw.get("body") or ""))
                session.add(msg)
            else:
                msg.client_id = cid
            msg.body = str(msg_raw.get("body") or "")
            msg.source = str(msg_raw.get("source") or "web")
            msg.speaker = str(msg_raw.get("speaker") or "unknown")
            msg.speaker_name = msg_raw.get("speaker_name")
            msg.kind = str(msg_raw.get("kind") or "text")
            msg.event_at = _parse_dt(msg_raw.get("event_at"))
            msg.content_hash = msg_raw.get("content_hash")
            msg.created_at = _parse_dt(msg_raw.get("created_at")) or msg.created_at or datetime.now(timezone.utc)
        applied += 1
    return {"applied": applied, "skipped": skipped}


async def apply_remote_batch(
    session: AsyncSession,
    auth: AuthContext,
    batch: dict[str, Any],
    *,
    prefer_incoming_on_tie: bool = True,
    commit: bool = True,
    peer_ids: set[str] | None = None,
) -> dict[str, Any]:
    # Resolve same-id material/client vs tombstone conflicts by timestamp first.
    resolved = _resolve_batch_entity_conflicts(batch)
    mats = await apply_materials(
        session,
        auth,
        resolved.get("materials") or [],
        prefer_incoming_on_tie=prefer_incoming_on_tie,
        peer_ids=peer_ids,
    )
    clients = await apply_clients(
        session, auth, resolved.get("clients") or [], prefer_incoming_on_tie=prefer_incoming_on_tie
    )
    tombs = await apply_tombstones(session, auth, resolved.get("tombstones") or [])
    if commit:
        await session.commit()
    else:
        await session.flush()
    return {"tombstones": tombs, "materials": mats, "clients": clients}


async def get_peer_state(session: AsyncSession, peer_id: str) -> SyncPeerState:
    row = (await session.execute(select(SyncPeerState).where(SyncPeerState.peer_id == peer_id))).scalars().first()
    if row:
        return row
    row = SyncPeerState(peer_id=peer_id, device_id=device_id())
    session.add(row)
    # Flush only — avoid commit/expire of the request session mid-sync.
    await session.flush()
    await session.refresh(row)
    return row


_SESSION_FILE = ".sync_session.json"
_catch_up_task: asyncio.Task | None = None


def _session_path() -> Path:
    return resolve_storage_root() / _SESSION_FILE


def load_remote_session() -> dict[str, str] | None:
    """Server sign-in saved on this device: server, token, username, user_id. Not stored in the DB."""
    path = _session_path()
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("token") or not data.get("server"):
        return None
    return {
        "server": str(data["server"]).rstrip("/"),
        "token": str(data["token"]),
        "username": str(data.get("username") or ""),
        "user_id": str(data.get("user_id") or ""),
    }


def save_remote_session(server: str, token: str, username: str, *, user_id: str | None = None) -> None:
    ensure_storage()
    _session_path().write_text(
        json.dumps(
            {"server": server.rstrip("/"), "token": token, "username": username, "user_id": user_id or ""}
        ),
        encoding="utf-8",
    )


def session_user_id() -> str | None:
    """Server account id this device is signed in as (owner for local creates)."""
    sess = load_remote_session()
    return (sess or {}).get("user_id") or None


def clear_remote_session() -> None:
    try:
        _session_path().unlink()
    except FileNotFoundError:
        pass


def remote_configured() -> bool:
    if load_remote_session():
        return True
    s = get_settings()
    return bool((s.chronicum_sync_remote_url or "").strip() and (s.chronicum_sync_token or "").strip())


def _remote_base() -> str:
    sess = load_remote_session()
    if sess:
        return sess["server"]
    return (get_settings().chronicum_sync_remote_url or "").rstrip("/")


def _remote_headers() -> dict[str, str]:
    sess = load_remote_session()
    tok = sess["token"] if sess else (get_settings().chronicum_sync_token or "").strip()
    return {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}


def _drop_expired_session(status_code: int) -> None:
    """Server rejected the saved sign-in (expired/revoked): forget it; next login restores sync."""
    if status_code == 401 and load_remote_session():
        clear_remote_session()
        log.warning("sync_session_expired", hint="sign in again on this device")


async def sync_until_caught_up(max_rounds: int = 50) -> dict[str, Any] | None:
    """Repeat capped sync runs until the pull has no more pages (first load on a new device)."""
    last: dict[str, Any] | None = None
    for _ in range(max_rounds):
        last = await run_auto_sync_once()
        if not last or not last.get("ok"):
            break
        if int((last.get("pull") or {}).get("pages") or 0) < _MAX_SYNC_PAGES:
            break
    return last


def start_catch_up() -> asyncio.Task:
    """Run the first full pull in the background so the login request returns at once."""
    global _catch_up_task
    if _catch_up_task is None or _catch_up_task.done():
        _catch_up_task = asyncio.get_running_loop().create_task(
            sync_until_caught_up(), name="chronicum-login-catch-up"
        )
    return _catch_up_task


async def read_material_bytes(session: AsyncSession, material_id: str, auth: AuthContext) -> tuple[bytes, str]:
    m = (await session.execute(select(Material).where(Material.id == material_id))).scalars().first()
    from app.services.ownership import ensure_material_access

    ensure_material_access(m, auth)
    if not m.file_path:
        raise FileNotFoundError("no file")
    p = Path(m.file_path)
    if not p.is_absolute():
        p = resolve_storage_root() / p
    if not p.is_file():
        raise FileNotFoundError(str(p))
    return p.read_bytes(), p.name


async def write_material_bytes(
    session: AsyncSession,
    material_id: str,
    auth: AuthContext,
    data: bytes,
    *,
    filename: str | None = None,
) -> Material:
    from app.services.ownership import ensure_material_access
    from app.services.storage import save_bytes

    m = (await session.execute(select(Material).where(Material.id == material_id))).scalars().first()
    ensure_material_access(m, auth)
    suffix = Path(filename or "bin").suffix or ".bin"
    path = save_bytes(data, suffix)
    # Receiving a file is not an edit: a new date here would beat real edits on other devices.
    await session.execute(
        update(Material)
        .where(Material.id == material_id)
        .values(
            file_path=path,
            content_hash=m.content_hash or hashlib.sha256(data).hexdigest(),
            updated_at=Material.updated_at,
        )
        .execution_options(synchronize_session=False)
    )
    await session.refresh(m)
    return m


def _filter_push_materials(materials: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for m in materials or []:
        st = (m.get("processing_status") or "").lower()
        if st in _EPHEMERAL and not (m.get("digest") or m.get("raw_text") or m.get("summary")):
            continue
        out.append(m)
    return out


async def _sync_missing_files(
    session: AsyncSession,
    auth: AuthContext,
    *,
    remote_materials: list[dict[str, Any]],
    local_push_materials: list[dict[str, Any]],
) -> dict[str, int]:
    downloaded = uploaded = 0
    if not remote_configured():
        return {"downloaded": 0, "uploaded": 0}
    base = _remote_base()
    headers = _remote_headers()
    # Download files present remotely but missing locally
    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        for raw in remote_materials:
            mid = str(raw.get("id") or "")
            if not mid or not raw.get("has_file"):
                continue
            local = (await session.execute(select(Material).where(Material.id == mid))).scalars().first()
            if local is None:
                continue
            if _has_file(local):
                continue
            try:
                resp = await client.get(f"{base}/api/sync/files/{mid}", headers=headers)
                if resp.status_code != 200:
                    continue
                name = resp.headers.get("X-Filename") or f"{mid}.bin"
                await write_material_bytes(session, mid, auth, resp.content, filename=name)
                downloaded += 1
            except Exception as e:
                log.warning("sync_file_download_failed", material_id=mid, error=str(e)[:200])

        # Upload only files from this push window; probe remote before uploading.
        remote_has = {str(r.get("id")): bool(r.get("has_file")) for r in remote_materials}
        for raw in local_push_materials:
            mid = str(raw.get("id") or "")
            if not mid or not raw.get("has_file"):
                continue
            if remote_has.get(mid):
                continue
            try:
                probe = await client.get(f"{base}/api/sync/files/{mid}", headers=headers)
                if probe.status_code == 200:
                    remote_has[mid] = True
                    continue
                data, name = await read_material_bytes(session, mid, auth)
                # Prod rejects oversized bodies (413). Skip rather than retry forever.
                max_bytes = int(getattr(get_settings(), "max_request_body_mb", 10) or 10) * 1024 * 1024
                if len(data) > max_bytes:
                    log.warning(
                        "sync_file_upload_skipped_too_large",
                        material_id=mid,
                        size=len(data),
                        max_bytes=max_bytes,
                    )
                    continue
                resp = await client.put(
                    f"{base}/api/sync/files/{mid}",
                    headers={**headers, "Content-Type": "application/octet-stream", "X-Filename": name},
                    content=data,
                )
                if resp.status_code in {200, 201}:
                    uploaded += 1
                else:
                    log.warning(
                        "sync_file_upload_failed",
                        material_id=mid,
                        error=f"HTTP {resp.status_code} {(resp.text or '')[:160]}",
                    )
            except Exception as e:
                log.warning("sync_file_upload_failed", material_id=mid, error=str(e)[:200])
    return {"downloaded": downloaded, "uploaded": uploaded}


_CHUNK = 50
_FILES_PER_RUN = 5
_RETRY_AFTER_SEC = 3600.0
_retry_at: dict[tuple[str, ...], float] = {}
# Manifests (remote digest, local digest, time) after a run that left nothing to do.
_clean_state: tuple[str, str, str, float] | None = None


async def build_manifest(session: AsyncSession, auth: AuthContext) -> dict[str, Any]:
    """Ids and dates of everything this node has — small and cheap, no card bodies."""
    mat_q = select(
        Material.id, Material.updated_at, Material.processing_status, Material.file_path, Material.media_purged_at
    ).order_by(Material.id)
    cli_q = select(Client.id, Client.updated_at).order_by(Client.id)
    tomb_q = select(SyncTombstone.entity_type, SyncTombstone.entity_id, SyncTombstone.deleted_at).order_by(
        SyncTombstone.entity_type, SyncTombstone.entity_id
    )
    of_m, of_c, of_t = (owner_filter(c.user_id, auth) for c in (Material, Client, SyncTombstone))
    if of_m is not None:
        mat_q = mat_q.where(of_m)
    if of_c is not None:
        cli_q = cli_q.where(of_c)
    if of_t is not None:
        tomb_q = tomb_q.where(or_(of_t, SyncTombstone.user_id.is_(None)))
    manifest: dict[str, Any] = {
        "material": [
            {"id": i, "u": _iso(u), "s": (s or "").lower(), "f": _path_has_file(fp), "p": purged is not None}
            for i, u, s, fp, purged in (await session.execute(mat_q)).all()
        ],
        "client": [{"id": i, "u": _iso(u)} for i, u in (await session.execute(cli_q)).all()],
        "tombstones": [
            {"entity_type": t, "entity_id": i, "deleted_at": _iso(d)}
            for t, i, d in (await session.execute(tomb_q)).all()
        ],
    }
    manifest["digest"] = manifest_digest(manifest)
    return manifest


async def collect_by_ids(
    session: AsyncSession, auth: AuthContext, *, materials: list[str], clients: list[str]
) -> dict[str, Any]:
    mat_q = (
        select(Material)
        .options(selectinload(Material.tags).selectinload(MaterialTag.tag), selectinload(Material.category))
        .where(Material.id.in_(materials))
        .execution_options(populate_existing=True)
    )
    cli_q = (
        select(Client)
        .options(selectinload(Client.messages))
        .where(Client.id.in_(clients))
        .execution_options(populate_existing=True)
    )
    of_m, of_c = owner_filter(Material.user_id, auth), owner_filter(Client.user_id, auth)
    if of_m is not None:
        mat_q = mat_q.where(of_m)
    if of_c is not None:
        cli_q = cli_q.where(of_c)
    mats = (await session.execute(mat_q)).scalars().unique().all() if materials else []
    clis = (await session.execute(cli_q)).scalars().unique().all() if clients else []
    return {
        "materials": [serialize_material(m) for m in mats],
        "clients": [serialize_client(c) for c in clis],
    }


def _due(*key: str) -> bool:
    return time.monotonic() >= _retry_at.get(key, 0.0)


def _postpone(*key: str) -> None:
    """The other side did not take this version — ask again in an hour, not every minute."""
    if len(_retry_at) > 5000:
        _retry_at.clear()
    _retry_at[key] = time.monotonic() + _RETRY_AFTER_SEC


async def _transfer_files(
    session: AsyncSession,
    auth: AuthContext,
    client: httpx.AsyncClient,
    base: str,
    headers: dict[str, str],
    local: dict[str, Any],
    remote: dict[str, Any],
) -> dict[str, int]:
    down, up = file_transfers(local, remote)
    down = [i for i in down if _due("down", i)]
    up = [i for i in up if _due("up", i)]
    stats = {"downloaded": 0, "uploaded": 0, "left": max(0, len(down) - _FILES_PER_RUN) + max(0, len(up) - _FILES_PER_RUN)}
    max_bytes = int(getattr(get_settings(), "max_request_body_mb", 10) or 10) * 1024 * 1024
    for mid in down[:_FILES_PER_RUN]:
        try:
            resp = await client.get(f"{base}/api/sync/files/{mid}", headers=headers)
            resp.raise_for_status()
            name = resp.headers.get("X-Filename") or f"{mid}.bin"
            await write_material_bytes(session, mid, auth, resp.content, filename=name)
            await session.commit()
            stats["downloaded"] += 1
        except Exception as e:
            await session.rollback()
            _postpone("down", mid)
            log.warning("sync_file_download_failed", material_id=mid, error=_err(e))
    for mid in up[:_FILES_PER_RUN]:
        try:
            data, name = await read_material_bytes(session, mid, auth)
            if len(data) > max_bytes:
                _postpone("up", mid)
                log.warning("sync_file_upload_skipped_too_large", material_id=mid, size=len(data), max_bytes=max_bytes)
                continue
            resp = await client.put(
                f"{base}/api/sync/files/{mid}",
                headers={**headers, "Content-Type": "application/octet-stream", "X-Filename": name},
                content=data,
            )
            resp.raise_for_status()
            stats["uploaded"] += 1
        except Exception as e:
            _postpone("up", mid)
            log.warning("sync_file_upload_failed", material_id=mid, error=_err(e))
    return stats


async def _run_manifest_sync(
    session: AsyncSession, auth: AuthContext, client: httpx.AsyncClient, base: str, headers: dict[str, str]
) -> dict[str, Any] | None:
    """Compare full lists and exchange the difference. None = server has no manifest yet."""
    global _clean_state
    local = await build_manifest(session, auth)
    await session.commit()  # no open transaction while waiting for the network
    clean = _clean_state
    if clean and (clean[0] != base or time.monotonic() - clean[3] > _RETRY_AFTER_SEC):
        clean = None
    params = {"known": clean[1]} if clean and clean[2] == local["digest"] else {}
    resp = await client.get(f"{base}/api/sync/manifest", headers=headers, params=params)
    if resp.status_code in {404, 405}:
        return None
    _drop_expired_session(resp.status_code)
    resp.raise_for_status()
    remote = resp.json()

    empty = {"materials": 0, "clients": 0, "tombstones": 0}
    out: dict[str, Any] = {
        "pull": {"pages": 0, **empty},
        "push": {"pages": 0, **empty},
        "files": {"downloaded": 0, "uploaded": 0, "left": 0},
    }
    if remote.get("unchanged"):
        return out

    plan = build_plan(local, remote)
    dates = {
        (side, kind, r["id"]): str(r.get("u"))
        for side, man in (("l", local), ("r", remote))
        for kind in ("material", "client")
        for r in man.get(kind) or []
    }

    def pick(direction: str, kind: str, ids: list[str]) -> list[tuple[str, ...]]:
        keys = [(direction, kind, i, dates.get(("l", kind, i), ""), dates.get(("r", kind, i), "")) for i in ids]
        return [k for k in keys if _due(*k)]

    remote_ids = {r["id"] for r in remote.get("material") or []}
    local_ids = {r["id"] for r in local["material"]}

    # Deletes first: they never depend on card bodies.
    pull_tombs = [t for t in plan.pull_tombstones if _due("pull", t["entity_type"], t["entity_id"], t["deleted_at"])]
    push_tombs = [t for t in plan.push_tombstones if _due("push", t["entity_type"], t["entity_id"], t["deleted_at"])]
    if pull_tombs:
        await apply_remote_batch(session, auth, {"tombstones": pull_tombs})
        out["pull"]["tombstones"] = len(pull_tombs)
        for t in pull_tombs:
            _postpone("pull", t["entity_type"], t["entity_id"], t["deleted_at"])

    async def push(body: dict[str, Any]) -> None:
        r = await client.post(
            f"{base}/api/sync/push",
            headers=headers,
            json={"device_id": device_id(), "peer_ids": sorted(local_ids), **body},
        )
        _drop_expired_session(r.status_code)
        r.raise_for_status()
        out["push"]["pages"] += 1

    for i in range(0, len(push_tombs), _CHUNK):
        await push({"tombstones": push_tombs[i : i + _CHUNK]})
    out["push"]["tombstones"] = len(push_tombs)
    for t in push_tombs:
        _postpone("push", t["entity_type"], t["entity_id"], t["deleted_at"])

    for kind in ("material", "client"):
        field = f"{kind}s"
        other = "clients" if kind == "material" else "materials"
        keys = pick("pull", kind, plan.pull[kind])
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i : i + _CHUNK]
            r = await client.post(
                f"{base}/api/sync/fetch", headers=headers, json={field: [k[2] for k in chunk], other: []}
            )
            _drop_expired_session(r.status_code)
            r.raise_for_status()
            # Commit per chunk: progress survives a dropped connection.
            await apply_remote_batch(session, auth, r.json(), peer_ids=remote_ids)
            out["pull"]["pages"] += 1
            out["pull"][field] += len(chunk)
            for k in chunk:
                _postpone(*k)
        keys = pick("push", kind, plan.push[kind])
        for i in range(0, len(keys), _CHUNK):
            chunk = keys[i : i + _CHUNK]
            ids = {field: [k[2] for k in chunk], other: []}
            body = await collect_by_ids(session, auth, **ids)
            await session.commit()
            await push(body)
            out["push"][field] += len(chunk)
            for k in chunk:
                _postpone(*k)

    # Look again after the exchange: cards that just arrived may need their files.
    local = await build_manifest(session, auth)
    await session.commit()
    if not plan.empty:
        resp = await client.get(f"{base}/api/sync/manifest", headers=headers)
        resp.raise_for_status()
        remote = resp.json()
    out["files"] = await _transfer_files(session, auth, client, base, headers, local, remote)
    moved = out["files"]["downloaded"] or out["files"]["uploaded"] or out["files"]["left"]
    if build_plan(local, remote).empty and not moved:
        _clean_state = (base, remote["digest"], local["digest"], time.monotonic())
    else:
        _clean_state = None
    return out


async def run_sync(session: AsyncSession, auth: AuthContext) -> dict[str, Any]:
    """Bring this node and the remote to the same set of cards, clients and deletes."""
    if not remote_configured():
        return {"ok": False, "error": "CHRONICUM_SYNC_REMOTE_URL / CHRONICUM_SYNC_TOKEN not set"}
    base = _remote_base()
    timeout = httpx.Timeout(90.0, connect=20.0)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        result = await _run_manifest_sync(session, auth, client, base, _remote_headers())
    if result is None:
        return await _run_cursor_sync(session, auth)
    peer = await get_peer_state(session, base)
    peer.last_pull_at = peer.last_push_at = datetime.now(timezone.utc)
    peer.device_id = device_id()
    await session.commit()
    return {"ok": True, "peer_id": base, **result}


async def _run_cursor_sync(session: AsyncSession, auth: AuthContext) -> dict[str, Any]:
    """Fallback for a server that is not updated yet: pull → apply → push → files by cursor.

    Incremental on both sides via last_pull_cursor / last_push_cursor. Each call
    processes at most `_MAX_SYNC_PAGES` pages so auto-sync stays snappy.
    """
    if not remote_configured():
        return {"ok": False, "error": "CHRONICUM_SYNC_REMOTE_URL / CHRONICUM_SYNC_TOKEN not set"}

    peer_id = _remote_base()
    peer = await get_peer_state(session, peer_id)
    base = peer_id
    headers = _remote_headers()
    pulled_materials: list[dict[str, Any]] = []
    pull_stats = {"pages": 0, "materials": 0, "clients": 0, "tombstones": 0}
    apply_stats: dict[str, Any] = {"tombstones": {"applied": 0, "skipped": 0}, "materials": {"applied": 0, "skipped": 0}, "clients": {"applied": 0, "skipped": 0}}
    push_agg = {"ok": True, "device_id": device_id(), "tombstones": {"applied": 0, "skipped": 0}, "materials": {"applied": 0, "skipped": 0}, "clients": {"applied": 0, "skipped": 0}, "pages": 0}
    push_materials: list[dict[str, Any]] = []

    pull_cursor = peer.last_pull_cursor
    push_cursor = getattr(peer, "last_push_cursor", None)

    def _merge_counts(dst: dict[str, Any], src: dict[str, Any] | None) -> None:
        if not isinstance(src, dict):
            return
        for key in ("materials", "clients", "tombstones"):
            part = src.get(key) if isinstance(src.get(key), dict) else None
            if not part:
                continue
            bucket = dst.setdefault(key, {"applied": 0, "skipped": 0})
            bucket["applied"] = int(bucket.get("applied") or 0) + int(part.get("applied") or 0)
            bucket["skipped"] = int(bucket.get("skipped") or 0) + int(part.get("skipped") or 0)

    async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
        while pull_stats["pages"] < _MAX_SYNC_PAGES:
            params: dict[str, Any] = {"limit": 100}
            if pull_cursor:
                params["since"] = pull_cursor
            resp = await client.get(f"{base}/api/sync/pull", headers=headers, params=params)
            _drop_expired_session(resp.status_code)
            resp.raise_for_status()
            batch = resp.json()
            pull_stats["pages"] += 1
            pull_stats["materials"] += len(batch.get("materials") or [])
            pull_stats["clients"] += len(batch.get("clients") or [])
            pull_stats["tombstones"] += len(batch.get("tombstones") or [])
            pulled_materials.extend(batch.get("materials") or [])
            page_stats = await apply_remote_batch(
                session, auth, batch, prefer_incoming_on_tie=True, commit=False
            )
            _merge_counts(apply_stats, page_stats)
            if batch.get("next_cursor"):
                pull_cursor = batch.get("next_cursor")
            if not batch.get("has_more") or not batch.get("next_cursor"):
                break

        while push_agg["pages"] < _MAX_SYNC_PAGES:
            local_batch = await collect_changes_since(session, auth, since=push_cursor, limit=100)
            page_materials = _filter_push_materials(local_batch.get("materials") or [])
            page_clients = local_batch.get("clients") or []
            page_tombs = local_batch.get("tombstones") or []
            push_agg["pages"] += 1
            if not page_materials and not page_clients and not page_tombs:
                if local_batch.get("next_cursor"):
                    push_cursor = local_batch.get("next_cursor")
                break
            push_materials.extend(page_materials)
            push_body = {
                "device_id": device_id(),
                "materials": page_materials,
                "clients": page_clients,
                "tombstones": page_tombs,
            }
            push_resp = await client.post(f"{base}/api/sync/push", headers=headers, json=push_body)
            _drop_expired_session(push_resp.status_code)
            push_resp.raise_for_status()
            push_result = push_resp.json()
            _merge_counts(push_agg, push_result)
            if local_batch.get("next_cursor"):
                push_cursor = local_batch.get("next_cursor")
            if not local_batch.get("has_more"):
                break

    file_stats = await _sync_missing_files(
        session,
        auth,
        remote_materials=pulled_materials,
        local_push_materials=push_materials,
    )

    peer = (
        await session.execute(select(SyncPeerState).where(SyncPeerState.peer_id == peer_id))
    ).scalars().first()
    if peer is None:
        peer = SyncPeerState(peer_id=peer_id, device_id=device_id())
        session.add(peer)
    peer.last_pull_cursor = pull_cursor
    peer.last_push_cursor = push_cursor
    peer.last_pull_at = datetime.now(timezone.utc)
    peer.last_push_at = datetime.now(timezone.utc)
    peer.device_id = device_id()
    peer.updated_at = datetime.now(timezone.utc)
    await session.commit()

    return {
        "ok": True,
        "peer_id": peer_id,
        "pull": pull_stats,
        "apply": apply_stats,
        "push": push_agg,
        "files": file_stats,
        "cursor": pull_cursor,
        "push_cursor": push_cursor,
    }


_last_error: str | None = None


def _err(exc: Exception) -> str:
    """Timeouts have an empty message — keep the type so the log says what happened."""
    return f"{type(exc).__name__}: {exc}"[:300]


async def run_auto_sync_once() -> dict[str, Any] | None:
    """One background sync tick (admin scope). Skips if already running or not configured."""
    global _last_error
    s = get_settings()
    if not s.chronicum_sync_auto or not remote_configured():
        return None
    if _auto_sync_lock.locked():
        return {"ok": False, "skipped": "busy"}
    async with _auto_sync_lock:
        from app.db import SessionLocal

        async with SessionLocal() as session:
            default_owner = session_user_id() or (s.chronicum_default_owner_user_id or "").strip() or None
            # Admin sees all; attached user_id is stamp fallback only (never wipe owners).
            auth = AuthContext(user_id=default_owner, is_admin=True)
            try:
                result = await run_sync(session, auth)
                _last_error = None
                log.info(
                    "auto_sync_ok",
                    pull=result.get("pull"),
                    push_pages=(result.get("push") or {}).get("pages"),
                    files=result.get("files"),
                )
                return result
            except Exception as exc:
                _last_error = _err(exc)
                log.warning("auto_sync_failed", error=_last_error)
                return {"ok": False, "error": _last_error}


def start_auto_sync_task(settings=None) -> asyncio.Task | None:
    """Boot catch-up + frequent cheap check. Local writes use mark_local_change debounce."""
    global _auto_sync_task
    cfg = settings or get_settings()
    if not cfg.chronicum_sync_auto or not remote_configured():
        return None
    if _auto_sync_task is not None and not _auto_sync_task.done():
        return _auto_sync_task

    # An unchanged check is one tiny request, so changes from other devices arrive quickly.
    interval = max(20, int(cfg.chronicum_sync_poll_sec or 60))

    async def _loop() -> None:
        # Let startup finish (DB migrate, tray health) before first catch-up.
        await asyncio.sleep(15)
        failures = 0
        while True:
            result = None
            try:
                result = await run_auto_sync_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                result = {"ok": False}
                log.warning("auto_sync_loop_error", error=_err(exc))
            failed = bool(result) and not result.get("ok") and not result.get("skipped")
            failures = failures + 1 if failed else 0
            # Do not hammer a server that is down: 1, 2, 4, 8, then every 15 minutes.
            await asyncio.sleep(min(900, interval * 2 ** min(failures, 5)))

    _auto_sync_task = asyncio.create_task(_loop(), name="chronicum-auto-sync")
    log.info(
        "auto_sync_started",
        mode="hybrid",
        poll_sec=interval,
        debounce_sec=max(2, min(10, int(cfg.chronicum_sync_debounce_sec or 5))),
        remote=_remote_base(),
    )
    return _auto_sync_task


async def sync_status(session: AsyncSession) -> dict[str, Any]:
    s = get_settings()
    peer_id = _remote_base() if remote_configured() else ""
    peer = None
    if peer_id:
        peer = (await session.execute(select(SyncPeerState).where(SyncPeerState.peer_id == peer_id))).scalars().first()
    return {
        "configured": remote_configured(),
        "auto": bool(s.chronicum_sync_auto),
        "mode": "hybrid",
        "interval_sec": max(20, int(s.chronicum_sync_poll_sec or 60)),
        "last_error": _last_error,
        "debounce_sec": max(2, min(10, int(s.chronicum_sync_debounce_sec or 5))),
        "dirty": _dirty,
        "busy": sync_busy(),
        "remote_url": peer_id or None,
        "signed_in": bool(load_remote_session()),
        "account": (load_remote_session() or {}).get("username") or None,
        "device_id": device_id(),
        "last_pull_cursor": peer.last_pull_cursor if peer else None,
        "last_push_cursor": getattr(peer, "last_push_cursor", None) if peer else None,
        "last_pull_at": _iso(peer.last_pull_at) if peer else None,
        "last_push_at": _iso(peer.last_push_at) if peer else None,
    }
