"""Identical note text must reopen the existing card (URL-style dedup)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import Material, ProcessingStatus
from app.services.composer import run_composer
from app.services.processing import create_material
from app.services.storage import note_content_hash, normalize_note_text
from app.services.sync import apply_remote_batch
from app.services.auth import AuthContext


async def _factory(tmp_path: Path, name: str):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / name).as_posix()}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


@pytest.mark.asyncio
async def test_identical_note_text_returns_existing(tmp_path: Path):
    engine, factory = await _factory(tmp_path, "note_dedup.db")
    text = (
        "📸 Разработчик сделал бесплатную замену коробке\n\n"
        "Поиск в UniFi Protect через Keystone.\n\n"
        "https://github.com/seeARMS/keystone"
    )
    async with factory() as session:
        first = await create_material(
            session,
            source_type="note",
            note_text=text,
            content_hash=note_content_hash(text),
            title=text[:80],
            user_id="u1",
        )
        assert first.already_exists is False
        second = await create_material(
            session,
            source_type="note",
            note_text=text + "\n\n  ",  # trailing whitespace / blank lines
            content_hash=note_content_hash(text + "\n\n  "),
            title="x",
            user_id="u1",
        )
        assert second.already_exists is True
        assert second.material.id == first.material.id
        rows = list((await session.execute(select(Material))).scalars().all())
        assert len(rows) == 1
    await engine.dispose()


@pytest.mark.asyncio
async def test_composer_duplicate_note_is_already_exists(tmp_path: Path, monkeypatch):
    engine, factory = await _factory(tmp_path, "composer_dedup.db")
    enqueued: list[str] = []

    async def _enq(mid: str, force_full: bool = False):
        enqueued.append(mid)

    text = "Одна и та же заметка про Keystone и UniFi Protect."
    async with factory() as session:
        r1 = await run_composer(session, text, mode="auto", user_id="u1", enqueue_fn=_enq)
        r2 = await run_composer(
            session, f"  {text}  \n", mode="auto", user_id="u1", enqueue_fn=_enq
        )
        assert r1.already_exists is False
        assert r2.already_exists is True
        assert r2.material_id == r1.material_id
        assert r2.message in {"Уже в архиве", "Повторно в очереди"}
    await engine.dispose()


@pytest.mark.asyncio
async def test_sync_skips_second_id_with_same_content_hash(tmp_path: Path):
    engine, factory = await _factory(tmp_path, "sync_hash_dedup.db")
    text = "Дубликат через sync с другим id"
    h = note_content_hash(text)
    async with factory() as session:
        local = await create_material(
            session,
            source_type="note",
            note_text=text,
            content_hash=h,
            title="local",
            user_id="user-local",
        )
        local.material.processing_status = ProcessingStatus.DONE.value
        local.material.digest = "local-digest"
        await session.commit()

        result = await apply_remote_batch(
            session,
            AuthContext(user_id="user-local", is_admin=False),
            {
                "materials": [
                    {
                        "id": "remote-other-id",
                        "title": "remote title",
                        "source_type": "note",
                        "content_hash": h,
                        "raw_text": text,
                        "processing_status": ProcessingStatus.QUEUED.value,
                        "digest": None,
                        "updated_at": "2000-01-01T00:00:00+00:00",
                    }
                ]
            },
        )
        # Older remote loses LWW / busy skip — must not create second row.
        rows = list((await session.execute(select(Material))).scalars().all())
        assert len(rows) == 1
        assert rows[0].id == local.material.id
        assert result["materials"]["skipped"] + result["materials"]["applied"] == 1
    await engine.dispose()


def test_normalize_note_text_collapses_noise():
    a = "Hello\r\n\r\n  world  \n\n\n"
    b = "Hello\n\nworld"
    assert normalize_note_text(a) == b
    assert note_content_hash(a) == note_content_hash(b)
