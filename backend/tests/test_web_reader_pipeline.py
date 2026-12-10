from __future__ import annotations

from typing import Any

import httpx
import pytest

from app.pipelines import article as article_mod
from app.pipelines import extract_text_for_material
from app.pipelines import web_reader as wr_mod
from app.pipelines.article import UnsafeURLError, extract_article, extract_article_document
from app.pipelines.web_reader import (
    WebExtractResult,
    extract_html_locally,
    is_antibot_or_challenge,
    is_github_structured_url,
    needs_rich_web_reader,
)


def _mock_httpx_client(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def _patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(article_mod.httpx, "AsyncClient", _patched_client)


def _allow_public_url(monkeypatch):
    async def _fake_validate(u: str) -> str:
        if "127.0.0.1" in u or u.startswith("file://"):
            raise UnsafeURLError(f"blocked {u}")
        return u

    monkeypatch.setattr(article_mod, "validate_public_http_url", _fake_validate)


@pytest.mark.asyncio
async def test_extract_article_escalates_to_agent_reach_on_403_cloudflare(monkeypatch):
    _allow_public_url(monkeypatch)
    _mock_httpx_client(
        monkeypatch,
        lambda req: httpx.Response(
            403,
            text="<html><title>Just a moment...</title><body>Checking your browser before accessing</body></html>",
            headers={"content-type": "text/html"},
        ),
    )

    called_urls: list[str] = []

    async def _fake_agent_reach(url: str, **_kw) -> WebExtractResult:
        called_urls.append(url)
        return WebExtractResult(
            title="Deep Dive into No-API Scraping",
            text="Full rendered article body extracted via Jina Reader without any API key. " * 4,
            url=url,
            backend="agent_reach:web/jina",
            author="Jane Doe",
            published_at="2026-10-15",
        )

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _fake_agent_reach)

    title, text = await extract_article("https://protected.example/post")
    assert called_urls == ["https://protected.example/post"]
    assert title == "Deep Dive into No-API Scraping"
    assert "Источник: https://protected.example/post" in text
    assert "Автор: Jane Doe" in text
    assert "Опубликовано: 2026-10-15" in text
    assert "Full rendered article body extracted via Jina Reader" in text


@pytest.mark.asyncio
async def test_extract_article_escalates_on_js_spa_shell(monkeypatch):
    _allow_public_url(monkeypatch)
    spa_html = (
        "<!doctype html><html><head><title>App</title></head>"
        "<body><div id='root'></div>"
        "<noscript>You need to enable JavaScript to run this app.</noscript>"
        "<script src='/bundle.js'></script></body></html>"
    )
    _mock_httpx_client(
        monkeypatch,
        lambda req: httpx.Response(200, text=spa_html, headers={"content-type": "text/html"}),
    )

    async def _fake_agent_reach(url: str, **_kw) -> WebExtractResult:
        return WebExtractResult(
            title="SPA Product Docs",
            text="Hydrated SPA documentation content explaining architecture and workflows in detail.",
            url=url,
            backend="agent_reach:web/exa",
        )

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _fake_agent_reach)

    doc = await extract_article_document("https://spa.example/docs")
    assert doc.backend == "agent_reach:web/exa"
    assert doc.title == "SPA Product Docs"
    assert "Hydrated SPA documentation" in doc.text


@pytest.mark.asyncio
async def test_extract_article_rejects_antibot_when_agent_reach_also_fails(monkeypatch):
    _allow_public_url(monkeypatch)
    cf_html = (
        "<html><head><title>Just a moment...</title></head>"
        "<body><h1>Verify you are human</h1>"
        "<p>Performing security verification. Enable JavaScript and cookies to continue.</p>"
        "</body></html>"
    )
    _mock_httpx_client(
        monkeypatch,
        lambda req: httpx.Response(200, text=cf_html, headers={"content-type": "text/html"}),
    )

    async def _fake_none(url: str, **_kw) -> None:
        return None

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _fake_none)

    with pytest.raises(RuntimeError, match="антиботом"):
        await extract_article("https://blocked.example/article")


@pytest.mark.asyncio
async def test_extract_article_fast_local_path_for_rich_static_html(monkeypatch):
    _allow_public_url(monkeypatch)
    body_para = (
        "Chronicum extracts structured notes and study cards from web articles, PDF documents, "
        "and video transcripts without requiring external paid API keys. "
    ) * 6
    rich_html = f"""<!doctype html>
    <html>
      <head>
        <title>Fallback Title</title>
        <meta property="og:title" content="Clean Static Article Title" />
        <meta name="author" content="Alex Smith" />
        <meta property="article:published_time" content="2026-11-01" />
      </head>
      <body>
        <article>
          <h1>Clean Static Article Title</h1>
          <p>{body_para}</p>
        </article>
      </body>
    </html>"""
    _mock_httpx_client(
        monkeypatch,
        lambda req: httpx.Response(200, text=rich_html, headers={"content-type": "text/html"}),
    )

    called = False

    async def _should_not_be_called(url: str, **_kw) -> WebExtractResult | None:
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _should_not_be_called)

    title, text = await extract_article("https://blog.example/static-post")
    assert called is False
    assert title == "Clean Static Article Title"
    assert "Автор: Alex Smith" in text
    assert "Опубликовано: 2026-11-01" in text
    assert "Chronicum extracts structured notes" in text


@pytest.mark.asyncio
async def test_extract_article_github_repo_uses_agent_reach_metadata(monkeypatch):
    _allow_public_url(monkeypatch)
    _mock_httpx_client(
        monkeypatch,
        lambda req: httpx.Response(
            200,
            text="<html><head><title>GitHub - Panniantong/agent-reach</title></head><body><main>"
            + ("Navigation chrome text. " * 30)
            + "</main></body></html>",
            headers={"content-type": "text/html"},
        ),
    )

    async def _fake_gh(url: str, **_kw) -> WebExtractResult:
        return WebExtractResult(
            title="Panniantong/agent-reach",
            text="# Agent Reach\nRead the entire internet without API keys.",
            url=url,
            backend="agent_reach:github/api",
            author="Panniantong",
            description="Give your AI agent eyes to see the entire internet.",
            metadata={
                "stargazers_count": 12450,
                "language": "Python",
                "license": "MIT",
                "topics": ["ai-agent", "scraping", "no-api"],
            },
        )

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _fake_gh)

    title, text = await extract_article("https://github.com/Panniantong/agent-reach")
    assert title == "Panniantong/agent-reach"
    assert "GitHub: ★ 12450 · Python · MIT" in text
    assert "Темы: ai-agent, scraping, no-api" in text
    assert "Read the entire internet without API keys." in text


@pytest.mark.asyncio
async def test_ssrf_and_max_bytes_never_invoke_agent_reach(monkeypatch):
    _allow_public_url(monkeypatch)
    called = False

    async def _should_not_run(url: str, **_kw):
        nonlocal called
        called = True
        return None

    monkeypatch.setattr(article_mod, "read_web_with_agent_reach", _should_not_run)

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/redirect":
            return httpx.Response(302, headers={"location": "http://127.0.0.1:8000/internal"})
        return httpx.Response(200, text="x" * 4096, headers={"content-type": "text/html"})

    _mock_httpx_client(monkeypatch, _handler)

    # 1. Direct SSRF block
    with pytest.raises(UnsafeURLError):
        await extract_article("http://127.0.0.1:8000/secret")
    assert called is False

    # 2. Redirect SSRF block
    with pytest.raises(UnsafeURLError):
        await extract_article("https://public.example/redirect")
    assert called is False

    # 3. Oversized body block
    with pytest.raises(ValueError, match="exceeds 1024 bytes"):
        await extract_article("https://public.example/huge", max_bytes=1024)
    assert called is False


@pytest.mark.asyncio
async def test_extract_text_for_material_article_integration(monkeypatch):
    async def _fake_extract_article(url: str) -> tuple[str, str]:
        return "No-API Site Title", f"Источник: {url}\n\nЧистый текст статьи."

    from app import pipelines as pipelines_pkg

    monkeypatch.setattr(pipelines_pkg, "extract_article", _fake_extract_article)

    async def _noop_stage(_stage: str, _progress: int = 0) -> None:
        return None

    text, title, thumbnail, duration, media_path = await extract_text_for_material(
        source_type="article",
        source_url="https://example.org/no-api-page",
        file_path=None,
        note_text=None,
        stage=_noop_stage,
    )
    assert title == "No-API Site Title"
    assert "Чистый текст статьи." in text
    assert thumbnail is None and duration == 0.0 and media_path is None


def test_web_reader_helpers_and_agent_reach_dispatch(monkeypatch):
    assert is_github_structured_url("https://github.com/Panniantong/agent-reach")
    assert is_github_structured_url("https://github.com/Panniantong/agent-reach/issues/42")
    assert not is_github_structured_url("https://github.com/Panniantong/agent-reach/blob/main/README.md")
    assert is_antibot_or_challenge("Just a moment... Verify you are human", title="Just a moment...")

    thin_html = "<html><head><title>App</title></head><body><div id='__next'></div></body></html>"
    local = extract_html_locally(thin_html, "https://app.example")
    need, reason = needs_rich_web_reader(thin_html, local)
    assert need is True
    assert reason == "js_spa_shell"

    # Verify _read_with_agent_reach_sync normalizes AgentReach WebChannel output
    # agent_reach 0.1.0 (PyPI) has no runtime.dispatch / channels.web API; the reader falls back
    # to direct Jina HTTP without it, so skip this dispatch check when the API is absent.
    ar_dispatch = pytest.importorskip("agent_reach.runtime.dispatch")

    def _fake_run_action(channel: Any, action: str, params: dict[str, Any], timeout: float = 25.0):
        assert channel.name == "web"
        assert action == "read"
        return {
            "ok": True,
            "backend": "jina",
            "items": [
                {
                    "title": "Rendered Via AgentReach",
                    "url": params["target"],
                    "published_at": "2026-11-20",
                    "text": "Warning: some transient notice\n\nThis is clean Markdown extracted by AgentReach WebChannel without any API key.",
                    "raw": {"source": "jina"},
                }
            ],
        }

    monkeypatch.setattr(ar_dispatch, "run_action", _fake_run_action)
    res = wr_mod._read_with_agent_reach_sync("https://dynamic.example/page", timeout=10)
    assert res is not None
    assert res.backend == "agent_reach:web/jina"
    assert res.title == "Rendered Via AgentReach"
    assert res.published_at == "2026-11-20"
    assert not res.text.startswith("Warning:")
    assert "clean Markdown extracted by AgentReach" in res.text
