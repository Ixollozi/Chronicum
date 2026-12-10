"""Tests for production deploy readiness blockers:
1. MCP TransportSecuritySettings (HTTP 421 fix) + /mcp without 307 redirect
2. MEDIA_PROXY_URL validation and wiring across youtube / tiktok / instagram / web_reader
3. APP_ENV=production hardening & SQLite single-process advisory lock
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app.api.deps import require_auth
from app.config import Settings, get_settings, resolve_media_proxy_url
from app.mcp_http import build_mcp_transport_security
from app.pipelines import instagram, tiktok, web_reader, youtube
from app.services.sqlite_lock import acquire_sqlite_process_lock


def test_mcp_transport_security_allows_configured_domains_and_blocks_wildcards():
    cfg = Settings(
        _env_file=None,
        app_env="production",
        web_api_token="strong-token-for-mcp-test-0001",
        jwt_secret="0123456789abcdef0123456789abcdef",
        web_origin="https://chronicum.neosamptech.uz",
        cors_origins="https://chronicum.neosamptech.uz,http://localhost:3000",
        mcp_allowed_hosts="chronicum.neosamptech.uz, *.ignored, *, https://mcp.example.org:8443",
    )
    sec = build_mcp_transport_security(cfg)
    assert sec.enable_dns_rebinding_protection is True
    assert "chronicum.neosamptech.uz" in sec.allowed_hosts
    assert "chronicum.neosamptech.uz:*" in sec.allowed_hosts
    assert "mcp.example.org:8443" in sec.allowed_hosts
    assert "127.0.0.1" in sec.allowed_hosts
    assert "127.0.0.1:*" in sec.allowed_hosts
    assert "*" not in sec.allowed_hosts
    # Test hosts are NOT allowed in production
    assert "test" not in sec.allowed_hosts
    assert "testserver" not in sec.allowed_hosts
    assert "https://chronicum.neosamptech.uz" in sec.allowed_origins
    assert "https://chronicum.neosamptech.uz:*" in sec.allowed_origins
    assert "https://mcp.example.org:8443" in sec.allowed_origins


@pytest.mark.asyncio
async def test_mcp_http_allows_reverse_proxy_host_without_307_and_blocks_evil_host(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("WEB_API_TOKEN", "strong-mcp-bearer-token-9999")
    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("WEB_ORIGIN", "https://chronicum.neosamptech.uz")
    monkeypatch.setenv("CORS_ORIGINS", "https://chronicum.neosamptech.uz")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "chronicum.neosamptech.uz")
    monkeypatch.setenv("ALLOW_PLACEHOLDER_SECRETS", "false")
    get_settings.cache_clear()

    import app.main as main_mod

    mcp_server = main_mod._mcp_server
    assert mcp_server is not None

    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "1.0"},
        },
    }
    headers_ok = {
        "Authorization": "Bearer strong-mcp-bearer-token-9999",
        "Host": "chronicum.neosamptech.uz",
        "Origin": "https://chronicum.neosamptech.uz",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    try:
        async with mcp_server.session_manager.run():
            transport = httpx.ASGITransport(app=main_mod.app)
            async with httpx.AsyncClient(transport=transport, base_url="https://chronicum.neosamptech.uz") as client:
                # 1. /mcp (without trailing slash) must NOT 307 redirect and must NOT 421
                resp_no_slash = await client.post("/mcp", headers=headers_ok, content=json.dumps(payload), follow_redirects=False)
                assert resp_no_slash.status_code == 200, resp_no_slash.text

                # 2. /mcp/ with allowed Host & Origin succeeds
                resp_slash = await client.post("/mcp/", headers=headers_ok, content=json.dumps(payload), follow_redirects=False)
                assert resp_slash.status_code == 200, resp_slash.text

                # 3. Unknown Host header gets 421 Invalid Host header
                resp_bad_host = await client.post(
                    "/mcp/",
                    headers={**headers_ok, "Host": "evil.attacker.example"},
                    content=json.dumps(payload),
                    follow_redirects=False,
                )
                assert resp_bad_host.status_code == 421

                # 4. Unknown Origin header gets 403 Invalid Origin header
                resp_bad_origin = await client.post(
                    "/mcp/",
                    headers={**headers_ok, "Origin": "https://evil.attacker.example"},
                    content=json.dumps(payload),
                    follow_redirects=False,
                )
                assert resp_bad_origin.status_code == 403
    finally:
        get_settings.cache_clear()
        main_mod._mcp_server.session_manager.security_settings = build_mcp_transport_security(get_settings())


def test_resolve_media_proxy_url_validation():
    assert resolve_media_proxy_url(Settings(_env_file=None, media_proxy_url="")) == ""
    assert (
        resolve_media_proxy_url(Settings(_env_file=None, media_proxy_url="  socks5h://127.0.0.1:40000  "))
        == "socks5h://127.0.0.1:40000"
    )
    assert (
        resolve_media_proxy_url(Settings(_env_file=None, media_proxy_url="http://127.0.0.1:8888"))
        == "http://127.0.0.1:8888"
    )
    with pytest.raises(ValueError, match="Invalid MEDIA_PROXY_URL"):
        resolve_media_proxy_url(Settings(_env_file=None, media_proxy_url="ftp://127.0.0.1:21"))


def test_media_proxy_url_wired_into_ytdlp_and_pipelines(monkeypatch, tmp_path):
    proxy = "socks5h://127.0.0.1:40000"
    monkeypatch.setenv("MEDIA_PROXY_URL", proxy)
    get_settings.cache_clear()

    try:
        opts = youtube._ytdlp_opts(tmp_path, proxy=proxy)
        assert opts["proxy"] == proxy

        # TikTok HTML + TikWM POST via curl_cffi
        seen_creq: list[tuple[str, dict]] = []

        class _FakeResp:
            text = "<html></html>"
            status_code = 200
            content = b"<html><title>Test</title><body><p>" + (b"hello world " * 20) + b"</p></body></html>"
            encoding = "utf-8"
            headers = {}

            def raise_for_status(self):
                return None

            def json(self):
                return {"code": 0, "data": {"id": "1"}}

        import curl_cffi.requests as creq

        def fake_get(url, **kwargs):
            seen_creq.append(("get:" + url, kwargs))
            return _FakeResp()

        def fake_post(url, **kwargs):
            seen_creq.append(("post:" + url, kwargs))
            return _FakeResp()

        monkeypatch.setattr(creq, "get", fake_get)
        monkeypatch.setattr(creq, "post", fake_post)
        monkeypatch.setattr(tiktok, "validate_public_http_url_sync", lambda u: u)
        monkeypatch.setattr("app.net_safety.validate_public_http_url_sync", lambda u: u)

        tiktok.fetch_tiktok_html("https://www.tiktok.com/@u/video/123")
        tiktok._post_tikwm_once("https://www.tiktok.com/@u/video/123", timeout=10.0, headers={}, proxy=proxy)
        web_reader._fetch_with_curl_cffi_sync("https://example.com/article")

        assert any(k == "get:https://www.tiktok.com/@u/video/123" and kw.get("proxy") == proxy for k, kw in seen_creq)
        assert any(k.startswith("post:") and kw.get("proxy") == proxy for k, kw in seen_creq)
        assert any(k == "get:https://example.com/article" and kw.get("proxy") == proxy for k, kw in seen_creq)

        # Instagram httpx.Client receives proxy kwarg
        seen_httpx_kwargs: list[dict] = []

        class _FakeClient:
            def __init__(self, **kwargs):
                seen_httpx_kwargs.append(kwargs)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def get(self, url, **kwargs):
                return SimpleNamespace(text="<html></html>", raise_for_status=lambda: None)

            def post(self, url, **kwargs):
                return SimpleNamespace(text="{}", json=lambda: {}, raise_for_status=lambda: None)

        monkeypatch.setattr(httpx, "Client", _FakeClient)
        with pytest.raises(RuntimeError):
            instagram.download_instagram_public("https://www.instagram.com/p/ABC123/", tmp_path / "ig")
        assert seen_httpx_kwargs and seen_httpx_kwargs[0].get("proxy") == proxy
    finally:
        get_settings.cache_clear()


def test_production_hardening_disables_unsafe_flags(monkeypatch):
    # An explicit ALLOW_PLACEHOLDER_SECRETS (e.g. set by CI) counts as an opt-in and is respected
    # by design; this test checks the defaults, so isolate it from the environment.
    monkeypatch.delenv("ALLOW_PLACEHOLDER_SECRETS", raising=False)
    prod = Settings(
        _env_file=None,
        app_env="production",
        web_api_token="strong-prod-web-token-12345",
        jwt_secret="0123456789abcdef0123456789abcdef",
        dev_auto_login_owner=True,
        allow_admin_token=True,
        allow_query_token=True,
        api_docs_enabled=True,
    )
    assert prod.is_production is True
    assert prod.dev_auto_login_owner is False
    assert prod.allow_admin_token is False
    assert prod.allow_query_token is False
    assert prod.api_docs_enabled is False
    assert prod.registration_open is False
    assert prod.allow_placeholder_secrets is False
    prod.validate_security_posture()

    bad_prod = Settings(
        _env_file=None,
        app_env="production",
        web_api_token="chronicum-dev-token",
        jwt_secret="short",
    )
    with pytest.raises(RuntimeError, match="WEB_API_TOKEN"):
        bad_prod.validate_security_posture()


@pytest.mark.asyncio
async def test_require_auth_blocks_admin_token_in_production_without_google(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("WEB_API_TOKEN", "strong-prod-token-987654")
    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("ALLOW_ADMIN_TOKEN", "true")
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    get_settings.cache_clear()

    async def _no_api_token(_session, _token):
        return None

    monkeypatch.setattr("app.api.deps.lookup_api_token", _no_api_token)

    try:
        with pytest.raises(Exception) as exc_info:
            await require_auth(authorization="Bearer strong-prod-token-987654", token=None, session=object())  # type: ignore[arg-type]
        assert getattr(exc_info.value, "status_code", None) == 401
    finally:
        get_settings.cache_clear()


def test_sqlite_process_lock_prevents_second_process(tmp_path):
    db_file = tmp_path / "chronicum.db"
    db_file.write_bytes(b"")
    lock1 = acquire_sqlite_process_lock(db_file)
    try:
        with pytest.raises(RuntimeError, match="already held"):
            acquire_sqlite_process_lock(db_file)
    finally:
        lock1.release()

    # Re-acquiring succeeds after clean release
    lock2 = acquire_sqlite_process_lock(db_file)
    lock2.release()
