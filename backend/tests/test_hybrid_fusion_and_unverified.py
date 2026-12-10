"""Hybrid fusion (normalised lexical + semantic), coverage floors, rescued weak cards, trust tweaks."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.search as search_mod
from app.config import get_settings
from app.db import configure_sqlite_engine
from app.models import Material, ProcessingStatus, SourceType
from app.search import SearchHit
from app.search.answer_filter import (
    MAX_UNVERIFIED_HITS,
    filter_weak_hits,
    format_unverified_note,
)
from app.services.schema_migrate import ensure_schema
from app.services.trust import trust_score


async def _make_db(tmp_path: Path, monkeypatch):
    db_path = tmp_path / "fusion.db"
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
async def test_semantic_best_match_beats_lexical_only_noise_and_coverage_is_kept(tmp_path, monkeypatch):
    engine, factory = await _make_db(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            session.add_all(
                [
                    _note("m-lex", "Промпты агентов: большая подборка", "Промпты агентов, агентов и снова промпты."),
                    _note("m-sem", "Репозиторий с промптами под роли", "Готовые наборы для ролей и задач."),
                ]
            )
            await session.commit()
            sem_mat = await session.get(Material, "m-sem")

            async def fake_sem(*args, **kwargs):
                return {"m-sem": (sem_mat, 0.78)}

            monkeypatch.setattr(search_mod, "_semantic_candidates", fake_sem)
            hits = await search_mod.fts_search(session, "промпты для ИИ-агентов", limit=8)
            by_id = {h.material.id: h for h in hits}
            assert [h.material.id for h in hits] == ["m-sem", "m-lex"]
            assert by_id["m-lex"].coverage == pytest.approx(1.0)
            assert 0.0 < by_id["m-sem"].coverage < 1.0
            assert by_id["m-sem"].sim == pytest.approx(0.78)
            assert by_id["m-lex"].lex_pos == 1
            assert all(0.0 <= h.rank <= 1.0 for h in hits)
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_long_queries_need_higher_lexical_coverage(tmp_path, monkeypatch):
    engine, factory = await _make_db(tmp_path, monkeypatch)
    try:
        async with factory() as session:
            session.add(_note("m-pasta", "Паста", "Рецепт пасты дома без лишних слов."))
            await session.commit()
            # Calibrated floors: short queries need 0.7 coverage, 4+ term queries need 0.8.
            # 2 of 3 terms (0.67) no longer pass; all 3 terms do.
            partial = await search_mod.fts_search(session, "рецепт пасты карбонара")
            full = await search_mod.fts_search(session, "рецепт пасты дома")
            four = await search_mod.fts_search(session, "рецепт пасты карбонара гуанчале")
            assert partial == []
            assert [h.material.id for h in full] == ["m-pasta"]
            assert four == []
    finally:
        await engine.dispose()
        get_settings.cache_clear()


def _hit(title: str, *, trust: str, conf: float, sim=0.0, lex_pos=None, coverage=1.0, rank=0.5):
    mat = SimpleNamespace(
        id=title, title=title, trust_level=trust, analysis_confidence=conf, summary="", main_idea="",
        digest="", tools=[], source_url=None,
    )
    return SearchHit(material=mat, rank=rank, coverage=coverage, sim=sim, lex_pos=lex_pos)


def test_filter_weak_hits_keeps_relevant_weak_cards_as_unverified():
    strong = _hit("strong", trust="mcp_safe", conf=0.9)
    by_sim = _hit("by-sim", trust="weak", conf=0.25, sim=0.8, lex_pos=9, coverage=0.2)
    by_lex = _hit("by-lex", trust="weak", conf=0.5, lex_pos=2, coverage=1.0)
    extra = _hit("extra", trust="weak", conf=0.5, sim=0.9)
    kept, dropped = filter_weak_hits([strong, by_sim, by_lex, extra], limit=8)
    assert [h.material.id for h in kept] == ["strong", "by-sim", "by-lex"]
    assert [h.material.id for h in dropped] == ["extra"]
    assert MAX_UNVERIFIED_HITS == 2
    assert not strong.unverified and by_sim.unverified and by_lex.unverified
    note = format_unverified_note(kept)
    assert "Не проверено" in note and "[2] by-sim" in note and "[3] by-lex" in note
    assert "strong" not in note


def test_filter_weak_hits_still_drops_irrelevant_or_unreliable_weak_cards():
    # carbonara-like: lexical top-1 but the card is barely analysed and has no embedding support
    lexical_only = _hit("alice", trust="weak", conf=0.15, lex_pos=1, coverage=1.0)
    partial = _hit("partial", trust="weak", conf=0.6, lex_pos=1, coverage=0.5)
    unreliable = _hit("junk", trust="weak", conf=0.1, sim=0.9, lex_pos=1)
    deep = _hit("deep", trust="weak", conf=0.6, lex_pos=7, coverage=1.0)
    kept, dropped = filter_weak_hits([lexical_only, partial, unreliable, deep], limit=8)
    assert kept == []
    assert len(dropped) == 4
    assert format_unverified_note(kept) == ""


@pytest.mark.asyncio
async def test_answer_question_mentions_unverified_sources(tmp_path, monkeypatch):
    engine, factory = await _make_db(tmp_path, monkeypatch)
    try:
        weak = _hit("CVGen", trust="weak", conf=0.5, sim=0.75, lex_pos=1)
        ok = _hit("7 фишек", trust="mcp_safe", conf=0.9, sim=0.79, lex_pos=2)

        async def fake_fts(*args, **kwargs):
            return [weak, ok]

        async def fake_llm(session, fn):
            return "Ответ про резюме. Sources: [1] CVGen [2] 7 фишек — id=x"

        async def fake_ready(session):
            return True

        monkeypatch.setattr(search_mod, "fts_search", fake_fts)
        monkeypatch.setattr("app.ai.with_llm_fallback", fake_llm)
        monkeypatch.setattr("app.services.key_pool.any_provider_ready", fake_ready)
        async with factory() as session:
            answer, mats = await search_mod.answer_question(session, "резюме для ATS")
        assert [m.title for m in mats] == ["CVGen", "7 фишек"]
        assert "Не проверено: [1] CVGen" in answer
        assert "7 фишек." not in answer.split("Не проверено")[1]
    finally:
        await engine.dispose()
        get_settings.cache_clear()


_OCR_RAW = "[Слайд 1] [OCR] 10 GitHub-проектов для анимации"
_GH_LINKS = [
    {"url": f"https://github.com/owner{i}/repo{i}", "verified": "yes", "source": "llm"} for i in range(3)
]


def test_ocr_card_with_three_verified_links_is_not_weak():
    base = dict(raw_text=_OCR_RAW, title="Проекты для анимации", tools=[], digest="", evidence=[{"kind": "caption"}])
    assert trust_score(**base, links=[]).level == "weak"
    res = trust_score(**base, links=_GH_LINKS)
    assert res.level == "review"
    assert "ocr_verified_links" in res.reasons
    assert res.score >= 0.55


def test_ocr_floor_needs_ocr_evidence_enough_links_and_no_hard_fail():
    text_card = dict(raw_text="10 GitHub-проектов для анимации", title="Проекты для анимации", tools=[],
                     digest="", evidence=[{"kind": "text"}])
    assert trust_score(**text_card, links=_GH_LINKS).level == "weak"
    ocr_card = dict(raw_text=_OCR_RAW, title="Проекты для анимации", tools=[], digest="", evidence=[{"kind": "caption"}])
    assert trust_score(**ocr_card, links=_GH_LINKS[:2]).level == "weak"
    chrome = dict(ocr_card, tools=["Create PR"])
    assert trust_score(**chrome, links=_GH_LINKS).level == "weak"


def test_unknown_and_tracker_links_do_not_count_as_dead():
    base = dict(raw_text="Обычный текст про сервис и его возможности, достаточно длинный для spoken-блока.",
                title="Сервис", tools=[], digest="", evidence=[{"kind": "text"}])
    clean = trust_score(**base, links=[])
    with_unknown = trust_score(**base, links=[{"url": "https://tglink.io/abc?erid=2W5z", "verified": "unknown"}])
    with_dead_tracker = trust_score(
        **base,
        links=[
            {"url": "https://tglink.io/abc?erid=2W5z", "verified": "no"},
            {"url": "https://example.com/page?fbclid=XYZ", "verified": "no"},
        ],
    )
    with_dead_real = trust_score(**base, links=[{"url": "https://example.com/gone", "verified": "no"}])
    assert with_unknown.score == clean.score
    assert "dead_links" not in with_dead_tracker.reasons
    assert with_dead_tracker.score == clean.score
    assert "dead_links" in with_dead_real.reasons
    assert with_dead_real.score < clean.score
