"""Gemini-range similarity floor for semantic candidates, and the product-title trust rule."""

from __future__ import annotations

import math
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.search as search_mod
from app.config import Settings, get_settings
from app.db import configure_sqlite_engine
from app.models import Material, ProcessingStatus, SourceType
from app.services.schema_migrate import ensure_schema
from app.services.trust import trust_score

GOOGLE_TAG = "google:gemini-embedding-001@768"


def _vec_with_cos(cos: float) -> list[float]:
    """Unit vector whose cosine with [1, 0] is `cos`."""
    return [cos, math.sqrt(1.0 - cos * cos)]


async def _seed(tmp_path: Path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'g.db'}", future=True)
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    async with factory() as session:
        session.add(
            Material(
                id="m-doc",
                source_type=SourceType.NOTE.value,
                title="Промпты для агентов",
                summary="Подборка",
                raw_text="Промпты для агентов",
                processing_status=ProcessingStatus.DONE.value,
                embedding={"model": GOOGLE_TAG, "dim": 2, "vec": [1.0, 0.0]},
            )
        )
        await session.commit()
    return engine, factory


def _fake_embedding(monkeypatch, vec: list[float]):
    async def fake(text, **kwargs):
        return {"model": GOOGLE_TAG, "dim": len(vec), "vec": vec}

    monkeypatch.setattr(search_mod, "compute_embedding", fake)


def test_google_similarity_floor_is_configurable_and_above_junk_level():
    s = Settings()
    assert s.semantic_min_sim_google == pytest.approx(0.65)
    # Calibrated on the archive: unrelated local-hash cards sit at 0.25-0.27.
    assert s.semantic_min_sim_local == pytest.approx(0.28)
    # Measured off-topic ceiling for gemini-embedding-001 on the real library was 0.558.
    assert s.semantic_min_sim_google > 0.558


@pytest.mark.asyncio
async def test_google_semantic_floor_cuts_irrelevant_query(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "google")
    get_settings.cache_clear()
    engine, factory = await _seed(tmp_path)
    try:
        async with factory() as session:
            _fake_embedding(monkeypatch, _vec_with_cos(0.56))  # "pasta carbonara" level
            assert await search_mod._semantic_candidates(session, "рецепт пасты карбонара") == {}

            _fake_embedding(monkeypatch, _vec_with_cos(0.74))  # on-topic level
            hits = await search_mod._semantic_candidates(session, "промпты для ИИ-агентов")
            assert set(hits) == {"m-doc"}
            assert hits["m-doc"][1] == pytest.approx(0.74, abs=1e-3)
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_google_semantic_floor_honours_env_override(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "google")
    monkeypatch.setenv("SEMANTIC_MIN_SIM_GOOGLE", "0.5")
    get_settings.cache_clear()
    engine, factory = await _seed(tmp_path)
    try:
        async with factory() as session:
            _fake_embedding(monkeypatch, _vec_with_cos(0.56))
            hits = await search_mod._semantic_candidates(session, "рецепт пасты карбонара")
            assert set(hits) == {"m-doc"}
    finally:
        await engine.dispose()
        get_settings.cache_clear()


def test_product_title_without_tools_is_soft_penalty_not_hard_fail():
    digest = "- Первый шаг разбора\n- Второй шаг разбора\n- Третий шаг"
    raw = "SPOKEN: " + "Объясняю как адаптировать резюме под вакансию и проверить его на ATS. " * 3
    res = trust_score(
        raw_text=raw,
        title="Как адаптировать резюме под вакансию с помощью ChatGPT",
        tools=[],
        links=[],
        digest=digest,
        evidence=[{"kind": "speech"}, {"kind": "ocr"}],
    )
    assert "product_title_without_tools" in res.reasons
    assert res.level == "review"
    assert res.score == pytest.approx(0.68)

    ungrounded_junk = trust_score(
        raw_text="",
        title="Как адаптировать резюме с помощью ChatGPT",
        tools=[],
        links=[],
        digest="",
        evidence=[],
    )
    assert ungrounded_junk.level == "weak"

def test_trust_score_tolerates_non_dict_links():
    kwargs = dict(
        raw_text="SPOKEN: " + "Показываю репозиторий на гитхаб и разбираю его устройство подробно. " * 3,
        title="Разбор репозитория",
        tools=[],
        digest="- Шаг один\n- Шаг два",
        evidence=[{"kind": "speech"}],
    )
    as_dicts = trust_score(links=[{"url": "https://github.com/acme/tool"}], **kwargs)
    as_strings = trust_score(links=["https://github.com/acme/tool"], **kwargs)
    assert as_strings.score == as_dicts.score
    assert "github_resolved" in as_strings.reasons

    mixed = trust_score(
        links=["https://github.com/acme/tool", None, 42, "", {"url": "https://x.dev", "verified": "no"}],
        **kwargs,
    )
    assert "github_resolved" in mixed.reasons
    assert "dead_links" in mixed.reasons
