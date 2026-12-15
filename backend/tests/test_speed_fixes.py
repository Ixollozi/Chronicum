"""Speed fixes: search AI budget, Google embeddings breaker, browser cookies pause, short lock waits."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.search as search_mod
from app.config import get_settings
from app.db import Base, configure_sqlite_engine, flush_with_short_lock_wait
from app.models import User, UserApiToken
from app.pipelines import youtube as yt
from app.search import SearchHit, embeddings
from app.services.auth import hash_api_token, lookup_api_token, mint_api_token_raw


def _hit(title: str) -> SearchHit:
    mat = SimpleNamespace(
        id=title, title=title, trust_level="mcp_safe", analysis_confidence=0.9, summary="", main_idea="",
        digest="", tools=[], source_url=None,
    )
    return SearchHit(material=mat, rank=0.9, coverage=1.0, sim=0.8, lex_pos=1)


@pytest.mark.asyncio
async def test_search_returns_sources_when_ai_answer_is_too_slow(tmp_path, monkeypatch):
    db = tmp_path / "s.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db}")
    monkeypatch.setenv("SEARCH_LLM_TIMEOUT_SEC", "0.2")
    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def fake_fts(*a, **k):
        return [_hit("Карточка A"), _hit("Карточка B")]

    async def slow_llm(session, fn):
        await asyncio.sleep(30)  # rate-limited keys: fallback would wait here
        return "late"

    async def ready(session):
        return True

    monkeypatch.setattr(search_mod, "fts_search", fake_fts)
    monkeypatch.setattr("app.ai.with_llm_fallback", slow_llm)
    monkeypatch.setattr("app.services.key_pool.any_provider_ready", ready)
    try:
        async with factory() as session:
            t0 = time.perf_counter()
            answer, mats = await search_mod.answer_question(session, "карточка")
            elapsed = time.perf_counter() - t0
        assert elapsed < 3, elapsed
        assert "не успел" in answer and "Карточка A" in answer and "Карточка B" in answer
        assert [m.title for m in mats] == ["Карточка A", "Карточка B"]
    finally:
        await engine.dispose()
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_google_embeddings_pause_after_401_and_skip_network(monkeypatch):
    calls = {"n": 0}
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(401, json={"error": "API key not valid"})

    monkeypatch.setattr(
        embeddings.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw)
    )
    assert await embeddings.google_embed_text("text", api_key="bad-key") is None
    assert calls["n"] == 1
    assert embeddings.google_embed_pause_remaining("bad-key") > 600  # 401 → long pause (6 × cooldown)
    # Paused: no further network round trips for this key.
    assert await embeddings.google_embed_text("text", api_key="bad-key") is None
    assert calls["n"] == 1
    # Another key is unaffected.
    assert embeddings.google_embed_pause_remaining("other-key") == 0


@pytest.mark.asyncio
async def test_google_embeddings_429_pauses_for_cooldown(monkeypatch):
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "quota"})

    monkeypatch.setattr(embeddings.asyncio, "sleep", lambda *_a, **_k: asyncio.sleep(0))
    monkeypatch.setattr(
        embeddings.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw)
    )
    assert await embeddings.google_embed_text("text", api_key="quota-key", retries=0) is None
    left = embeddings.google_embed_pause_remaining("quota-key")
    assert 0 < left <= get_settings().google_embed_cooldown_sec


def test_browser_cookies_paused_after_lock_error(monkeypatch, tmp_path: Path):
    seen: list[dict] = []

    class FakeYDL:
        def __init__(self, opts):
            self.opts = opts
            seen.append(dict(opts))

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def extract_info(self, url, download=True):
            if self.opts.get("cookiesfrombrowser"):
                raise RuntimeError("ERROR: failed to load cookies")
            return {"id": "x", "title": "ok"}

        def prepare_filename(self, info):
            return ""

    import sys

    monkeypatch.setitem(sys.modules, "yt_dlp", SimpleNamespace(YoutubeDL=FakeYDL))
    opts = yt._ytdlp_opts(tmp_path, cookies_from_browser="chrome")
    assert opts.get("cookiesfrombrowser") == ("chrome",)
    yt._ytdlp_run("https://example.com/v", opts, download=False)
    assert len(seen) == 2  # failed with cookies, retried without
    # Next downloads skip the browser cookie attempt entirely.
    assert not yt.browser_cookies_usable()
    assert "cookiesfrombrowser" not in yt._ytdlp_opts(tmp_path, cookies_from_browser="chrome")


@pytest.mark.asyncio
async def test_bookkeeping_write_gives_up_fast_when_db_is_locked(tmp_path):
    db = tmp_path / "lock.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db}")
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)
    raw = mint_api_token_raw()
    async with factory() as s:
        u = User(id="u1", email="a@b.c", email_norm="a@b.c")
        s.add(u)
        await s.flush()
        s.add(UserApiToken(user_id="u1", token_hash=hash_api_token(raw), token_prefix=raw[:12]))
        await s.commit()

    # Another writer (e.g. processing) holds SQLite's write lock.
    blocker = sqlite3.connect(str(db), timeout=1)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        async with factory() as s:
            t0 = time.perf_counter()
            res = await lookup_api_token(s, raw)
            elapsed = time.perf_counter() - t0
        assert res is not None and res[0].id == "u1"
        assert elapsed < 5, f"token lookup waited {elapsed:.1f}s behind the lock"

        async with factory() as s:
            u = await s.get(User, "u1")
            u.name = "x"
            with pytest.raises(OperationalError):
                await flush_with_short_lock_wait(s, ms=100)
            await s.rollback()
            # The connection's normal busy timeout is restored after the short wait.
            conn = await s.connection()
            raw_conn = await conn.get_raw_connection()
            cur = await raw_conn.driver_connection.execute("PRAGMA busy_timeout")
            assert (await cur.fetchone())[0] == 30000
    finally:
        blocker.rollback()
        blocker.close()
        await engine.dispose()
