"""Server-first login on a local install: the local user takes the server account id."""

from __future__ import annotations

import json

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import Client, Material, User, UserApiToken, UserSetting
from app.services import auth as auth_svc
from app.services import server_account
from app.services import sync as sync_svc
from app.services.schema_migrate import ensure_schema

SERVER = "https://srv.example"
SERVER_ID = "11111111-2222-3333-4444-555555555555"
PROFILE = {
    "id": SERVER_ID,
    "email": "owner@example.com",
    "email_verified": True,
    "username": "owner",
    "name": "Owner",
    "picture_url": None,
    "is_admin": False,
    "is_owner": True,
}


async def _make_app(monkeypatch, tmp_path, **env):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'local.db'}"
    storage = tmp_path / "storage"
    storage.mkdir()
    base_env = {
        "DATABASE_URL": db_url,
        "STORAGE_PATH": str(storage),
        "JWT_SECRET": "test-jwt-secret-key-32-chars-minimum",
        "APP_SECRET_KEY": "test-app-secret-key-32-chars-minimum",
        "WEB_API_TOKEN": "test-admin-token-value",
        "ALLOW_ADMIN_TOKEN": "false",
        "ALLOW_PLACEHOLDER_SECRETS": "false",
        "PASSWORD_AUTH_ENABLED": "true",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "CHRONICUM_SYNC_REMOTE_URL": SERVER,
        "CHRONICUM_SYNC_AUTO": "false",
    }
    base_env.update(env)
    for k, v in base_env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()
    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _session():
        async with factory() as s:
            yield s

    import app.db as app_db

    monkeypatch.setattr(app_db, "engine", engine)
    monkeypatch.setattr(app_db, "SessionLocal", factory)
    app.dependency_overrides[app_db.get_session] = _session
    monkeypatch.setattr(sync_svc, "start_catch_up", lambda: None)
    return engine, factory


def _fake_server(monkeypatch, *, result):
    calls: list[tuple[str, str]] = []

    async def fake(base, username, password):
        calls.append((username, password))
        return result

    monkeypatch.setattr(server_account, "_fetch_server_session", fake)
    return calls


async def _login(username: str, password: str, headers: dict | None = None) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post("/api/auth/login", json={"username": username, "password": password}, headers=headers or {})


async def _me(token: str) -> dict:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        r = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200, r.text
        return r.json()


async def _cleanup(engine):
    app.dependency_overrides.clear()
    await engine.dispose()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_new_device_gets_server_user_id_and_sees_synced_rows(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _fake_server(monkeypatch, result=("server-session-token", dict(PROFILE)))
        r = await _login("owner", "pw-strong-123")
        assert r.status_code == 200, r.text
        me = await _me(r.json()["token"])
        assert me["id"] == SERVER_ID
        assert me["is_owner"] is True

        sess = sync_svc.load_remote_session()
        assert sess and sess["user_id"] == SERVER_ID and sess["token"] == "server-session-token"
        assert sync_svc.session_user_id() == SERVER_ID

        async with factory() as s:
            user = await s.get(User, SERVER_ID)
            # Offline login on this device keeps working: hash of the same password.
            assert auth_svc.verify_password(user.password_hash, "pw-strong-123")
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_existing_local_user_is_merged_into_server_id(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    old_id = "aaaaaaaa-0000-0000-0000-000000000000"
    try:
        async with factory() as s:
            s.add(
                User(
                    id=old_id,
                    email="owner@example.com",
                    email_norm="owner@example.com",
                    email_verified=True,
                    google_sub="google-sub-1",
                    is_owner=True,
                )
            )
            await s.flush()
            s.add_all(
                [
                    Material(id="m1", source_type="note", user_id=old_id, title="one"),
                    Material(id="m2", source_type="note", user_id=old_id, title="two"),
                    Client(id="c1", display_name="Client", user_id=old_id),
                    UserSetting(user_id=old_id, key="personal_profile", value="{}"),
                    UserApiToken(user_id=old_id, token_hash="h" * 64, token_prefix="chr_x"),
                ]
            )
            await s.commit()

        _fake_server(monkeypatch, result=("srv-token", dict(PROFILE)))
        r = await _login("owner@example.com", "pw-strong-123")
        assert r.status_code == 200, r.text
        assert (await _me(r.json()["token"]))["id"] == SERVER_ID

        async with factory() as s:
            assert await s.get(User, old_id) is None
            user = await s.get(User, SERVER_ID)
            assert user.google_sub == "google-sub-1"
            assert user.is_owner is True
            owners = {m.user_id for m in (await s.execute(select(Material))).scalars()}
            assert owners == {SERVER_ID}
            assert (await s.get(Client, "c1")).user_id == SERVER_ID
            assert (await s.get(UserSetting, (SERVER_ID, "personal_profile"))) is not None
            tok = (await s.execute(select(UserApiToken))).scalars().one()
            assert tok.user_id == SERVER_ID
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_second_login_keeps_same_user_and_does_not_duplicate(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _fake_server(monkeypatch, result=("t1", dict(PROFILE)))
        assert (await _login("owner", "pw-strong-123")).status_code == 200
        _fake_server(monkeypatch, result=("t2", dict(PROFILE)))
        assert (await _login("owner", "pw-strong-123")).status_code == 200
        async with factory() as s:
            users = list((await s.execute(select(User))).scalars())
            assert [u.id for u in users] == [SERVER_ID]
        assert sync_svc.load_remote_session()["token"] == "t2"
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_server_refuses_and_no_local_account_returns_invalid_credentials(monkeypatch, tmp_path):
    engine, _ = await _make_app(monkeypatch, tmp_path)
    try:
        refused = server_account.ServerLoginOutcome(
            error=auth_svc.AuthError(401, "invalid_credentials", "Неверный логин/почта или пароль.")
        )
        _fake_server(monkeypatch, result=refused)
        r = await _login("owner", "wrong")
        assert r.status_code == 401
        assert r.json()["code"] == "invalid_credentials"
        assert sync_svc.load_remote_session() is None
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_server_unreachable_falls_back_to_local_account(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        async with factory() as s:
            s.add(
                User(
                    id=SERVER_ID,
                    username="owner",
                    username_norm="owner",
                    password_hash=auth_svc.hash_password("pw-strong-123"),
                )
            )
            await s.commit()
        _fake_server(monkeypatch, result=server_account.ServerLoginOutcome())
        r = await _login("owner", "pw-strong-123")
        assert r.status_code == 200, r.text
        assert (await _me(r.json()["token"]))["id"] == SERVER_ID
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_proxied_request_never_calls_the_server_again(monkeypatch, tmp_path):
    engine, _ = await _make_app(monkeypatch, tmp_path)
    try:
        calls = _fake_server(monkeypatch, result=("t", dict(PROFILE)))
        r = await _login("owner", "pw", headers={server_account.PROXY_HEADER: "1"})
        assert r.status_code == 401
        assert calls == []
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_production_server_does_not_proxy_logins(monkeypatch, tmp_path):
    engine, _ = await _make_app(monkeypatch, tmp_path, APP_ENV="production", ALLOW_PLACEHOLDER_SECRETS="false")
    try:
        assert server_account.server_login_enabled(get_settings()) is False
    finally:
        await _cleanup(engine)


async def _mint(token: str) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        return await c.post("/api/auth/mcp-key", headers={"Authorization": f"Bearer {token}"})


@pytest.mark.asyncio
async def test_mcp_key_is_minted_on_server_when_device_signed_in_there(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _fake_server(monkeypatch, result=("srv-session", dict(PROFILE)))
        local_token = (await _login("owner", "pw-strong-123")).json()["token"]
        seen: list[dict] = []

        async def fake_mint(sess, *, label=server_account.MCP_KEY_LABEL):
            seen.append(dict(sess))
            return "chr_" + "s" * 43

        monkeypatch.setattr(server_account, "mint_server_mcp_key", fake_mint)
        r = await _mint(local_token)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body == {"token": "chr_" + "s" * 43, "mcp_url": f"{SERVER}/mcp", "minted_on": "server"}
        assert seen and seen[0]["token"] == "srv-session"
        async with factory() as s:
            # Nothing minted locally: the local DB cannot validate claude.ai calls anyway.
            assert list((await s.execute(select(UserApiToken))).scalars()) == []
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_mcp_key_is_minted_locally_without_server_sign_in(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path, CHRONICUM_SYNC_REMOTE_URL="")
    try:
        async with factory() as s:
            user = User(id=SERVER_ID, username="owner", username_norm="owner")
            s.add(user)
            await s.commit()
            token = auth_svc.issue_session_jwt(user, get_settings())
        r = await _mint(token)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["minted_on"] == "local" and body["mcp_url"] is None
        assert body["token"].startswith("chr_") and len(body["token"]) >= 36
        async with factory() as s:
            row = (await s.execute(select(UserApiToken))).scalars().one()
            assert row.user_id == SERVER_ID and row.label == server_account.MCP_KEY_LABEL
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_mint_server_mcp_key_expired_session_is_409_and_forgotten(monkeypatch, tmp_path):
    monkeypatch.setattr(sync_svc, "resolve_storage_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(sync_svc, "ensure_storage", lambda *a, **k: None)
    sync_svc.save_remote_session(SERVER, "old", "owner", user_id=SERVER_ID)
    real = httpx.AsyncClient

    def expired(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/auth/tokens"
        return httpx.Response(401, json={"detail": "expired"})

    monkeypatch.setattr(
        server_account.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(expired), **kw)
    )
    with pytest.raises(auth_svc.AuthError) as err:
        await server_account.mint_server_mcp_key(sync_svc.load_remote_session())
    assert err.value.status_code == 409 and err.value.code == "server_session_expired"
    assert sync_svc.load_remote_session() is None


@pytest.mark.asyncio
async def test_fetch_server_session_parses_login_and_profile(monkeypatch):
    seen: list[tuple[str, str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        seen.append((request.method, request.url.path, dict(request.headers)))
        if request.url.path == "/api/auth/login":
            assert body == {"username": "owner", "password": "pw"}
            return httpx.Response(200, json={"token": "srv"})
        if request.url.path == "/api/auth/me":
            assert request.headers["authorization"] == "Bearer srv"
            return httpx.Response(200, json=PROFILE)
        return httpx.Response(404)

    real = httpx.AsyncClient
    monkeypatch.setattr(
        server_account.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(handler), **kw)
    )
    token, profile = await server_account._fetch_server_session(SERVER, "owner", "pw")
    assert token == "srv" and profile["id"] == SERVER_ID
    assert seen[0][2].get(server_account.PROXY_HEADER.lower()) == "1"


@pytest.mark.asyncio
async def test_fetch_server_session_refused_and_unreachable(monkeypatch):
    real = httpx.AsyncClient

    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Неверный логин/почта или пароль.", "code": "invalid_credentials"})

    monkeypatch.setattr(
        server_account.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(refused), **kw)
    )
    out = await server_account._fetch_server_session(SERVER, "owner", "bad")
    assert isinstance(out, server_account.ServerLoginOutcome)
    assert out.error is not None and out.error.code == "invalid_credentials"

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    monkeypatch.setattr(
        server_account.httpx, "AsyncClient", lambda *a, **kw: real(*a, transport=httpx.MockTransport(down), **kw)
    )
    out = await server_account._fetch_server_session(SERVER, "owner", "pw")
    assert isinstance(out, server_account.ServerLoginOutcome)
    assert out.token is None and out.error is None
