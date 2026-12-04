"""Google OAuth LAN / nip.io host canonicalization and allowed return-origin handling."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import configure_sqlite_engine, get_session
from app.main import app as fastapi_app
from app.security_middleware import reset_rate_limits
from app.services.schema_migrate import ensure_schema


async def _client(tmp_path: Path, monkeypatch, *, base_url: str, **env: str):
    db = tmp_path / "oauth_lan.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db.as_posix()}")
    monkeypatch.setenv("WEB_API_TOKEN", "strong-test-token")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid.apps.googleusercontent.com")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("GOOGLE_REDIRECT_URI", "http://192.168.68.110.nip.io:8010/api/auth/google/callback")
    monkeypatch.setenv("WEB_ORIGIN", "http://192.168.68.110.nip.io:3000")
    monkeypatch.setenv(
        "CORS_ORIGINS",
        "http://localhost:3000,http://127.0.0.1:3000,http://192.168.68.110:3000,http://192.168.68.110.nip.io:3000",
    )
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
    transport = httpx.ASGITransport(app=fastapi_app, client=("192.168.68.110", 51234))
    client = httpx.AsyncClient(transport=transport, base_url=base_url)
    return client, engine


async def _close(client, engine):
    await client.aclose()
    await engine.dispose()
    fastapi_app.dependency_overrides.pop(get_session, None)


@pytest.mark.asyncio
async def test_google_login_canonicalizes_wrong_api_host_before_setting_cookie(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch, base_url="http://192.168.68.110:8010")
    try:
        r = await client.get(
            "/api/auth/google",
            headers={"Referer": "http://192.168.68.110:3000/"},
        )
        assert r.status_code in {302, 307}
        loc = r.headers["location"]
        parsed = urlparse(loc)
        assert parsed.scheme == "http"
        assert parsed.netloc == "192.168.68.110.nip.io:8010"
        assert parsed.path == "/api/auth/google"
        assert parse_qs(parsed.query).get("origin") == ["http://192.168.68.110:3000"]
        # Must NOT set state cookie on the wrong host (192.168.68.110).
        assert "chr_oauth_state" not in (r.headers.get("set-cookie") or "")
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_google_callback_returns_to_allowed_caller_origin_and_clears_cookies(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch, base_url="http://192.168.68.110.nip.io:8010")

    async def fake_exchange(code, settings=None):
        return {"sub": "g-lan-1", "email": "lan@example.com", "email_verified": True, "name": "LAN User"}

    monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
    try:
        login = await client.get(
            "/api/auth/google",
            headers={"Referer": "http://192.168.68.110:3000/"},
        )
        assert login.status_code in {302, 307}
        assert login.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth")
        state = login.cookies.get("chr_oauth_state")
        assert state
        assert login.cookies.get("chr_oauth_origin") == "http%3A%2F%2F192.168.68.110%3A3000"

        cb = await client.get("/api/auth/google/callback", params={"code": "ok-code", "state": state})
        assert cb.status_code in {302, 307}
        assert cb.headers["location"].startswith("http://192.168.68.110:3000/auth/callback#token=")
        set_cookies = "\n".join(cb.headers.get_list("set-cookie")).lower()
        assert "chr_oauth_state=" in set_cookies and "max-age=0" in set_cookies
        assert "chr_oauth_origin=" in set_cookies
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_google_login_ignores_untrusted_referer_and_falls_back_to_web_origin(tmp_path, monkeypatch):
    client, engine = await _client(tmp_path, monkeypatch, base_url="http://192.168.68.110.nip.io:8010")
    try:
        login = await client.get(
            "/api/auth/google",
            headers={"Referer": "https://evil.example/phish"},
        )
        assert login.status_code in {302, 307}
        assert login.cookies.get("chr_oauth_origin") is None

        denied = await client.get("/api/auth/google/callback", params={"error": "access_denied"})
        assert denied.headers["location"] == "http://192.168.68.110.nip.io:3000/auth/callback#error=access_denied"
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_google_login_proxied_via_nextjs_uses_forwarded_host_and_origin(tmp_path, monkeypatch):
    client, engine = await _client(
        tmp_path,
        monkeypatch,
        base_url="http://127.0.0.1:8010",
        GOOGLE_REDIRECT_URI="http://192.168.68.110.nip.io:3000/api/auth/google/callback",
        GOOGLE_REDIRECT_URIS=(
            "http://localhost:3000/api/auth/google/callback,"
            "http://127.0.0.1:3000/api/auth/google/callback,"
            "http://192.168.68.110.nip.io:8010/api/auth/google/callback"
        ),
    )
    try:
        r = await client.get(
            "/api/auth/google",
            headers={
                "X-Forwarded-Host": "192.168.68.110:3000",
                "X-Forwarded-Proto": "http",
            },
        )
        assert r.status_code in {302, 307}
        parsed = urlparse(r.headers["location"])
        assert parsed.scheme == "http"
        assert parsed.netloc == "192.168.68.110.nip.io:3000"
        assert parsed.path == "/api/auth/google"
        assert parse_qs(parsed.query).get("origin") == ["http://192.168.68.110:3000"]
        assert "chr_oauth_state" not in (r.headers.get("set-cookie") or "")
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_google_oauth_full_port3000_proxy_roundtrip(tmp_path, monkeypatch):
    """Browser never touches :8010: login + callback + cookies all run through :3000 proxy."""
    client, engine = await _client(
        tmp_path,
        monkeypatch,
        base_url="http://127.0.0.1:8010",
        GOOGLE_REDIRECT_URI="http://192.168.68.110.nip.io:3000/api/auth/google/callback",
        GOOGLE_REDIRECT_URIS="http://192.168.68.110.nip.io:8010/api/auth/google/callback",
    )
    seen: list[str | None] = []

    async def fake_exchange(code, settings=None, redirect_uri=None):
        seen.append(redirect_uri)
        return {"sub": "g-3000", "email": "p3000@example.com", "email_verified": True, "name": "Port3000"}

    monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
    try:
        fwd = {
            "X-Forwarded-Host": "192.168.68.110.nip.io:3000",
            "X-Forwarded-Proto": "http",
        }
        login = await client.get(
            "/api/auth/google",
            params={"origin": "http://192.168.68.110:3000"},
            headers=fwd,
        )
        assert login.status_code in {302, 307}
        loc = login.headers["location"]
        assert loc.startswith("https://accounts.google.com/o/oauth2/v2/auth")
        qs = parse_qs(urlparse(loc).query)
        assert qs["redirect_uri"] == ["http://192.168.68.110.nip.io:3000/api/auth/google/callback"]
        state = login.cookies.get("chr_oauth_state")
        assert state

        cb = await client.get(
            "/api/auth/google/callback",
            params={"code": "c-3000", "state": state},
            headers=fwd,
        )
        assert cb.status_code in {302, 307}
        assert cb.headers["location"].startswith("http://192.168.68.110:3000/auth/callback#token=")
        assert seen == [None]
    finally:
        await _close(client, engine)


@pytest.mark.asyncio
async def test_google_oauth_supports_localhost_and_legacy_8010_transition(tmp_path, monkeypatch):
    """Both localhost:3000 (bypasses VPN/Squid) and legacy :8010 transition URIs work end-to-end."""
    client, engine = await _client(
        tmp_path,
        monkeypatch,
        base_url="http://127.0.0.1:8010",
        GOOGLE_REDIRECT_URI="http://192.168.68.110.nip.io:3000/api/auth/google/callback",
        GOOGLE_REDIRECT_URIS=(
            "http://localhost:3000/api/auth/google/callback,"
            "http://192.168.68.110.nip.io:8010/api/auth/google/callback"
        ),
    )
    seen_uris: list[str | None] = []

    async def fake_exchange(code, settings=None, redirect_uri=None):
        seen_uris.append(redirect_uri)
        return {"sub": f"g-{code}", "email": f"{code}@example.com", "email_verified": True, "name": "Dual"}

    monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
    try:
        # 1) localhost:3000 via Next.js proxy -> zero nip.io, zero :8010
        fwd_local = {"X-Forwarded-Host": "localhost:3000", "X-Forwarded-Proto": "http"}
        r1 = await client.get("/api/auth/google", headers=fwd_local)
        assert r1.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth")
        assert parse_qs(urlparse(r1.headers["location"]).query)["redirect_uri"] == [
            "http://localhost:3000/api/auth/google/callback"
        ]
        st1 = r1.cookies.get("chr_oauth_state")
        cb1 = await client.get("/api/auth/google/callback", params={"code": "local", "state": st1}, headers=fwd_local)
        assert cb1.headers["location"].startswith("http://localhost:3000/auth/callback#token=")
        assert seen_uris[-1] == "http://localhost:3000/api/auth/google/callback"

        # 2) Legacy :8010 transition URI -> still accepted and exchanged with :8010 redirect_uri
        client.cookies.clear()
        fwd_8010 = {"X-Forwarded-Host": "192.168.68.110.nip.io:8010", "X-Forwarded-Proto": "http"}
        r2 = await client.get("/api/auth/google", headers=fwd_8010)
        assert r2.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth")
        assert parse_qs(urlparse(r2.headers["location"]).query)["redirect_uri"] == [
            "http://192.168.68.110.nip.io:8010/api/auth/google/callback"
        ]
        st2 = r2.cookies.get("chr_oauth_state")
        cb2 = await client.get("/api/auth/google/callback", params={"code": "legacy", "state": st2}, headers=fwd_8010)
        assert cb2.headers["location"].startswith("http://192.168.68.110.nip.io:3000/auth/callback#token=")
        assert seen_uris[-1] == "http://192.168.68.110.nip.io:8010/api/auth/google/callback"

        # 3) Simulated error=access_denied on :3000 without prior cookie returns to :3000
        client.cookies.clear()
        denied = await client.get(
            "/api/auth/google/callback",
            params={"error": "access_denied"},
            headers={"X-Forwarded-Host": "192.168.68.110:3000", "X-Forwarded-Proto": "http"},
        )
        assert denied.headers["location"] == "http://192.168.68.110:3000/auth/callback#error=access_denied"
    finally:
        await _close(client, engine)
