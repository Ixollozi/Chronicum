"""Link hygiene: truncated/artifact GitHub links, YouTube donate/footer links, tracking params."""

from __future__ import annotations

import httpx
import pytest

from app.pipelines.web_reader import filter_service_links
from app.services import verify
from app.services.resources import (
    harvest_resources,
    merge_card_resources,
    merge_link_items,
    normalize_url,
    strip_url_tracking,
)


def _urls(links) -> list[str]:
    return [li["url"] for li in links]


# --------------------------------------------------------------------------- GitHub


def test_truncated_github_prefix_and_archive_artifact_are_dropped():
    links = merge_link_items(
        [
            {"url": "https://github.com/Panniantong/agent-r", "source": "ocr"},
            {"url": "https://github.com/Panniantong/agent-reach/archive/main.zip", "source": "ocr", "verified": "yes"},
            {"url": "https://github.com/agent-reach/archive", "source": "ocr"},
            {"url": "https://github.com/Panniantong/agent-reach", "source": "speech"},
        ]
    )
    urls = _urls(links)
    assert "https://github.com/Panniantong/agent-r" not in urls
    assert "https://github.com/agent-reach/archive" not in urls
    assert "https://github.com/Panniantong/agent-reach" in urls
    assert "https://github.com/Panniantong/agent-reach/archive/main.zip" in urls


def test_prefix_rule_spares_verified_and_non_ocr_repos():
    keep = merge_link_items(
        [
            {"url": "https://github.com/acme/agent", "source": "speech"},
            {"url": "https://github.com/acme/agent-kit", "source": "ocr"},
            {"url": "https://github.com/acme/tool", "source": "ocr", "verified": "yes"},
            {"url": "https://github.com/acme/tool-pro", "source": "ocr"},
        ]
    )
    assert {"https://github.com/acme/agent", "https://github.com/acme/tool"} <= set(_urls(keep))


def test_truncated_ocr_slug_from_text_is_dropped_by_harvest():
    text = (
        "[On-screen text]\ngithub.com/Panniantong/agent-reach\n"
        "[On-screen text]\ngithub.com/Panniantong/agent-r\n"
    )
    urls = _urls(harvest_resources(text).links)
    assert "https://github.com/Panniantong/agent-reach" in urls
    assert "https://github.com/Panniantong/agent-r" not in urls


# --------------------------------------------------------------------------- YouTube


def test_youtube_footer_donate_playlist_channel_are_cut():
    links = merge_link_items(
        [
            {"url": "https://studioigor.itch.io/wild-waste", "source": "speech"},
            {"url": "https://www.youtube.com/playlist?list=PLmyeVC0yzg1UCGKhRxAIvzwyiauZjXT-A", "source": "speech"},
            {"url": "https://youtu.be/XuAsyFpebL4", "source": "speech"},
            {"url": "https://boosty.to/studioigor", "source": "speech"},
            {"url": "https://boosty.to/studioigor/donate", "source": "speech"},
            {"url": "https://www.patreon.com/someone", "source": "speech"},
            {"url": "https://www.youtube.com/@studioigor?sub_confirmation=1", "source": "speech"},
            {"url": "https://example.org/donate", "source": "speech"},
        ]
    )
    assert _urls(links) == ["https://studioigor.itch.io/wild-waste"]


def test_youtube_video_links_stay_without_footer_and_lose_share_params():
    links = merge_link_items(
        [
            {"url": "https://www.youtube.com/watch?v=abc123&list=PL1&index=2&si=XYZ", "source": "speech"},
            {"url": "https://youtu.be/zzz999?si=QQQ&t=42", "source": "speech"},
        ]
    )
    assert _urls(links) == ["https://www.youtube.com/watch?v=abc123", "https://youtu.be/zzz999?t=42"]


# --------------------------------------------------------------------------- tracking params


def test_strip_tracking_params_keeps_content_params():
    fb = "https://academy.codearia.com/ru/apps/motion-prompts?fbclid=PAT01DUAV3ot5leHRuA2Fl_aem_58Ti"
    assert strip_url_tracking(fb) == "https://academy.codearia.com/ru/apps/motion-prompts"
    assert (
        strip_url_tracking("https://shop.example/p?id=7&utm_source=tg&utm_medium=x&erid=2W5z&page=2#top")
        == "https://shop.example/p?id=7&page=2#top"
    )
    assert strip_url_tracking("https://example.com/a?q=utm_x") == "https://example.com/a?q=utm_x"
    assert strip_url_tracking("https://example.com/a") == "https://example.com/a"


def test_tglink_erid_stripped_and_wrapper_target_unwrapped():
    assert normalize_url("https://tglink.io/c3a146e0e156bf?erid=2W5zFH9LPR3") == "https://tglink.io/c3a146e0e156bf"
    wrapped = "https://l.facebook.com/l.php?u=https%3A%2F%2Fexample.com%2Fpost%3Futm_source%3Dfb%26id%3D3&h=AT0"
    assert normalize_url(wrapped) == "https://example.com/post?id=3"


def test_merge_card_resources_cleans_llm_links():
    harvest = harvest_resources("")
    _, links = merge_card_resources(
        [],
        ["https://academy.codearia.com/ru/apps/motion-prompts?fbclid=ABC&utm_campaign=z"],
        harvest,
    )
    assert _urls(links) == ["https://academy.codearia.com/ru/apps/motion-prompts"]


def test_filter_service_links_strips_tracking_and_footer_but_keeps_shape():
    out = filter_service_links(
        [
            {"url": "https://example.com/a?utm_source=x", "title": "A"},
            "https://example.com/b?fbclid=1",
            {"href": "https://boosty.to/me"},
            {"url": "https://www.youtube.com/playlist?list=PL1"},
        ]
    )
    assert out == [{"url": "https://example.com/a", "title": "A"}, "https://example.com/b"]


# --------------------------------------------------------------------------- verify


def _patch_client(monkeypatch, handler):
    real = httpx.AsyncClient

    def factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real(*a, **kw)

    monkeypatch.setattr(verify.httpx, "AsyncClient", factory)


@pytest.mark.asyncio
async def test_verify_links_resolves_tglink_wrapper_and_skips_footer(monkeypatch):
    verify._CACHE.clear()
    seen_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "tglink.io":
            return httpx.Response(302, headers={"location": "https://t.me/some_bot?start=1&utm_source=ad"})
        return httpx.Response(200, text="<title>Some bot</title>", headers={"content-type": "text/html"})

    _patch_client(monkeypatch, handler)
    out = await verify.verify_links(
        [
            {"url": "https://tglink.io/c3a146e0e156bf?erid=2W5zFH9LPR3", "title": ""},
            {"url": "https://boosty.to/studioigor/donate"},
        ]
    )
    assert [li["url"] for li in out] == ["https://t.me/some_bot?start=1"]
    assert "boosty.to" not in seen_hosts
    assert "final_url" not in out[0]


@pytest.mark.asyncio
async def test_verify_github_truncated_slug_404_even_when_api_rate_limited(monkeypatch):
    verify._CACHE.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.github.com":
            return httpx.Response(403, json={"message": "rate limit exceeded"})
        return httpx.Response(404, text="Not Found")

    _patch_client(monkeypatch, handler)
    res = await verify.verify_url("https://github.com/Panniantong/agent-r")
    assert res["verified"] == "no"


@pytest.mark.asyncio
async def test_verify_url_escalates_403_to_web_reader(monkeypatch):
    """WAF/403 from plain httpx should recover title via web_reader / AgentReach."""
    verify._CACHE.clear()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text="<html><title>Just a moment...</title><body>Checking your browser</body></html>",
            headers={"content-type": "text/html"},
        )

    _patch_client(monkeypatch, handler)

    called: list[str] = []

    async def _fake_rich(url: str, **_kw):
        called.append(url)
        return {
            "verified": "yes",
            "http_status": 200,
            "page_title": "Epieos, the ultimate OSINT tool",
            "title_status": "ok",
            "reader_backend": "agent_reach:web/jina",
        }

    monkeypatch.setattr(verify, "_verify_via_web_reader", _fake_rich)

    res = await verify.verify_url("https://epieos.com/")
    assert called == ["https://epieos.com/"]
    assert res["verified"] == "yes"
    assert res["page_title"] == "Epieos, the ultimate OSINT tool"
    assert res["title_status"] == "ok"
    assert res.get("reader_backend") == "agent_reach:web/jina"


@pytest.mark.asyncio
async def test_verify_via_web_reader_uses_agent_reach_title(monkeypatch):
    from app.pipelines.web_reader import WebExtractResult

    async def _fake_reader(url: str, **_kw):
        return WebExtractResult(
            title="Epieos, the ultimate OSINT tool",
            text="Email and phone OSINT lookup platform used by investigators.",
            url=url,
            backend="agent_reach:web/jina",
        )

    monkeypatch.setattr("app.pipelines.web_reader.read_web_with_agent_reach", _fake_reader)
    rich = await verify._verify_via_web_reader("https://epieos.com/")
    assert rich is not None
    assert rich["verified"] == "yes"
    assert rich["page_title"] == "Epieos, the ultimate OSINT tool"
    assert rich["reader_backend"] == "agent_reach:web/jina"


@pytest.mark.asyncio
async def test_verify_links_backfills_empty_title_from_page_title(monkeypatch):
    verify._CACHE.clear()

    async def _fake_verify(url: str, **_kw):
        return {
            "verified": "yes",
            "http_status": 200,
            "page_title": "Namechk: Username & Domain Name Checker",
            "title_status": "ok",
        }

    monkeypatch.setattr(verify, "verify_url", _fake_verify)
    out = await verify.verify_links([{"url": "https://namechk.com/", "title": "", "source": "speech"}])
    assert len(out) == 1
    assert out[0]["title"] == "Namechk: Username & Domain Name Checker"
    assert out[0]["page_title"] == "Namechk: Username & Domain Name Checker"


@pytest.mark.asyncio
async def test_verify_url_skips_web_reader_for_private_targets(monkeypatch):
    verify._CACHE.clear()
    called: list[str] = []

    async def _should_not_run(url: str, **_kw):
        called.append(url)
        return {"verified": "yes", "http_status": 200, "page_title": "x", "title_status": "ok"}

    monkeypatch.setattr(verify, "_verify_via_web_reader", _should_not_run)
    res = await verify.verify_url("http://127.0.0.1:8010/secret")
    assert res["verified"] == "no"
    assert called == []
