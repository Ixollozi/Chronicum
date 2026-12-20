"""Tests for bidirectional sync LWW, tombstones, user remap, cursor pagination."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload

from app.db import Base
from app.models import Client, ClientMessage, Material, ProcessingStatus, SyncTombstone, Tag
from app.services.auth import AuthContext
from app.services.delete_material import delete_material
from app.services.sync import (
    apply_remote_batch,
    collect_changes_since,
    parse_cursor,
)


def _auth(user_id: str = "user-local") -> AuthContext:
    return AuthContext(user_id=user_id, is_admin=False)


async def _session_factory(tmp_path: Path, name: str = "sync.db"):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_lww_newer_wins_and_user_remap(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "lww.db")
    async with factory() as session:
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        new = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-1",
                title="local old",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                digest="local-digest",
                updated_at=old,
                created_at=old,
            )
        )
        await session.commit()

        result = await apply_remote_batch(
            session,
            _auth("user-local"),
            {
                "materials": [
                    {
                        "id": "mat-1",
                        "title": "remote new",
                        "source_type": "note",
                        "user_id": "user-remote-other",
                        "processing_status": ProcessingStatus.DONE.value,
                        "digest": "remote-digest",
                        "updated_at": new.isoformat(),
                        "created_at": old.isoformat(),
                        "tags": [{"name": "sync-tag", "status": "approved", "proposed": False}],
                    }
                ]
            },
            prefer_incoming_on_tie=True,
        )
        assert result["materials"]["applied"] == 1
        from app.models import MaterialTag

        m = (
            await session.execute(
                select(Material)
                .options(selectinload(Material.tags).selectinload(MaterialTag.tag))
                .where(Material.id == "mat-1")
            )
        ).scalars().first()
        assert m.title == "remote new"
        assert m.digest == "remote-digest"
        assert m.user_id == "user-local"  # remapped
        assert any(link.tag and link.tag.name == "sync-tag" for link in (m.tags or []))
    await engine.dispose()


@pytest.mark.asyncio
async def test_skip_apply_while_local_processing(tmp_path: Path):
    """In-flight local jobs must not be clobbered by sync (material_tags race)."""
    engine, factory = await _session_factory(tmp_path, "busy_guard.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-busy",
                title="local processing",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.PROCESSING.value,
                digest=None,
                updated_at=now - timedelta(minutes=1),
                created_at=now - timedelta(hours=1),
            )
        )
        await session.commit()
        result = await apply_remote_batch(
            session,
            _auth(),
            {
                "materials": [
                    {
                        "id": "mat-busy",
                        "title": "remote rewrite",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.QUEUED.value,
                        "digest": "remote",
                        "updated_at": (now + timedelta(minutes=5)).isoformat(),
                        "tags": [{"name": "x", "proposed": True}],
                    }
                ]
            },
        )
        assert result["materials"]["skipped"] == 1
        m = (await session.execute(select(Material).where(Material.id == "mat-busy"))).scalars().first()
        assert m.title == "local processing"
        assert m.processing_status == ProcessingStatus.PROCESSING.value
    await engine.dispose()


@pytest.mark.asyncio
async def test_skip_overwriting_done_with_queued(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "done_guard.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-done",
                title="done local",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                digest="keep-me",
                updated_at=now - timedelta(minutes=1),
                created_at=now - timedelta(hours=1),
            )
        )
        await session.commit()
        result = await apply_remote_batch(
            session,
            _auth(),
            {
                "materials": [
                    {
                        "id": "mat-done",
                        "title": "queued remote",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.QUEUED.value,
                        "digest": None,
                        "updated_at": (now + timedelta(minutes=5)).isoformat(),
                    }
                ]
            },
        )
        assert result["materials"]["skipped"] == 1
        m = (await session.execute(select(Material).where(Material.id == "mat-done"))).scalars().first()
        assert m.title == "done local"
        assert m.digest == "keep-me"
        assert m.processing_status == ProcessingStatus.DONE.value
    await engine.dispose()


@pytest.mark.asyncio
async def test_stale_tombstone_does_not_delete_newer_material(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "stale_tomb.db")
    async with factory() as session:
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        new = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-keep",
                title="newer live",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                digest="keep",
                updated_at=new,
                created_at=old,
            )
        )
        await session.commit()
        result = await apply_remote_batch(
            session,
            _auth(),
            {
                "tombstones": [
                    {
                        "entity_type": "material",
                        "entity_id": "mat-keep",
                        "deleted_at": old.isoformat(),
                    }
                ]
            },
        )
        assert result["tombstones"]["skipped"] == 1
        m = (await session.execute(select(Material).where(Material.id == "mat-keep"))).scalars().first()
        assert m is not None
        assert m.title == "newer live"
        assert (await session.execute(select(SyncTombstone))).scalars().first() is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_batch_newer_material_beats_older_tombstone(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "batch_conflict.db")
    async with factory() as session:
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        new = datetime.now(timezone.utc)
        result = await apply_remote_batch(
            session,
            _auth(),
            {
                "materials": [
                    {
                        "id": "mat-race",
                        "title": "resurrected",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.DONE.value,
                        "digest": "alive",
                        "updated_at": new.isoformat(),
                        "created_at": old.isoformat(),
                        "tags": [],
                    }
                ],
                "tombstones": [
                    {
                        "entity_type": "material",
                        "entity_id": "mat-race",
                        "deleted_at": old.isoformat(),
                    }
                ],
            },
        )
        assert result["materials"]["applied"] == 1
        assert result["tombstones"]["applied"] == 0
        m = (await session.execute(select(Material).where(Material.id == "mat-race"))).scalars().first()
        assert m is not None
        assert m.digest == "alive"
    await engine.dispose()


@pytest.mark.asyncio
async def test_partial_payload_preserves_local_fields(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "partial.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-partial",
                title="full local",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                digest="local-digest",
                summary="local-summary",
                updated_at=now - timedelta(minutes=5),
                created_at=now - timedelta(hours=1),
            )
        )
        await session.commit()
        await apply_remote_batch(
            session,
            _auth(),
            {
                "materials": [
                    {
                        "id": "mat-partial",
                        "title": "remote title",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.DONE.value,
                        "digest": None,
                        "summary": None,
                        "updated_at": now.isoformat(),
                    }
                ]
            },
        )
        m = (await session.execute(select(Material).where(Material.id == "mat-partial"))).scalars().first()
        assert m.title == "remote title"
        assert m.digest == "local-digest"
        assert m.summary == "local-summary"
    await engine.dispose()


@pytest.mark.asyncio
async def test_collect_does_not_export_material_and_tombstone_together(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "export_dedupe.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-dup",
                title="live",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=now,
                created_at=now - timedelta(hours=1),
            )
        )
        session.add(
            SyncTombstone(
                entity_type="material",
                entity_id="mat-dup",
                user_id="user-local",
                deleted_at=now - timedelta(minutes=10),
            )
        )
        await session.commit()
        batch = await collect_changes_since(session, _auth(), since=None, limit=50)
        ids = {m["id"] for m in batch["materials"]}
        tomb_ids = {t["entity_id"] for t in batch["tombstones"] if t["entity_type"] == "material"}
        assert "mat-dup" in ids
        assert "mat-dup" not in tomb_ids
    await engine.dispose()


@pytest.mark.asyncio
async def test_tombstone_deletes_and_records(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "tomb.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-del",
                title="gone",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=now,
                created_at=now,
            )
        )
        await session.commit()
        ok = await delete_material(session, "mat-del")
        assert ok is True
        tombs = list((await session.execute(select(SyncTombstone))).scalars().all())
        assert len(tombs) == 1
        assert tombs[0].entity_type == "material"
        assert tombs[0].entity_id == "mat-del"

        # Recreate then apply remote tombstone
        session.add(
            Material(
                id="mat-del",
                title="resurrected",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=now,
                created_at=now,
            )
        )
        await session.commit()
        await apply_remote_batch(
            session,
            _auth(),
            {
                "tombstones": [
                    {
                        "entity_type": "material",
                        "entity_id": "mat-del",
                        "deleted_at": (now + timedelta(minutes=1)).isoformat(),
                    }
                ]
            },
        )
        assert (await session.execute(select(Material).where(Material.id == "mat-del"))).scalars().first() is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_client_messages_sync_and_cursor(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "client.db")
    async with factory() as session:
        t0 = datetime.now(timezone.utc) - timedelta(days=1)
        t1 = datetime.now(timezone.utc)
        c = Client(
            id="cli-1",
            user_id="user-local",
            display_name="Sam",
            updated_at=t1,
            created_at=t0,
        )
        session.add(c)
        session.add(
            ClientMessage(
                id="msg-1",
                client_id="cli-1",
                body="hello",
                created_at=t1,
            )
        )
        session.add(
            Material(
                id="mat-old",
                title="old",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=t0,
                created_at=t0,
            )
        )
        session.add(
            Material(
                id="mat-new",
                title="new",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=t1,
                created_at=t1,
            )
        )
        await session.commit()

        page = await collect_changes_since(session, _auth(), since=None, limit=10)
        assert len(page["clients"]) == 1
        assert page["clients"][0]["messages"][0]["body"] == "hello"
        assert page["next_cursor"]
        since_dt, since_id = parse_cursor(page["next_cursor"])
        assert since_dt is not None

        page2 = await collect_changes_since(session, _auth(), since=page["next_cursor"], limit=10)
        assert page2["materials"] == []
        assert page2["clients"] == []

        # Pull only newer than t0
        cursor = f"{t0.isoformat()}|mat-old"
        page3 = await collect_changes_since(session, _auth(), since=cursor, limit=10)
        ids = {m["id"] for m in page3["materials"]}
        assert "mat-new" in ids
        assert "mat-old" not in ids
    await engine.dispose()


@pytest.mark.asyncio
async def test_mark_local_change_debounces(monkeypatch):
    import app.services.sync as sync_svc

    calls: list[str] = []

    async def _fake_once():
        calls.append("run")
        return {"ok": True}

    monkeypatch.setattr(sync_svc, "remote_configured", lambda: True)
    monkeypatch.setattr(sync_svc, "run_auto_sync_once", _fake_once)

    class _S:
        chronicum_sync_auto = True
        chronicum_sync_debounce_sec = 2

    monkeypatch.setattr(sync_svc, "get_settings", lambda: _S())
    sync_svc._dirty = False
    sync_svc._dirty_reason = ""
    sync_svc._debounce_task = None

    sync_svc.mark_local_change("a")
    sync_svc.mark_local_change("b")
    assert sync_svc._dirty is True
    await asyncio.sleep(2.3)
    assert calls == ["run"]
    assert sync_svc._dirty is False


@pytest.mark.asyncio
async def test_stale_incoming_skipped(tmp_path: Path):
    engine, factory = await _session_factory(tmp_path, "stale.db")
    async with factory() as session:
        now = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-2",
                title="fresh local",
                source_type="note",
                user_id="user-local",
                processing_status=ProcessingStatus.DONE.value,
                updated_at=now,
                created_at=now,
            )
        )
        await session.commit()
        result = await apply_remote_batch(
            session,
            _auth(),
            {
                "materials": [
                    {
                        "id": "mat-2",
                        "title": "stale remote",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.DONE.value,
                        "updated_at": (now - timedelta(hours=3)).isoformat(),
                    }
                ]
            },
        )
        assert result["materials"]["skipped"] == 1
        m = (await session.execute(select(Material).where(Material.id == "mat-2"))).scalars().first()
        assert m.title == "fresh local"
    await engine.dispose()


@pytest.mark.asyncio
async def test_admin_sync_never_wipes_user_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Admin/auto-sync must preserve ownership — null user_id hides cards in Google UI."""
    monkeypatch.setenv("CHRONICUM_DEFAULT_OWNER_USER_ID", "owner-default")
    # The developer's PC may be signed in to the server: do not read that session file.
    monkeypatch.setattr("app.services.sync.load_remote_session", lambda: None)
    from app.config import get_settings

    get_settings.cache_clear()

    engine, factory = await _session_factory(tmp_path, "admin_owner.db")
    admin = AuthContext(user_id="owner-default", is_admin=True)
    async with factory() as session:
        old = datetime.now(timezone.utc) - timedelta(hours=1)
        new = datetime.now(timezone.utc)
        session.add(
            Material(
                id="mat-owned",
                title="local owned",
                source_type="instagram",
                user_id="user-google",
                processing_status=ProcessingStatus.DONE.value,
                digest="local",
                updated_at=old,
                created_at=old,
            )
        )
        await session.commit()

        # Pull newer remote payload without user_id — must keep local owner.
        result = await apply_remote_batch(
            session,
            admin,
            {
                "materials": [
                    {
                        "id": "mat-owned",
                        "title": "remote update",
                        "source_type": "instagram",
                        "processing_status": ProcessingStatus.DONE.value,
                        "digest": "remote",
                        "updated_at": new.isoformat(),
                        "created_at": old.isoformat(),
                    }
                ]
            },
            prefer_incoming_on_tie=True,
        )
        assert result["materials"]["applied"] == 1
        m = (await session.execute(select(Material).where(Material.id == "mat-owned"))).scalars().first()
        assert m.title == "remote update"
        assert m.user_id == "user-google"

        # Brand-new material under admin with incoming user_id — stamp from payload.
        result2 = await apply_remote_batch(
            session,
            admin,
            {
                "materials": [
                    {
                        "id": "mat-new",
                        "title": "from peer",
                        "source_type": "note",
                        "user_id": "user-google",
                        "processing_status": ProcessingStatus.DONE.value,
                        "updated_at": new.isoformat(),
                        "created_at": new.isoformat(),
                    }
                ]
            },
            prefer_incoming_on_tie=True,
        )
        assert result2["materials"]["applied"] == 1
        m2 = (await session.execute(select(Material).where(Material.id == "mat-new"))).scalars().first()
        assert m2.user_id == "user-google"

        # Brand-new with no user_id — fall back to default owner (not NULL).
        result3 = await apply_remote_batch(
            session,
            AuthContext(user_id=None, is_admin=True),
            {
                "materials": [
                    {
                        "id": "mat-orphan-guard",
                        "title": "no uid",
                        "source_type": "note",
                        "processing_status": ProcessingStatus.QUEUED.value,
                        "updated_at": new.isoformat(),
                        "created_at": new.isoformat(),
                    }
                ]
            },
            prefer_incoming_on_tie=True,
        )
        assert result3["materials"]["applied"] == 1
        m3 = (
            await session.execute(select(Material).where(Material.id == "mat-orphan-guard"))
        ).scalars().first()
        assert m3.user_id == "owner-default"
    await engine.dispose()
    get_settings.cache_clear()
