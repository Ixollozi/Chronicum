"""Gemini fact check: search vs memory mode, cache, errors."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db import Base
from app.models import Material
from app.services import fact_check as fc
from app.services.contradictions import fact_check_status

OLD = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
SRC = [{"title": "python.org", "url": "https://python.org"}]


def _answer(*verdicts: str) -> str:
    rows = ",".join(f'{{"i":{i},"verdict":"{v}","note":"потому."}}' for i, v in enumerate(verdicts))
    return f'{{"claims":[{rows}]}}'


@pytest_asyncio.fixture
async def session(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    fc._search_paused.clear()
    fc._in_progress.clear()

    async def keys(_s, provider, **kw):
        return [SimpleNamespace(id="env:google", api_key="k1")] if provider == "google" else []

    marks: list[bool] = []

    async def mark(_s, _id, *, ok, error=None):
        marks.append(ok)

    monkeypatch.setattr(fc, "acquire_keys", keys)
    monkeypatch.setattr(fc, "mark_key_result", mark)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        s.marks = marks
        yield s
    await engine.dispose()


async def _card(session, claims=("факт один", "факт два"), **kw) -> Material:
    m = Material(id="m", title="T", source_type="note", claims=list(claims), updated_at=OLD, **kw)
    session.add(m)
    await session.commit()
    return m


def _gemini(monkeypatch, search=None, model=None) -> list[bool]:
    calls: list[bool] = []

    async def gen(_key, _prompt, *, search: bool):
        calls.append(search)
        res = on_search if search else model
        if isinstance(res, Exception):
            raise res
        return res

    on_search = search
    monkeypatch.setattr(fc, "_generate", gen)
    return calls


@pytest.mark.asyncio
async def test_search_result_is_saved_and_reused(session, monkeypatch):
    m = await _card(session)
    calls = _gemini(monkeypatch, search=(_answer("confirmed", "confirmed"), SRC))
    await fc.check_facts(session, m)
    await fc.check_facts(session, m)
    assert calls == [True]
    assert fact_check_status(m)[0] == "verified"
    await fc.check_facts(session, m, force=True)
    assert calls == [True, True]

    session.expunge_all()
    saved = (await session.execute(select(Material))).scalars().one()
    assert saved.fact_check_result["sources"] == SRC
    assert saved.updated_at.replace(tzinfo=timezone.utc) == OLD
    saved.claims = ["новый текст"]
    assert fc.current_result(saved) is None
    assert fact_check_status(saved)[0] == "unchecked"


@pytest.mark.asyncio
async def test_refuted_and_partial_statuses(session, monkeypatch):
    m = await _card(session)
    _gemini(monkeypatch, search=(_answer("confirmed", "refuted"), SRC))
    await fc.check_facts(session, m)
    status, note = fact_check_status(m)
    assert status == "disputed" and "факт два" in note
    _gemini(monkeypatch, search=(_answer("confirmed"), SRC))
    await fc.check_facts(session, m, force=True)
    assert fact_check_status(m)[0] == "partly_verified"


@pytest.mark.asyncio
async def test_no_search_quota_falls_back_to_memory_and_is_not_called_a_check(session, monkeypatch):
    m = await _card(session)
    calls = _gemini(monkeypatch, search=fc.ProviderHTTPError(429, "quota"), model=(_answer("confirmed", "refuted"), []))
    await fc.check_facts(session, m)
    assert m.fact_check_result["mode"] == "model"
    assert fact_check_status(m)[0] == "unchecked"
    assert session.marks == [True]  # the key itself still works
    await fc.check_facts(session, m, force=True)
    assert calls == [True, False, False]  # search is paused, no pointless request


@pytest.mark.asyncio
async def test_answer_without_sources_is_not_verified(session, monkeypatch):
    m = await _card(session)
    _gemini(monkeypatch, search=(_answer("confirmed", "confirmed"), []), model=(_answer("confirmed", "confirmed"), []))
    await fc.check_facts(session, m)
    assert fact_check_status(m)[0] == "unchecked"


@pytest.mark.asyncio
async def test_memory_hint_does_not_replace_search_result(session, monkeypatch):
    m = await _card(session)
    _gemini(monkeypatch, search=(_answer("confirmed", "confirmed"), SRC))
    await fc.check_facts(session, m)
    _gemini(monkeypatch, search=fc.ProviderHTTPError(429, ""), model=(_answer("unclear", "unclear"), []))
    with pytest.raises(ValueError, match="прошлую проверку"):
        await fc.check_facts(session, m, force=True)
    assert fact_check_status(m)[0] == "verified"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "text"),
    [
        (fc.ProviderHTTPError(429, ""), "лимит"),
        (fc.ProviderHTTPError(401, ""), "отклонил ключ"),
        (fc.ProviderHTTPError(503, ""), "перегружен"),
        (httpx.ConnectTimeout("x"), "Нет связи"),
        (("не json", []), "непонятно"),
        (('{"claims":"x"}', []), "непонятно"),
    ],
)
async def test_errors_are_readable_and_nothing_is_saved(session, monkeypatch, error, text):
    m = await _card(session)
    _gemini(monkeypatch, search=error, model=error)
    with pytest.raises(ValueError, match=text):
        await fc.check_facts(session, m)
    assert m.fact_check_result is None
    assert not fc._in_progress


@pytest.mark.asyncio
async def test_no_key_and_no_facts(session, monkeypatch):
    m = await _card(session, claims=())
    with pytest.raises(ValueError, match="нет фактов"):
        await fc.check_facts(session, m)

    async def none(_s, _p, **kw):
        return []

    monkeypatch.setattr(fc, "acquire_keys", none)
    m.claims = ["x"]
    with pytest.raises(ValueError, match="Добавь ключ"):
        await fc.check_facts(session, m)


def test_old_card_summary_is_split_into_facts():
    m = Material(title="T", summary="Первое предложение тут. Второе предложение тоже! Да.")
    assert fc.facts_to_check(m) == ["Первое предложение тут.", "Второе предложение тоже!"]


@pytest.mark.asyncio
async def test_generate_request_and_sources(monkeypatch):
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"], seen["key"], seen["body"] = str(req.url), req.headers["x-goog-api-key"], req.content.decode()
        chunks = [{"web": {"uri": "https://a.b", "title": "A"}}, {"web": {"uri": "javascript:alert(1)"}}, {}]
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "hi"}]}, "groundingMetadata": {"groundingChunks": chunks}}]},
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(fc.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    assert await fc._generate("secret", "p", search=True) == ("hi", [{"title": "A", "url": "https://a.b"}])
    assert "google_search" in seen["body"] and seen["key"] == "secret" and "secret" not in seen["url"]


@pytest.mark.asyncio
async def test_generate_retries_when_gemini_is_overloaded(monkeypatch):
    codes = [503, 503, 200]

    def handler(_req: httpx.Request) -> httpx.Response:
        code = codes.pop(0)
        return httpx.Response(code, json={"candidates": [{"content": {"parts": [{"text": "ok"}]}}]})

    async def no_sleep(_sec):
        return None

    real = httpx.AsyncClient
    monkeypatch.setattr(fc.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(fc.asyncio, "sleep", no_sleep)
    assert (await fc._generate("k", "p", search=False))[0] == "ok"
    assert codes == []


GROQ_TOOLS = [
    {"type": "browser_search", "search_results": {"results": [{"title": "Hit", "url": "https://hit.com"}, {"title": "Page", "url": "https://page.com"}]}},
    {"type": "browser.open", "search_results": {"results": [{"title": "page.com - viewing lines [0 - 4] of 4", "url": "https://page.com"}]}},
    {"type": "function", "search_results": None},
]


def _with_groq(monkeypatch, n: int = 1) -> None:
    async def keys(_s, provider, **kw):
        if provider == "groq":
            return [SimpleNamespace(id=i, api_key=f"g{i}") for i in range(n)]
        return [SimpleNamespace(id="env:google", api_key="k1")]

    monkeypatch.setattr(fc, "acquire_keys", keys)


def _groq(monkeypatch, *answers) -> list[str]:
    calls: list[str] = []
    queue = list(answers)

    async def search(key, _prompt):
        calls.append(key)
        res = queue.pop(0)
        if isinstance(res, Exception):
            raise res
        return res

    monkeypatch.setattr(fc, "_groq_search", search)
    return calls


@pytest.mark.asyncio
async def test_groq_search_goes_first(session, monkeypatch):
    m = await _card(session)
    _with_groq(monkeypatch)
    google = _gemini(monkeypatch)
    _groq(monkeypatch, httpx.ReadError("dropped"), (_answer("confirmed", "confirmed"), SRC))
    await fc.check_facts(session, m)
    assert m.fact_check_result["engine"] == "groq"
    assert fact_check_status(m)[0] == "verified"
    assert google == []


@pytest.mark.asyncio
async def test_groq_limit_tries_next_key_then_gemini_without_key_cooldown(session, monkeypatch):
    m = await _card(session)
    _with_groq(monkeypatch, 2)
    limit = fc.ProviderHTTPError(429, "Rate limit reached. Please try again in 14m24s")
    calls = _groq(monkeypatch, limit, limit)
    _gemini(monkeypatch, search=fc.ProviderHTTPError(429, ""), model=(_answer("unclear", "unclear"), []))
    await fc.check_facts(session, m)
    assert calls == ["g0", "g1"]
    assert m.fact_check_result["mode"] == "model"
    assert session.marks == [True]  # only the Gemini key was marked; Groq keys stay usable for new cards
    await fc.check_facts(session, m, force=True)
    assert calls == ["g0", "g1"]  # both paused


@pytest.mark.asyncio
async def test_groq_answer_without_search_is_not_accepted(session, monkeypatch):
    m = await _card(session)
    _with_groq(monkeypatch)
    _groq(monkeypatch, (_answer("confirmed", "confirmed"), []), (_answer("confirmed", "confirmed"), []))
    _gemini(monkeypatch, search=fc.ProviderHTTPError(429, ""), model=(_answer("confirmed", "confirmed"), []))
    await fc.check_facts(session, m)
    assert fact_check_status(m)[0] == "unchecked"


@pytest.mark.asyncio
async def test_groq_request_cleans_citations_and_lists_opened_pages_first(monkeypatch):
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["authorization"] == "Bearer secret" and "browser_search" in req.content.decode()
        msg = {"content": "ok【5†L20-L25】.", "executed_tools": GROQ_TOOLS}
        return httpx.Response(200, json={"choices": [{"message": msg}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(fc.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    text, sources = await fc._groq_search("secret", "p")
    assert text == "ok."
    assert sources == [{"title": "Page", "url": "https://page.com"}, {"title": "Hit", "url": "https://hit.com"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second", "status"),
    [
        ((_answer("refuted"), SRC), "disputed"),
        ((_answer("confirmed"), SRC), "partly_verified"),
        (fc.ProviderHTTPError(429, ""), "partly_verified"),
    ],
)
async def test_refuted_fact_needs_a_second_search(session, monkeypatch, second, status):
    m = await _card(session)
    _with_groq(monkeypatch)
    calls = _groq(monkeypatch, (_answer("confirmed", "refuted"), SRC), second)
    await fc.check_facts(session, m)
    assert len(calls) == 2
    assert fact_check_status(m)[0] == status
    assert m.fact_check_result["claims"][0]["verdict"] == "confirmed"
