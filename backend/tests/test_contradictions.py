"""Contradiction search between cards: candidate pairs by embedding, verdicts from one LLM call."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import Settings
from app.db import Base
from app.models import Material
from app.services import contradictions as cx


def _card(mid: str, vec: list[float] | None, claims: list[str], **extra) -> Material:
    m = Material(id=mid, title=f"card {mid}", source_type="note", claims=claims, contradictions=[])
    m.embedding = {"model": "test", "dim": len(vec), "vec": vec} if vec else None
    for k, v in extra.items():
        setattr(m, k, v)
    return m


def test_candidate_pairs_picks_only_close_cards():
    a = _card("a", [1.0, 0.0, 0.0], ["x"])
    b = _card("b", [0.99, 0.05, 0.0], ["not x"])
    c = _card("c", [0.0, 1.0, 0.0], ["unrelated"])
    d = _card("d", None, ["no vector"])
    pairs = cx.candidate_pairs([a, b, c, d], min_sim=0.9, min_lexical=0.95)
    assert [(p[0].id, p[1].id) for p in pairs] == [("a", "b")]


def test_is_flagged_after_self_conflict_or_confirmed_contradiction():
    assert not cx.is_flagged(_card("a", None, []))
    assert cx.is_flagged(_card("a", None, [], self_conflict="сам с собой не сходится"))
    m = _card("a", None, [])
    m.contradictions = [{"with": "b", "verdict": "contradict"}]
    assert cx.is_flagged(m)


def test_card_claims_falls_back_to_summary():
    assert cx.card_claims(_card("a", None, ["один", "два"])) == ["один", "два"]
    old = _card("b", None, [], summary="Старая карточка без claims")
    assert cx.card_claims(old) == ["Старая карточка без claims"]


def test_fact_check_status_for_agents():
    assert cx.fact_check_status(_card("a", None, []))[0] == "unchecked"
    # Never compared with other cards: must not claim "no conflicts"
    m = _card("a", None, ["x"])
    assert cx.fact_check_status(m)[0] == "unchecked"
    m.contradiction_scan = {"fp": cx.claims_fingerprint(m), "at": "2026-12-20", "pairs": {}}
    assert cx.fact_check_status(m)[0] == "no_conflicts_found"
    m.claims = ["другой текст"]
    assert cx.fact_check_status(m)[0] == "unchecked"
    st, note = cx.fact_check_status(_card("a", None, ["x"], self_conflict="цена и её нет"))
    assert st == "self_conflict" and "сверить" in note
    m = _card("a", None, ["x"])
    m.contradictions = [{"with": "b", "with_title": "B", "verdict": "contradict", "claim": "цена"}]
    st, note = cx.fact_check_status(m)
    assert st == "conflict" and "B" in note and "цена" in note


def test_candidate_pairs_compares_cards_of_different_models_by_words():
    claims = ["Basalt запускает нейросети локально на видеокартах NVIDIA Blackwell"]
    a = _card("a", [1.0, 0.0], claims, title="Basalt движок")
    b = _card("b", None, claims, title="Basalt движок")
    b.embedding = {"model": "other", "dim": 3, "vec": [1.0, 0.0, 0.0]}
    c = _card("c", None, ["Рецепт борща со свёклой"], title="Борщ")
    assert [(p[0].id, p[1].id) for p in cx.candidate_pairs([a, b, c])] == [("a", "b")]


OLD = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


@pytest_asyncio.fixture
async def factory(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    cx._pair_failures.clear()
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


async def _add(factory, *cards: Material) -> None:
    async with factory() as s:
        for m in cards:
            m.processing_status = "done"
            m.updated_at = OLD
            s.add(m)
        await s.commit()


async def _get(factory, mid: str) -> Material:
    async with factory() as s:
        return (await s.execute(select(Material).where(Material.id == mid))).scalars().one()


def _fake_llm(monkeypatch, answers: list[str]) -> list[str]:
    asked: list[str] = []

    class Client:
        async def complete_text(self, system, user):
            asked.append(user)
            return answers[len(asked) - 1]

    async def run(session, fn, **kw):
        return await fn(Client())

    monkeypatch.setattr(cx, "with_llm_fallback", run)
    return asked


V = [1.0, 0.0, 0.0]


@pytest.mark.asyncio
async def test_scan_stores_confirmed_conflict_and_never_asks_again(monkeypatch, factory):
    await _add(factory, _card("a", V, ["любит кофе", "цена 100"]), _card("b", V, ["цена 150"]))
    asked = _fake_llm(
        monkeypatch,
        ['{"pairs":[{"i":0,"verdict":"contradict"}]}', '{"contradict":true,"a":2,"b":1}'],
    )
    assert await cx.scan_step(factory) == {"pending": 0, "checked": 1, "contradictions": 1}
    assert (await cx.scan_step(factory))["checked"] == 0
    assert (await cx.scan_step(factory))["checked"] == 0
    assert len(asked) == 2

    a, b = await _get(factory, "a"), await _get(factory, "b")
    assert a.contradictions[0]["with"] == "b" and a.contradictions[0]["claim"] == "«цена 100» против «цена 150»"
    assert b.contradictions[0]["claim"] == "«цена 150» против «цена 100»"
    assert cx.is_flagged(a) and cx.is_flagged(b)
    # Sync must not see scanned cards as edited
    assert a.updated_at.replace(tzinfo=timezone.utc) == OLD


@pytest.mark.asyncio
async def test_scan_drops_unconfirmed_conflict(monkeypatch, factory):
    await _add(factory, _card("a", V, ["x"]), _card("b", V, ["y"]))
    _fake_llm(monkeypatch, ['{"pairs":[{"i":0,"verdict":"contradict"}]}', '{"contradict":false}'])
    assert (await cx.scan_step(factory))["contradictions"] == 0
    await cx.scan_step(factory)
    a = await _get(factory, "a")
    assert cx.fact_check_status(a)[0] == "no_conflicts_found"


@pytest.mark.asyncio
async def test_scan_rechecks_edited_card_and_clears_old_conflict(monkeypatch, factory):
    await _add(factory, _card("a", V, ["цена 100"]), _card("b", V, ["цена 150"]))
    yes = ['{"pairs":[{"i":0,"verdict":"contradict"}]}', '{"contradict":true,"a":1,"b":1}']
    _fake_llm(monkeypatch, [*yes, '{"pairs":[{"i":0,"verdict":"agree"}]}'])
    await cx.scan_step(factory)
    async with factory() as s:
        b = (await s.execute(select(Material).where(Material.id == "b"))).scalars().one()
        b.claims = ["цена 100"]
        await s.commit()
    assert not cx.is_flagged(await _get(factory, "b"))
    assert (await cx.scan_step(factory))["checked"] == 1
    assert (await _get(factory, "a")).contradictions == []


@pytest.mark.asyncio
async def test_scan_gives_up_on_unanswered_pair_without_calling_it_checked(monkeypatch, factory):
    await _add(factory, _card("a", V, ["x"]), _card("b", V, ["y"]))
    bad = '{"pairs":[{"i":0,"verdict":"maybe"},{"i":9,"verdict":"contradict"},{"i":"zero"},5]}'
    asked = _fake_llm(monkeypatch, [bad] * 10)
    for _ in range(6):
        await cx.scan_step(factory)
    assert len(asked) == cx.MAX_PAIR_FAILURES
    assert cx.fact_check_status(await _get(factory, "a"))[0] == "unchecked"


@pytest.mark.asyncio
async def test_scan_does_not_mix_users(monkeypatch, factory):
    await _add(factory, _card("a", V, ["x"], user_id="u1"), _card("b", V, ["y"], user_id="u2"))
    asked = _fake_llm(monkeypatch, [])
    assert (await cx.scan_step(factory))["checked"] == 0
    assert asked == []


@pytest.mark.asyncio
async def test_delete_removes_conflict_from_the_other_card(monkeypatch, factory):
    from app.services.delete_material import delete_material

    await _add(factory, _card("a", V, ["цена 100"]), _card("b", V, ["цена 150"]))
    _fake_llm(monkeypatch, ['{"pairs":[{"i":0,"verdict":"contradict"}]}', '{"contradict":true,"a":1,"b":1}'])
    await cx.scan_step(factory)
    async with factory() as s:
        assert await delete_material(s, "b")
    assert (await _get(factory, "a")).contradictions == []


def test_scan_is_off_on_production_unless_asked():
    assert cx.scan_enabled(Settings(app_env="development"))
    assert not cx.scan_enabled(Settings(app_env="production"))
    assert cx.scan_enabled(Settings(app_env="production", contradiction_scan_enabled=True))
    assert not cx.scan_enabled(Settings(contradiction_scan_enabled=False))


@pytest.mark.asyncio
async def test_background_task_waits_for_ingest_and_survives_errors(monkeypatch):
    calls = []
    busy = [["job"], [], []]
    delays = []
    real_sleep = asyncio.sleep

    async def fake_step(_factory):
        calls.append(1)
        raise RuntimeError("database is locked")

    async def fake_sleep(sec):
        delays.append(sec)
        await real_sleep(3600 if len(delays) > 3 else 0)

    monkeypatch.setattr(cx, "scan_step", fake_step)
    monkeypatch.setattr("app.services.queue.active_lite_jobs", lambda: busy.pop(0))
    monkeypatch.setattr(cx.asyncio, "sleep", fake_sleep)
    task = cx.start_contradiction_scan_task(Settings())
    for _ in range(20):
        await real_sleep(0)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(calls) == 2
    assert delays == [60.0, 60.0, 300.0, 600.0]


@pytest.mark.asyncio
async def test_background_uses_its_own_groq_model_and_hides_rate_limit_from_key_pool(monkeypatch):
    from app.ai import RateLimitError

    class Groq:
        provider = "groq"
        model = "main"

        async def complete_text(self, system, user):
            raise RateLimitError("429")

    client = Groq()

    async def run(session, fn, **kw):
        return await fn(client)

    monkeypatch.setattr(cx, "with_llm_fallback", run)
    with pytest.raises(cx.ScanLimitError):
        await cx._ask_json(None, "s", "u")
    assert client.model == Settings().contradiction_groq_model != Settings().groq_llm_model
    assert not issubclass(cx.ScanLimitError, RateLimitError)
