"""AGE-25: Gemini embeddings (header auth, dims, retries, idempotent reindex),
verify.py <title> checks, weak-card filter in answer_question()."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import search as search_mod
from app.models import Base, Material, ProcessingStatus, SourceType
from app.search import answer_question, embeddings
from app.search.answer_filter import filter_weak_hits, format_only_weak_message, is_weak
from app.services import verify

SECRET = "AIzaSECRET-KEY-for-tests-0000"
GEMINI_CFG = dict(
    embedding_provider="google",
    google_ai_api_key=SECRET,
    google_embedding_model="gemini-embedding-001",
    google_embedding_dim=3,
)


def _patch_client(monkeypatch, module, handler):
    real = httpx.AsyncClient
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))


async def _session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# --------------------------------------------------------------------------- embeddings


@pytest.mark.asyncio
async def test_google_embed_sends_key_in_header_with_dimensions(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"embedding": {"values": [3.0, 4.0, 0.0]}})

    _patch_client(monkeypatch, embeddings, handler)
    vec = await embeddings.google_embed_text(
        "hello", api_key=SECRET, model="gemini-embedding-001", dimensions=3
    )

    assert vec == pytest.approx([0.6, 0.8, 0.0])
    req = seen[0]
    assert req.headers["x-goog-api-key"] == SECRET
    assert SECRET not in str(req.url) and "key=" not in str(req.url)
    assert b'"outputDimensionality":3' in req.content.replace(b" ", b"")


@pytest.mark.asyncio
async def test_google_embed_retries_429_honouring_retry_after(monkeypatch):
    delays: list[float] = []

    async def fake_sleep(sec):
        delays.append(sec)

    monkeypatch.setattr(embeddings.asyncio, "sleep", fake_sleep)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(429, headers={"retry-after": "7"})
        return httpx.Response(200, json={"embedding": {"values": [1.0, 0.0]}})

    _patch_client(monkeypatch, embeddings, handler)
    vec = await embeddings.google_embed_text("x", api_key=SECRET, retries=3)
    assert vec == [1.0, 0.0]
    assert calls["n"] == 3
    assert delays and delays[0] == 7.0

    calls["n"] = -100  # always 429 afterwards
    assert await embeddings.google_embed_text("x", api_key=SECRET, retries=1) is None


def test_google_model_tag_includes_dimension():
    cfg = SimpleNamespace(google_embedding_model="gemini-embedding-001", google_embedding_dim=768)
    assert embeddings.google_model_tag(cfg) == "google:gemini-embedding-001@768"
    legacy = SimpleNamespace(google_embedding_model="text-embedding-004", google_embedding_dim=768)
    assert embeddings.google_model_tag(legacy) == "google:text-embedding-004"


@pytest.mark.asyncio
async def test_auto_provider_prefers_gemini_with_key_and_local_without(monkeypatch):
    async def fake_google(text, *, api_key, model="x", timeout=10.0, dimensions=None, **kw):
        assert api_key == "K1"
        assert dimensions == 3
        return [0.0, 1.0, 0.0]

    monkeypatch.setattr(embeddings, "google_embed_text", fake_google)
    cfg = SimpleNamespace(**{**GEMINI_CFG, "embedding_provider": "auto", "google_ai_api_key": ""})

    with_key = await embeddings.compute_embedding("hi", settings=cfg, google_keys=["K1"])
    assert with_key["model"] == "google:gemini-embedding-001@3"

    without_key = await embeddings.compute_embedding("hi", settings=cfg, google_keys=[])
    assert without_key["model"] == embeddings.LOCAL_EMBED_MODEL

    monkeypatch.setattr(embeddings, "google_embed_text", AsyncMock(return_value=None))
    assert await embeddings.compute_embedding("hi", settings=cfg, google_keys=["K1"], allow_fallback=False) is None
    downgraded = await embeddings.compute_embedding("hi", settings=cfg, google_keys=["K1"])
    assert downgraded["model"] == embeddings.LOCAL_EMBED_MODEL


async def _seed_for_reindex(session):
    tag = embeddings.google_model_tag(SimpleNamespace(**GEMINI_CFG))
    rows = [
        Material(
            id=mid,
            source_type=SourceType.NOTE.value,
            title=f"Заметка {mid}",
            summary=f"Про тему номер {mid}",
            raw_text="Текст материала " * 5,
            processing_status=ProcessingStatus.DONE.value,
            embedding=emb,
        )
        for mid, emb in (
            ("a", {"model": embeddings.LOCAL_EMBED_MODEL, "dim": 2, "vec": [1.0, 0.0]}),
            ("b", None),
            ("c", {"model": tag, "dim": 3, "vec": [0.0, 0.0, 1.0]}),
        )
    ]
    session.add_all(rows)
    await session.commit()
    return tag


@pytest.mark.asyncio
async def test_reindex_is_idempotent_and_keeps_updated_at(monkeypatch):
    fake = AsyncMock(return_value=[0.0, 1.0, 0.0])
    monkeypatch.setattr(embeddings, "google_embed_text", fake)
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            tag = await _seed_for_reindex(session)
            before = {
                m.id: m.updated_at for m in (await session.execute(select(Material))).scalars().all()
            }

            stats = await embeddings.reindex_embeddings(session, settings=SimpleNamespace(**GEMINI_CFG))
            assert stats["updated"] == 2 and stats["skipped"] == 1 and stats["failed"] == 0
            assert stats["target_model"] == tag and stats["google_available"] is True
            assert fake.await_count == 2

            again = await embeddings.reindex_embeddings(session, settings=SimpleNamespace(**GEMINI_CFG))
            assert again["updated"] == 0 and again["skipped"] == 3
            assert fake.await_count == 2

        async with factory() as session:
            for m in (await session.execute(select(Material))).scalars().all():
                assert m.embedding["model"] == tag
                assert m.updated_at == before[m.id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reindex_gemini_failure_never_overwrites_with_local(monkeypatch):
    monkeypatch.setattr(embeddings, "google_embed_text", AsyncMock(return_value=None))
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            await _seed_for_reindex(session)
            stats = await embeddings.reindex_embeddings(session, settings=SimpleNamespace(**GEMINI_CFG))
            assert stats["updated"] == 0 and stats["failed"] == 2
        async with factory() as session:
            a = await session.get(Material, "a")
            b = await session.get(Material, "b")
            assert a.embedding["model"] == embeddings.LOCAL_EMBED_MODEL
            assert b.embedding is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reindex_without_gemini_key_reports_local_target(monkeypatch):
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            await _seed_for_reindex(session)
            cfg = SimpleNamespace(
                **{**GEMINI_CFG, "embedding_provider": "auto", "google_ai_api_key": ""}
            )
            stats = await embeddings.reindex_embeddings(session, settings=cfg)
            assert stats["target_model"] == embeddings.LOCAL_EMBED_MODEL
            assert stats["google_available"] is False
            assert stats["failed"] == 0
    finally:
        await engine.dispose()


# --------------------------------------------------------------------------- verify.py <title>


def test_extract_html_title_unescapes_and_collapses():
    html = "<html><head><TITLE>\n  Brag &amp;  Boast \n</TITLE></head>"
    assert verify.extract_html_title(html) == "Brag & Boast"
    assert verify.extract_html_title("<p>no title</p>") is None


@pytest.mark.parametrize(
    "title,expected",
    [
        ("404: This page could not be found", "soft_404"),
        ("Page not found · GitHub", "soft_404"),
        ("Страница не найдена", "soft_404"),
        ("Just a moment...", "blocked"),
        ("Why Rust is not found in my startup", "ok"),
        ("Cursor — The AI Code Editor", "ok"),
        (None, "none"),
    ],
)
def test_classify_page_title(title, expected):
    assert verify.classify_page_title(title) == expected


@pytest.mark.parametrize(
    "expected,page,result",
    [
        ("Cursor editor", "Cursor — The AI Code Editor", "yes"),
        ("Playwright", "Fast and reliable end-to-end testing | Playwright", "yes"),
        ("Cursor editor", "Рецепты пасты на каждый день", "no"),
        ("https://x.com/a", "Anything", "unknown"),
        ("Some tool", "Just a moment...", "unknown"),
        ("", "Title", "unknown"),
        ("Some tool", None, "unknown"),
    ],
)
def test_title_match(expected, page, result):
    assert verify.title_match(expected, page) == result


@pytest.mark.asyncio
async def test_verify_url_reads_title_and_flags_soft_404(monkeypatch):
    verify._CACHE.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        html = {
            "/good": "<html><title>Cursor — The AI Code Editor</title></html>",
            "/gone": "<html><title>404: This page could not be found</title></html>",
        }.get(request.url.path)
        if html is None:
            return httpx.Response(404, text="nope")
        return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})

    _patch_client(monkeypatch, verify, handler)

    good = await verify.verify_url("https://example.com/good")
    assert good["verified"] == "yes" and good["title_status"] == "ok"
    assert good["page_title"] == "Cursor — The AI Code Editor"

    gone = await verify.verify_url("https://example.com/gone")
    assert gone["verified"] == "no" and gone["title_status"] == "soft_404"

    missing = await verify.verify_url("https://example.com/missing")
    assert missing["verified"] == "no" and missing["http_status"] == 404


@pytest.mark.asyncio
async def test_verify_links_adds_title_match_and_github_repo_title(monkeypatch):
    verify._CACHE.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(
                200, json={"full_name": "microsoft/playwright", "description": "Browser automation"}
            )
        return httpx.Response(
            200,
            text="<title>Pasta recipes</title>",
            headers={"content-type": "text/html"},
        )

    _patch_client(monkeypatch, verify, handler)
    out = await verify.verify_links(
        [
            {"url": "https://github.com/microsoft/playwright", "title": "Playwright"},
            {"url": "https://example.com/p", "title": "Cursor editor"},
            {"url": "https://example.com/q", "title": ""},
        ]
    )
    by_url = {li["url"]: li for li in out}
    gh = by_url["https://github.com/microsoft/playwright"]
    assert gh["verified"] == "yes" and gh["title_match"] == "yes"
    assert gh["page_title"].startswith("microsoft/playwright")
    assert by_url["https://example.com/p"]["title_match"] == "no"
    assert by_url["https://example.com/q"]["title_match"] == "unknown"


# --------------------------------------------------------------------------- weak cards


def _hit(mid: str, trust: str | None):
    return SimpleNamespace(material=SimpleNamespace(id=mid, title=f"T{mid}", trust_level=trust))


def test_filter_weak_hits_splits_orders_and_limits():
    hits = [_hit("1", "weak"), _hit("2", "ok"), _hit("3", None), _hit("4", "WEAK"), _hit("5", "strong")]
    kept, dropped = filter_weak_hits(hits, limit=2)
    assert [h.material.id for h in kept] == ["2", "3"]
    assert [h.material.id for h in dropped] == ["1", "4"]
    assert is_weak(hits[3].material) and not is_weak(hits[1].material)
    msg = format_only_weak_message(dropped)
    assert "id=1" in msg and "id=4" in msg


async def _seed_prompt_cards(session, *, weak_only: bool):
    weak = Material(
        id="weak1",
        source_type=SourceType.NOTE.value,
        title="Промптинг для агентов (слабый источник)",
        summary="Сомнительные советы по системным промптам агентов.",
        raw_text="Системные промпты для AI агентов.",
        processing_status=ProcessingStatus.DONE.value,
        trust_level="weak",
        usefulness_score=9,
    )
    session.add(weak)
    if not weak_only:
        session.add(
            Material(
                id="good1",
                source_type=SourceType.NOTE.value,
                title="Промптинг для агентов",
                summary="Проверенный гайд по системным промптам агентов.",
                raw_text="Системные промпты для AI агентов работают лучше с примерами.",
                processing_status=ProcessingStatus.DONE.value,
                trust_level="ok",
                usefulness_score=8,
            )
        )
    await session.commit()


def _patch_llm(monkeypatch, fake_client):
    monkeypatch.setattr(
        search_mod, "get_settings", lambda: SimpleNamespace(ai_ready=False, is_sqlite=True)
    )
    monkeypatch.setattr("app.services.key_pool.any_provider_ready", AsyncMock(return_value=True))

    async def fake_with_llm_fallback(sess, fn):
        return await fn(fake_client)

    monkeypatch.setattr("app.ai.with_llm_fallback", fake_with_llm_fallback)


@pytest.mark.asyncio
async def test_answer_question_only_weak_cards_is_honest_and_skips_llm(monkeypatch):
    client = SimpleNamespace(complete_text=AsyncMock(return_value="не должно вызываться"))
    _patch_llm(monkeypatch, client)
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            await _seed_prompt_cards(session, weak_only=True)
            answer, mats = await answer_question(session, "промпты для агента")
        assert mats == []
        assert "слабые карточки" in answer and "id=weak1" in answer
        assert client.complete_text.await_count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_answer_question_drops_weak_card_from_sources_and_prompt(monkeypatch):
    client = SimpleNamespace(complete_text=AsyncMock(return_value="Ответ по гайду [1]. Sources: id=good1"))
    _patch_llm(monkeypatch, client)
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            await _seed_prompt_cards(session, weak_only=False)
            answer, mats = await answer_question(session, "промпты для агента")
        assert [m.id for m in mats] == ["good1"]
        prompt = client.complete_text.await_args.args[1]
        assert "id=good1" in prompt and "weak1" not in prompt
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_answer_system_prompt_forbids_general_knowledge(monkeypatch):
    client = SimpleNamespace(complete_text=AsyncMock(return_value="Ответ по гайду [1]. Sources: id=good1"))
    _patch_llm(monkeypatch, client)
    engine, factory = await _session_factory()
    try:
        async with factory() as session:
            await _seed_prompt_cards(session, weak_only=False)
            await answer_question(session, "промпты для агента")
        system = client.complete_text.await_args.args[0]
        assert "ONLY from the provided excerpts" in system
        assert "general knowledge" in system
        assert "Do not add tools" in system
    finally:
        await engine.dispose()


def test_clean_answer_markup_strips_model_citation_marks():
    from app.search import clean_answer_markup

    dirty = "Шаг 1 — поиск в Google【3†L1-L3】 и Pimeyes【1†L2-L3】【3†L4-L5】 [1]."
    assert clean_answer_markup(dirty) == "Шаг 1 — поиск в Google и Pimeyes [1]."
