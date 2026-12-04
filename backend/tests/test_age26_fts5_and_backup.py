"""Tests for AGE-26: SQLite FTS5 (BM25), unbounded _semantic_candidates, long-text indexing, and auto-backup."""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings, get_settings
from app.db import configure_sqlite_engine
from app.models import Base, Category, Material, ProcessingStatus, SourceType
from app.search import _semantic_candidates, fts_search
from app.search.embeddings import compute_embedding, local_embed_text
from app.search.fts5 import sync_sqlite_fts
from app.services.backup import backup_sqlite_db, resolve_sqlite_db_path, run_auto_backup_once
from app.services.schema_migrate import ensure_schema


async def _make_db(tmp_path: Path, name: str = "age26.db"):
    db_path = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return db_path, engine, factory


@pytest.mark.asyncio
async def test_age26_fts5_migration_is_idempotent_and_cleans_deletes(tmp_path: Path):
    _, engine, factory = await _make_db(tmp_path, "idem.db")
    try:
        async with factory() as session:
            m1 = Material(
                id="m-keep",
                source_type=SourceType.NOTE.value,
                title="Асинхронные очереди в Python",
                summary="Практика работы с asyncio",
                raw_text="Детальный разбор очередей и воркеров.",
                processing_status=ProcessingStatus.DONE.value,
            )
            m2 = Material(
                id="m-del",
                source_type=SourceType.NOTE.value,
                title="Временный материал",
                summary="Будет удалён",
                raw_text="Уникальноесловодляудаления",
                processing_status=ProcessingStatus.DONE.value,
            )
            session.add_all([m1, m2])
            await session.commit()

        # First migration pass populates FTS5
        async with engine.begin() as conn:
            await ensure_schema(conn)
            stats1 = await sync_sqlite_fts(conn)
            assert stats1["indexed"] == 0  # ensure_schema already synced both

        # Second migration pass must be a clean no-op
        async with engine.begin() as conn:
            await ensure_schema(conn)
            stats2 = await sync_sqlite_fts(conn)
            assert stats2 == {"indexed": 0, "removed": 0}

            cnt = (await conn.execute(text("SELECT count(*) FROM materials_fts"))).scalar_one()
            assert cnt == 2

        # Deleting a material triggers FTS5 cleanup automatically
        async with factory() as session:
            await session.execute(delete(Material).where(Material.id == "m-del"))
            await session.commit()

            rem_fts = (
                await session.execute(
                    text("SELECT count(*) FROM materials_fts WHERE material_id = 'm-del'")
                )
            ).scalar_one()
            rem_meta = (
                await session.execute(
                    text("SELECT count(*) FROM materials_fts_meta WHERE material_id = 'm-del'")
                )
            ).scalar_one()
            assert rem_fts == 0
            assert rem_meta == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_age26_fts5_bm25_no_120_limit_and_long_text_indexing(tmp_path: Path, monkeypatch):
    db_path, engine, factory = await _make_db(tmp_path, "fts_long.db")
    monkeypatch.setenv("CHRONICUM_LITE", "true")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    get_settings.cache_clear()

    try:
        async with factory() as session:
            cat = Category(name="Программирование")
            session.add(cat)
            await session.flush()

            # Insert 135 distractor materials (> old LIMIT 120)
            distractors = [
                Material(
                    id=f"dist-{i:03d}",
                    source_type=SourceType.NOTE.value,
                    title=f"Обычная заметка номер {i}",
                    summary="Повседневные наблюдения без ключевого термина",
                    raw_text=f"Текст заметки {i} про организацию работы и тайм-менеджмент.",
                    category_id=cat.id,
                    processing_status=ProcessingStatus.DONE.value,
                    usefulness_score=5,
                )
                for i in range(135)
            ]

            # Long document (24k+ chars) where target keyword appears only near offset 21,000
            filler = ("Базовое описание архитектурных паттернов и модулей системы. " * 400)[:21000]
            long_doc = Material(
                id="m-long-tail",
                source_type=SourceType.ARTICLE.value,
                title="Большой технический справочник",
                summary="Подробное руководство по бэкенду",
                raw_text=filler + "\n\nВ разделе оптимизации применяется кастомный протокол КвантумШардинг для БД.",
                category_id=cat.id,
                processing_status=ProcessingStatus.DONE.value,
                usefulness_score=7,
            )

            # Title match should outrank body-only match via BM25 weights
            title_doc = Material(
                id="m-bm25-title",
                source_type=SourceType.ARTICLE.value,
                title="Протокол КвантумШардинг на практике",
                summary="Краткий обзор",
                raw_text="Разбор внедрения.",
                category_id=cat.id,
                processing_status=ProcessingStatus.DONE.value,
                usefulness_score=6,
            )

            session.add_all(distractors + [long_doc, title_doc])
            await session.commit()

            hits = await fts_search(session, "КвантумШардинг", limit=10)
            hit_ids = [h.material.id for h in hits]
            assert "m-bm25-title" in hit_ids
            assert "m-long-tail" in hit_ids
            assert hit_ids[0] == "m-bm25-title"
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_age26_semantic_candidates_scans_beyond_400(tmp_path: Path, monkeypatch):
    db_path, engine, factory = await _make_db(tmp_path, "sem_all.db")
    monkeypatch.setenv("CHRONICUM_LITE", "true")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "local")
    get_settings.cache_clear()

    try:
        async with factory() as session:
            base_time = datetime(2026, 1, 1, tzinfo=timezone.utc)
            filler_vec = local_embed_text("рецепт домашнего хлеба и выпечки закваски")
            target_text = "оптимизация postgresql индексы explain analyze sql запросы"
            target_vec = local_embed_text(target_text)

            # Oldest item (index 0 out of 420) — would be missed by old scan_limit=400!
            target = Material(
                id="m-oldest-target",
                source_type=SourceType.NOTE.value,
                title="Оптимизация PostgreSQL индексов",
                summary="Ускорение SQL запросов через EXPLAIN ANALYZE",
                raw_text=target_text,
                processing_status=ProcessingStatus.DONE.value,
                created_at=base_time,
                embedding={"model": "local-hash-v1", "dim": len(target_vec), "vec": target_vec},
            )
            rows = [target]
            for i in range(1, 420):
                rows.append(
                    Material(
                        id=f"filler-{i:03d}",
                        source_type=SourceType.NOTE.value,
                        title=f"Хлеб и выпечка {i}",
                        summary="Кулинария",
                        raw_text="домашний хлеб закваска",
                        processing_status=ProcessingStatus.DONE.value,
                        created_at=base_time + timedelta(minutes=i),
                        embedding={"model": "local-hash-v1", "dim": len(filler_vec), "vec": filler_vec},
                    )
                )
            session.add_all(rows)
            await session.commit()

            sem = await _semantic_candidates(
                session, "ускорение sql запросов postgresql индексами", limit=5
            )
            assert "m-oldest-target" in sem
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_age26_sqlite_auto_backup_and_rotation(tmp_path: Path):
    db_path = tmp_path / "chronicum.db"
    backup_dir = tmp_path / "backups"

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        conn.execute("INSERT INTO items VALUES (1, 'hello')")
        conn.commit()
    finally:
        conn.close()

    # Create first backup
    b1 = backup_sqlite_db(db_path, backup_dir, keep=2, min_interval_sec=3600, force=False)
    assert b1 is not None
    assert b1.exists()
    bconn = sqlite3.connect(str(b1))
    try:
        assert bconn.execute("SELECT name FROM items WHERE id = 1").fetchone()[0] == "hello"
    finally:
        bconn.close()

    # Non-forced call within min_interval_sec should skip
    skipped = backup_sqlite_db(db_path, backup_dir, keep=2, min_interval_sec=3600, force=False)
    assert skipped is None

    # Forced calls trigger rotation (keep=2)
    b2 = backup_sqlite_db(db_path, backup_dir, keep=2, force=True)
    os.utime(b1, (1000, 1000))
    os.utime(b2, (2000, 2000))
    b3 = backup_sqlite_db(db_path, backup_dir, keep=2, force=True)
    assert b3 is not None

    kept_files = sorted(p.name for p in backup_dir.glob("chronicum_auto_*.db"))
    assert len(kept_files) == 2
    assert b1.name not in kept_files

    # Async wrapper respects Settings
    cfg = Settings(
        chronicum_lite=True,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
    )
    assert resolve_sqlite_db_path(cfg.database_url) == db_path
    b4 = await run_auto_backup_once(cfg, backup_dir=backup_dir, keep=2, force=True)
    assert b4 is not None and b4.exists()
