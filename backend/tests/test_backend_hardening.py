"""SSRF guard, rate limits / brute force lockout, body cap, headers, CORS, docs, errors, OAuth state."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import net_safety
from app.config import Settings, get_settings
from app.db import configure_sqlite_engine, get_session
from app.log_redact import redact_text
from app.main import app as fastapi_app
from app.net_safety import UnsafeURLError, guarded_async_client_kwargs, validate_public_http_url
from app.security_middleware import reset_rate_limits
from app.services.schema_migrate import ensure_schema
from app.services.upload_sniff import content_matches_kind

# --------------------------------------------------------------------------- SSRF


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.8.9.10:8010/health",
        "http://10.1.2.3/",
        "http://172.16.0.1/",
        "http://172.31.255.255/",
        "http://192.168.68.110:8010/api/settings",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[fe80::1]/",
        "http://localhost:8010/",
        "http://metadata.google.internal/",
        "http://printer.local/",
        "file:///etc/passwd",
        "gopher://example.com/",
        "ftp://example.com/x",
        "http:///nohost",
    ],
)
async def test_ssrf_blocks_private_loopback_metadata_and_bad_schemes(url):
    with pytest.raises(UnsafeURLError):
        await validate_public_http_url(url)
    with pytest.raises(UnsafeURLError):
        net_safety.validate_public_http_url_sync(url)


@pytest.mark.asyncio
async def test_ssrf_checks_dns_answers(monkeypatch):
    monkeypatch.setattr(net_safety, "resolve_host", lambda host, port: {"93.184.216.34", "10.0.0.7"})
    with pytest.raises(UnsafeURLError, match="10.0.0.7"):
        await validate_public_http_url("https://rebind.example/")
    monkeypatch.setattr(net_safety, "resolve_host", lambda host, port: {"93.184.216.34"})
    assert await validate_public_http_url("https://example.com/a?b=1") == "https://example.com/a?b=1"


@pytest.mark.asyncio
async def test_guarded_client_rechecks_every_redirect_hop():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    kwargs = guarded_async_client_kwargs(follow_redirects=True, transport=httpx.MockTransport(handler))
    async with httpx.AsyncClient(**kwargs) as client:
        with pytest.raises(UnsafeURLError):
            await client.get("https://public.example/start")
    assert seen == ["https://public.example/start"]


@pytest.mark.asyncio
async def test_verify_url_never_fetches_private_targets(monkeypatch):
    from app.services import verify

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, text="<title>secret</title>", headers={"content-type": "text/html"})

    real = httpx.AsyncClient
    monkeypatch.setattr(verify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    verify._CACHE.clear()
    res = await verify.verify_url("http://169.254.169.254/latest/meta-data/iam")
    assert res["verified"] == "no" and res["page_title"] is None
    assert calls == []

    # public redirect to a private address is caught on the hop
    def redirecting(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.host == "short.example":
            return httpx.Response(301, headers={"location": "http://127.0.0.1:8010/api/settings"})
        return httpx.Response(200, text="<title>x</title>", headers={"content-type": "text/html"})

    monkeypatch.setattr(verify.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(redirecting), **kw))
    verify._CACHE.clear()
    res = await verify.verify_url("https://short.example/abc")
    assert res["verified"] == "no"
    assert calls == ["https://short.example/abc"]


def test_curl_cffi_fallback_refuses_private_url(monkeypatch):
    curl = pytest.importorskip("curl_cffi.requests")
    from app.pipelines.web_reader import _fetch_with_curl_cffi_sync

    called: list[str] = []
    monkeypatch.setattr(curl, "get", lambda url, **kw: called.append(url))
    assert _fetch_with_curl_cffi_sync("http://127.0.0.1:8010/api/settings") is None
    assert called == []


# --------------------------------------------------------------------------- app-level


def _live_cors_origins() -> list[str]:
    """Origins bound into CORSMiddleware at app import (may differ from a developer's .env)."""
    from fastapi.middleware.cors import CORSMiddleware

    for m in fastapi_app.user_middleware:
        if m.cls is CORSMiddleware:
            return list(m.kwargs.get("allow_origins") or [])
    stack = fastapi_app.middleware_stack
    while stack is not None:
        if type(stack).__name__ == "CORSMiddleware":
            return list(getattr(stack, "allow_origins", None) or [])
        stack = getattr(stack, "app", None)
    return list(get_settings().cors_origin_list)


async def _client(tmp_path: Path, monkeypatch, **env: str):
    db = tmp_path / "hardening.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db.as_posix()}")
    monkeypatch.setenv("WEB_API_TOKEN", "a-strong-admin-token-for-tests")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    reset_rate_limits()
    engine = create_async_engine(f"sqlite+aiosqlite:///{db.as_posix()}", future=True)
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override():
        async with factory() as s:
            yield s

    fastapi_app.dependency_overrides[get_session] = _override
    transport = httpx.ASGITransport(app=fastapi_app, client=("203.0.113.9", 5555))
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    return client, engine


async def _close(client, engine):
    await client.aclose()
    await engine.dispose()
    fastapi_app.dependency_overrides.pop(get_session, None)


@pytest.mark.asyncio
async def test_heavy_endpoint_rate_limit_returns_human_429(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch, RATE_LIMIT_ENABLED="true", RATE_LIMIT_HEAVY_PER_MIN="2")
    try:
        codes = [(await client.post("/api/search", json={"query": "x"})).status_code for _ in range(2)]
        assert 429 not in codes
        r = await client.post("/api/search", json={"query": "x"})
        assert r.status_code == 429
        assert int(r.headers["retry-after"]) >= 1
        detail = r.json()["detail"]
        assert detail.startswith("Слишком много запросов") and "Подождите" in detail
        # other buckets are independent
        assert (await client.get("/api/materials")).status_code == 401
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_bruteforce_distinct_bad_tokens_lock_the_ip(tmp_path, monkeypatch):
    client, engine = await _client(
        tmp_path, monkeypatch, RATE_LIMIT_ENABLED="true", AUTH_FAIL_DISTINCT_TOKENS="3"
    )
    try:
        # the same stale token repeated (e.g. a polling UI) never locks
        for _ in range(5):
            r = await client.get("/api/materials", headers={"Authorization": "Bearer stale-token-1"})
            assert r.status_code == 401
        for i in range(2, 4):
            await client.get("/api/materials", headers={"Authorization": f"Bearer guess-{i}"})
        r = await client.get("/api/materials", headers={"Authorization": "Bearer a-strong-admin-token-for-tests"})
        assert r.status_code == 429
        assert "авторизации" in r.json()["detail"]
        # login itself stays reachable to recover
        assert (await client.get("/api/auth/status")).status_code == 200
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_body_limit_security_headers_cors_and_hidden_docs(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch, MAX_REQUEST_BODY_MB="1")
    try:
        big = b"{" + b" " * (2 * 1024 * 1024) + b"}"
        r = await client.post(
            "/api/materials/note",
            content=big,
            headers={"Content-Type": "application/json", "Authorization": "Bearer a-strong-admin-token-for-tests"},
        )
        assert r.status_code == 413 and "Слишком большой запрос" in r.json()["detail"]

        r = await client.get("/health")
        assert r.status_code == 200
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["x-frame-options"] == "DENY"
        assert "default-src 'none'" in r.headers["content-security-policy"]
        assert "groq_llm_model" not in r.json() and "usage_alert" not in r.json()

        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await client.get(path)).status_code == 404

        evil = await client.options(
            "/api/materials",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        assert evil.headers.get("access-control-allow-origin") is None
        # Middleware is configured at import from local .env / defaults — assert against that list.
        allowed = _live_cors_origins()
        assert allowed, "CORSMiddleware has no allow_origins"
        good = allowed[0]
        ok = await client.options(
            "/api/materials",
            headers={"Origin": good, "Access-Control-Request-Method": "GET"},
        )
        assert ok.headers.get("access-control-allow-origin") == good
    finally:
        await _close(client, engine)


def test_cors_never_falls_back_to_wildcard():
    s = Settings(_env_file=None, cors_origins="*, ,", web_origin="http://127.0.0.1:3000")
    assert s.cors_origin_list == ["http://127.0.0.1:3000"]
    assert "*" not in Settings(_env_file=None, cors_origins="*,https://app.example").cors_origin_list


@pytest.mark.asyncio
async def test_unhandled_errors_do_not_leak_tracebacks(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch)

    @fastapi_app.get("/api/__test_boom")
    async def _boom():
        raise RuntimeError("db password=hunter2 at /srv/secret/path")

    try:
        transport = httpx.ASGITransport(app=fastapi_app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            r = await c.get("/api/__test_boom")
        assert r.status_code == 500
        assert "hunter2" not in r.text and "Traceback" not in r.text
        assert r.json()["detail"].startswith("Внутренняя ошибка сервера")
    finally:
        fastapi_app.router.routes[:] = [
            rt for rt in fastapi_app.router.routes if getattr(rt, "path", "") != "/api/__test_boom"
        ]
        await _close(client, engine)


@pytest.mark.asyncio
async def test_oauth_callback_requires_matching_state_cookie(tmp_path, monkeypatch):
    client, engine = await _client(
        tmp_path,
        monkeypatch,
        GOOGLE_CLIENT_ID="cid.apps.googleusercontent.com",
        GOOGLE_CLIENT_SECRET="test-client-secret",
        WEB_ORIGIN="http://127.0.0.1:3000",
    )
    exchanged: list[str] = []

    async def fake_exchange(code, settings=None):
        exchanged.append(code)
        return {"sub": "g-1", "email": "u@example.com", "email_verified": True, "name": "U"}

    monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
    try:
        login = await client.get("/api/auth/google")
        assert login.status_code in {302, 307}
        cookie = login.cookies.get("chr_oauth_state")
        assert cookie and f"state={cookie}" in login.headers["location"]
        set_cookie = login.headers["set-cookie"].lower()
        assert "httponly" in set_cookie and "samesite=lax" in set_cookie

        client.cookies.clear()
        forged = await client.get("/api/auth/google/callback", params={"code": "attacker-code", "state": "x"})
        assert "error=state_mismatch" in forged.headers["location"]
        assert exchanged == []

        client.cookies.set("chr_oauth_state", cookie, path="/api/auth")
        good = await client.get("/api/auth/google/callback", params={"code": "real-code", "state": cookie})
        assert "#token=" in good.headers["location"]
        assert exchanged == ["real-code"]
    finally:
        await _close(client, engine)


# --------------------------------------------------------------------------- uploads & logs


def test_upload_sniffing_matches_declared_kind():
    assert content_matches_kind("pdf", b"%PDF-1.7\n...")
    assert not content_matches_kind("pdf", b"MZ\x90\x00 this is an exe")
    assert content_matches_kind("image", b"\x89PNG\r\n\x1a\n....")
    assert content_matches_kind("image", b"\xff\xd8\xff\xe0..JFIF")
    assert not content_matches_kind("image", b"<svg onload=alert(1)>")
    assert content_matches_kind("video", b"\x00\x00\x00\x18ftypmp42....")
    assert content_matches_kind("voice", b"OggS\x00\x02....")
    assert content_matches_kind("voice", b"ID3\x04\x00....")
    assert not content_matches_kind("video", b"<html><script>")
    assert content_matches_kind("note", "просто текст заметки".encode())
    assert not content_matches_kind("note", b"\x00\x01\x02binary")


def test_redaction_covers_jwt_telegram_github_oauth_codes():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlX2hlcmVfMTIz"
    text = (
        f"session {jwt} bot 1234567890:AAH5b-abcdefghijklmnopqrstuvwxyz12345 "
        "gh ghp_abcdefghijklmnopqrstuvwxyz0123 GOCSPX-abcdefghijklmn "
        "GET /api/auth/google/callback?code=4/0AfJohXn1234567890abcdef&scope=email exit code=1"
    )
    out = redact_text(text)
    for secret in (jwt, "AAH5b-abcdef", "ghp_abcdef", "GOCSPX-abcdef", "4/0AfJohXn"):
        assert secret not in out
    assert "code=***" in out and "exit code=1" in out
