"""Irrelevant queries must return nothing; on-topic ones keep working (lexical branch)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.search as search_mod
from app.config import get_settings
from app.db import configure_sqlite_engine
from app.models import Material, ProcessingStatus, SourceType
from app.search.fts5 import build_fts_query, fts5_search_ids, sync_sqlite_fts
from app.services.schema_migrate import ensure_schema


async def _make_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "irrelevant.db"
    monkeypatch.setenv("CHRONICUM_LITE", "true")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("EMBEDDING_PROVIDER", "off")
    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    return engine, factory


def _note(mid: str, title: str, raw: str) -> Material:
    return Material(
        id=mid,
        source_type=SourceType.NOTE.value,
        title=title,
        summary=title,
        raw_text=raw,
        processing_status=ProcessingStatus.DONE.value,
    )


@pytest.mark.asyncio
async def test_fts_prefix_noise_does_not_become_a_hit(tmp_path: Path, monkeypatch):
    engine, factory = await _make_db(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            session.add_all(
                [
                    _note(
                        "m-prompts",
                        "Библиотека промптов для моушн-графики",
                        "Готовые промпты. Цвета: пастельные оттенки и мягкие градиенты, шаблоны сцен.",
                    ),
                    _note("m-pasta", "Паста карбонара дома", "Рецепт пасты карбонара: яйца, гуанчале, пекорино."),
                ]
            )
            await session.commit()

            await sync_sqlite_fts(session)
            raw_ids = {
                mid
                for mid, _ in await fts5_search_ids(
                    session,
                    build_fts_query("рецепт пасты карбонара", search_mod._tokens("рецепт пасты карбонара")),
                    limit=10,
                )
            }
            assert "m-prompts" in raw_ids  # the FTS5 prefix expansion alone does let the noise in

            junk = await search_mod._sqlite_search(session, "рецепт пасты карбонара", 16)
            assert [h.material.id for h in junk] == ["m-pasta"]

            assert await search_mod.fts_search(session, "квантовая гравитация и космология") == []
            ids = [h.material.id for h in await search_mod.fts_search(session, "промпты для моушн-графики")]
            assert ids == ["m-prompts"]
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_low_coverage_lexical_hit_needs_semantic_support(tmp_path: Path, monkeypatch):
    engine, factory = await _make_db(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            session.add(
                _note(
                    "m-one-word",
                    "Заметки о кофе",
                    "Эспрессо, кофемолка и заметки про зерно, обжарку и рецепт десерта.",
                )
            )
            await session.commit()

            # 1 of 3 query terms ("рецепт") is really present, no embedding agrees -> dropped.
            assert await search_mod.fts_search(session, "рецепт пасты карбонара") == []

            # When the embedding agrees the same card is kept.
            mat = (await session.get(Material, "m-one-word"))

            async def fake_sem(*args, **kwargs):
                return {"m-one-word": (mat, 0.7)}

            monkeypatch.setattr(search_mod, "_semantic_candidates", fake_sem)
            hits = await search_mod.fts_search(session, "рецепт пасты карбонара")
            assert [h.material.id for h in hits] == ["m-one-word"]
    finally:
        await engine.dispose()
        get_settings.cache_clear()
