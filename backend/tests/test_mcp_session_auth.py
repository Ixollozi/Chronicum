"""Live Streamable HTTP session: per-user tokens reach tool calls; malformed tokens stop at the gateway."""

from __future__ import annotations

import json

import httpx
import pytest

import chronicum_mcp.client as cm
from chronicum_mcp.request_token import get_request_bearer

USER_A = "chr_" + "A" * 43
USER_B = "chr_" + "B" * 43
H = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


@pytest.fixture
def prod_env(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("WEB_API_TOKEN", "strong-mcp-bearer-token-9999")
    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("WEB_ORIGIN", "https://chronicum.neosamptech.uz")
    monkeypatch.setenv("CORS_ORIGINS", "https://chronicum.neosamptech.uz")
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "localhost,chronicum.neosamptech.uz")
    monkeypatch.setenv("ALLOW_PLACEHOLDER_SECRETS", "false")
    from app.config import get_settings

    async def accept_known_users(token: str) -> bool:
        # USER_A/USER_B stand for live personal tokens; the DB check itself is covered in test_mcp_cloud.
        return token in (USER_A, USER_B)

    monkeypatch.setattr("app.mcp_http.validate_user_token", accept_known_users)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _spy_client(monkeypatch):
    seen: list[str | None] = []
    original = cm.ChronicumClient.__init__

    def spy(self, *args, **kwargs):
        seen.append(get_request_bearer())
        original(self, *args, **kwargs)

    monkeypatch.setattr(cm.ChronicumClient, "__init__", spy)
    return seen


async def _open_session(client: httpx.AsyncClient, token: str) -> str:
    init = {
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "test", "version": "1"}},
    }
    r = await client.post("/", json=init, headers={**H, "authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    sid = r.headers["mcp-session-id"]
    await client.post("/", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                      headers={**H, "authorization": f"Bearer {token}", "mcp-session-id": sid})
    return sid


@pytest.mark.asyncio
async def test_each_call_uses_its_own_personal_token(prod_env, monkeypatch):
    from app.mcp_http import build_mcp_asgi

    seen = _spy_client(monkeypatch)
    mcp, app = build_mcp_asgi(force_rebuild=True)
    assert app is not None
    async with mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            sid = await _open_session(client, USER_A)
            call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {"name": "health", "arguments": {}}}
            for token in (USER_A, USER_B):
                seen.clear()
                await client.post("/", json=call, headers={
                    **H, "authorization": f"Bearer {token}", "mcp-session-id": sid})
                assert seen == [token], (token, seen)


@pytest.mark.asyncio
async def test_malformed_token_is_rejected_at_gateway_without_backend_call(prod_env, monkeypatch):
    from app.mcp_http import build_mcp_asgi

    seen = _spy_client(monkeypatch)
    mcp, app = build_mcp_asgi(force_rebuild=True)
    async with mcp.session_manager.run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            r = await client.post("/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                             "params": {}},
                                  headers={**H, "authorization": "Bearer chr_short"})
            assert r.status_code == 401
            body = json.loads(r.text)
            assert body["error"] == "invalid_token"
            assert seen == []
