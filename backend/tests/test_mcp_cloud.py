"""One-link MCP: OAuth for MCP clients, cloud skills/rules, external MCP proxy, local agent sync."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import secrets
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import User
from app.services import agent_docs as docs_svc
from app.services import auth as auth_svc
from app.services import mcp_upstreams
from app.services.schema_migrate import ensure_schema

REDIRECT = "https://claude.ai/api/mcp/auth_callback"


async def _make_app(monkeypatch, tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'cloud.db'}"
    storage = tmp_path / "storage"
    storage.mkdir()
    for k, v in {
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
        "CHRONICUM_SYNC_REMOTE_URL": "",
        "CHRONICUM_SYNC_AUTO": "false",
    }.items():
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
    return engine, factory


async def _user(factory, uid: str, email: str, *, owner: bool = False) -> tuple[User, str]:
    async with factory() as s:
        u = User(id=uid, email=email, email_norm=email, username=uid[:8], username_norm=uid[:8], is_owner=owner)
        s.add(u)
        await s.commit()
        return u, auth_svc.issue_session_jwt(u)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="https://chronicum.example",
        headers={"x-forwarded-proto": "https"},
    )


async def _cleanup(engine):
    app.dependency_overrides.clear()
    await engine.dispose()
    get_settings.cache_clear()


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


# --------------------------------------------------------------------------- OAuth


@pytest.mark.asyncio
async def test_oauth_full_flow_issues_a_working_revocable_key(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _u, jwt = await _user(factory, "u-owner-0001", "owner@example.com", owner=True)
        async with _client() as c:
            prm = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
            assert prm["resource"] == "https://chronicum.example/mcp"
            assert prm["authorization_servers"] == ["https://chronicum.example"]
            meta = (await c.get("/.well-known/oauth-authorization-server")).json()
            # Public host: consent page on the same origin even if WEB_ORIGIN still says localhost.
            assert meta["authorization_endpoint"] == "https://chronicum.example/oauth/authorize"
            assert meta["code_challenge_methods_supported"] == ["S256"]
            assert (await c.get("/.well-known/openid-configuration")).json()["issuer"] == meta["issuer"]

            reg = await c.post("/api/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT]})
            assert reg.status_code == 201, reg.text
            client_id = reg.json()["client_id"]

            verifier, challenge = _pkce()
            params = {
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st-1",
                "resource": "https://chronicum.example/mcp",
            }
            check = (await c.post("/api/oauth/authorize/check", json=params)).json()
            assert check["client_name"] == "Claude" and check["redirect_host"] == "claude.ai" and check["error"] is None

            # Consent needs a signed-in user.
            assert (await c.post("/api/oauth/authorize", json=params)).status_code == 401
            r = await c.post("/api/oauth/authorize", json=params, headers={"Authorization": f"Bearer {jwt}"})
            assert r.status_code == 200, r.text
            target = urlparse(r.json()["redirect_to"])
            q = parse_qs(target.query)
            assert f"{target.scheme}://{target.netloc}{target.path}" == REDIRECT
            assert q["state"] == ["st-1"]
            code = q["code"][0]

            form = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": REDIRECT,
                "client_id": client_id,
                "code_verifier": "x" * 50,
            }
            bad = await c.post("/api/oauth/token", data=form)
            assert bad.status_code == 400 and bad.json()["error"] == "invalid_grant"

            form["code_verifier"] = verifier
            tok = await c.post("/api/oauth/token", data=form)
            assert tok.status_code == 200, tok.text
            access = tok.json()["access_token"]
            assert tok.json()["token_type"] == "Bearer" and access.startswith("chr_")

            # Single use.
            again = await c.post("/api/oauth/token", data=form)
            assert again.json()["error"] == "invalid_grant"

            me = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"})
            assert me.status_code == 200 and me.json()["id"] == "u-owner-0001"
            tokens = (await c.get("/api/auth/tokens", headers={"Authorization": f"Bearer {jwt}"})).json()
            labelled = [t for t in tokens if t["label"] == "MCP: Claude"]
            assert len(labelled) == 1
            await c.delete(f"/api/auth/tokens/{labelled[0]['id']}", headers={"Authorization": f"Bearer {jwt}"})
            assert (await c.get("/api/auth/me", headers={"Authorization": f"Bearer {access}"})).status_code == 401
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_oauth_rejects_unsafe_redirects_and_never_redirects_to_unregistered_uri(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _u, jwt = await _user(factory, "u-owner-0002", "o2@example.com", owner=True)
        async with _client() as c:
            for uri in ("http://evil.example/cb", "javascript:alert(1)", "https://x.example/cb#frag"):
                r = await c.post("/api/oauth/register", json={"redirect_uris": [uri]})
                assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri", uri
            reg = await c.post(
                "/api/oauth/register",
                json={"client_name": "Cursor", "redirect_uris": ["cursor://anysphere.cursor-mcp/oauth/callback", "http://127.0.0.1:33418/cb"]},
            )
            cid = reg.json()["client_id"]
            _v, challenge = _pkce()
            base = {"client_id": cid, "code_challenge": challenge, "code_challenge_method": "S256"}
            hdr = {"Authorization": f"Bearer {jwt}"}
            # Unregistered redirect: plain error, no redirect_to (open-redirect guard).
            r = await c.post("/api/oauth/authorize", json={**base, "redirect_uri": "https://evil.example/cb"}, headers=hdr)
            assert r.status_code == 400 and "redirect_to" not in r.json()
            # Loopback may use another port (RFC 8252).
            r = await c.post("/api/oauth/authorize", json={**base, "redirect_uri": "http://127.0.0.1:50999/cb"}, headers=hdr)
            assert r.status_code == 200 and r.json()["redirect_to"].startswith("http://127.0.0.1:50999/cb?code=")
            # No PKCE: reported back through the redirect, no code.
            r = await c.post(
                "/api/oauth/authorize",
                json={"client_id": cid, "redirect_uri": "cursor://anysphere.cursor-mcp/oauth/callback", "state": "s"},
                headers=hdr,
            )
            assert "error=invalid_request" in r.json()["redirect_to"] and "code=" not in r.json()["redirect_to"]
            # Deny.
            r = await c.post(
                "/api/oauth/authorize",
                json={**base, "redirect_uri": "cursor://anysphere.cursor-mcp/oauth/callback", "approve": False},
                headers=hdr,
            )
            assert "error=access_denied" in r.json()["redirect_to"]
            unknown = await c.post("/api/oauth/authorize/check", json={**base, "client_id": "nope", "redirect_uri": REDIRECT})
            assert unknown.status_code == 401
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_local_install_sends_consent_to_the_web_app(monkeypatch, tmp_path):
    engine, _factory = await _make_app(monkeypatch, tmp_path)
    monkeypatch.setenv("WEB_ORIGIN", "http://127.0.0.1:3000")
    get_settings.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8010") as c:
            meta = (await c.get("/.well-known/oauth-authorization-server")).json()
            assert meta["issuer"] == "http://127.0.0.1:8010"
            assert meta["authorization_endpoint"] == "http://127.0.0.1:3000/oauth/authorize"
            r = await c.get("/oauth/authorize?client_id=x&state=y")
            assert r.status_code == 302 and r.headers["location"] == "http://127.0.0.1:3000/oauth/authorize?client_id=x&state=y"
    finally:
        await _cleanup(engine)


@pytest.mark.asyncio
async def test_mcp_401_points_clients_to_oauth_and_rejects_unknown_tokens():
    from chronicum_mcp.http_auth import BearerAuthMiddleware

    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    async def validator(token: str) -> bool:
        return token == "chr_" + "a" * 43

    mw = BearerAuthMiddleware(inner, token="admin-token-value", allow_placeholder_secrets=False, token_validator=validator)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mw), base_url="https://chronicum.example") as c:
        r = await c.post("/", headers={"x-forwarded-proto": "https"})
        assert r.status_code == 401
        assert 'resource_metadata="https://chronicum.example/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
        r = await c.post("/", headers={"Authorization": "Bearer chr_" + "b" * 43})
        assert r.status_code == 401 and r.json()["error_description"] == "Token is invalid or revoked"
        r = await c.post("/", headers={"Authorization": "Bearer chr_" + "a" * 43})
        assert r.status_code == 200
        r = await c.post("/", headers={"Authorization": "Bearer admin-token-value"})
        assert r.status_code == 200
        r = await c.post("/", headers={"Authorization": "Bearer привет".encode("utf-8")})
        assert r.status_code == 401
    assert len(seen) == 2


# --------------------------------------------------------------------------- cloud skills and rules


@pytest.mark.asyncio
async def test_agent_docs_crud_conflict_isolation_and_rules_bundle(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        _a, ja = await _user(factory, "u-aaaa-0001", "a@example.com", owner=True)
        _b, jb = await _user(factory, "u-bbbb-0001", "b@example.com")
        ha = {"Authorization": f"Bearer {ja}"}
        hb = {"Authorization": f"Bearer {jb}"}
        skill = "---\nname: deploy\ndescription: Deploy via git only\n---\n# Deploy\nsteps\r\n"
        async with _client() as c:
            r = await c.put("/api/agent-docs/skill/deploy", json={"content": skill, "files": {"ref/a.md": "A"}}, headers=ha)
            assert r.status_code == 200, r.text
            first = r.json()
            assert first["changed"] and first["version"] == 1 and first["description"] == "Deploy via git only"
            assert first["content_hash"] == docs_svc.content_hash(skill, {"ref/a.md": "A"})

            same = (await c.put("/api/agent-docs/skill/deploy", json={"content": skill, "files": {"ref/a.md": "A"}}, headers=ha)).json()
            assert same["changed"] is False and same["version"] == 1

            got = (await c.get("/api/agent-docs/skill/deploy", headers=ha)).json()
            assert got["content"] == skill and got["files"] == {"ref/a.md": "A"}  # CRLF kept byte for byte

            upd = await c.put(
                "/api/agent-docs/skill/deploy",
                json={"content": skill + "more\n", "files": {"ref/a.md": "A"}, "base_hash": first["content_hash"]},
                headers=ha,
            )
            assert upd.status_code == 200 and upd.json()["version"] == 2
            stale = await c.put(
                "/api/agent-docs/skill/deploy",
                json={"content": skill + "other\n", "base_hash": first["content_hash"]},
                headers=ha,
            )
            assert stale.status_code == 409
            assert stale.json()["detail"]["current"]["content"] == skill + "more\n"

            await c.put("/api/agent-docs/rule/git-safety", json={"content": "# Git\nno force push\n"}, headers=ha)
            await c.put("/api/agent-docs/rule/todo.md", json={"content": "# TODO\nonly TODO.md\n"}, headers=ha)
            bundle = (await c.get("/api/agent-docs/rules/bundle", headers=ha)).json()
            assert bundle["names"] == ["git-safety", "todo"] and "no force push" in bundle["text"]

            # Another user sees nothing of it.
            assert (await c.get("/api/agent-docs", headers=hb)).json()["items"] == []
            assert (await c.get("/api/agent-docs/skill/deploy", headers=hb)).status_code == 404

            for bad_name, body in (("../x", {"content": "x"}), ("ok", {"content": "  "})):
                assert (await c.put(f"/api/agent-docs/skill/{bad_name}", json=body, headers=ha)).status_code in (400, 404)
            bad_path = await c.put("/api/agent-docs/skill/evil", json={"content": "x", "files": {"../../etc": "x"}}, headers=ha)
            assert bad_path.status_code == 400
            assert (await c.put("/api/agent-docs/rule/r1", json={"content": "x", "files": {"a.md": "x"}}, headers=ha)).status_code == 400

            assert (await c.delete("/api/agent-docs/rule/todo", headers=ha)).json() == {"ok": True}
            live = (await c.get("/api/agent-docs", headers=ha)).json()["items"]
            assert {(d["kind"], d["name"]) for d in live} == {("skill", "deploy"), ("rule", "git-safety")}
            with_deleted = (await c.get("/api/agent-docs", params={"since": "1970-01-01T00:00:00Z"}, headers=ha)).json()["items"]
            assert any(d["name"] == "todo" and d["deleted"] for d in with_deleted)
    finally:
        await _cleanup(engine)


# --------------------------------------------------------------------------- external MCP proxy


def test_upstream_config_expands_server_env_and_flags_missing_keys(monkeypatch):
    monkeypatch.setenv("CTX_KEY_FOR_TEST", "secret-1")
    monkeypatch.delenv("MISSING_KEY_FOR_TEST", raising=False)
    monkeypatch.setenv(
        "MCP_UPSTREAMS",
        json.dumps(
            [
                {"name": "context7", "url": "https://mcp.context7.com/mcp", "headers": {"K": "${CTX_KEY_FOR_TEST}"}},
                {"name": "refero", "url": "https://api.refero.design/mcp", "headers": {"A": "Bearer ${MISSING_KEY_FOR_TEST}"}},
                {"name": "magic", "command": "npx", "args": ["-y", "${PKG_FOR_TEST:-magicui-mcp}"]},
                {"name": "Bad Name!", "url": "https://x"},
            ]
        ),
    )
    get_settings.cache_clear()
    try:
        ups = {u.name: u for u in mcp_upstreams.load_upstreams()}
        assert set(ups) == {"context7", "refero", "magic"}
        assert ups["context7"].available and ups["context7"].headers == {"K": "secret-1"}
        assert not ups["refero"].available and "MISSING_KEY_FOR_TEST" in ups["refero"].problem
        assert ups["magic"].args == ["-y", "magicui-mcp"] and ups["magic"].kind == "stdio"
        with pytest.raises(mcp_upstreams.UpstreamError, match="not available"):
            mcp_upstreams.get_upstream("refero")
        overview = mcp_upstreams._servers_overview()
        assert all("secret-1" not in json.dumps(x) for x in overview)  # keys never leave the server
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_upstream_tools_are_listed_and_called_through_the_proxy(monkeypatch):
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError

    upstream = MCPServer("fake-docs")

    @upstream.tool()
    def resolve(library: str) -> str:
        """Find a library id."""
        return f"/org/{library}"

    @upstream.tool()
    def boom() -> str:
        raise ToolError("upstream exploded")

    monkeypatch.setattr(mcp_upstreams, "_client_target", lambda up: upstream)
    mcp_upstreams.reset_cache()
    up = mcp_upstreams.Upstream(name="docs", url="https://docs.example/mcp")
    tools = await mcp_upstreams.list_tools(up)
    assert {t["name"] for t in tools} == {"resolve", "boom"}
    assert tools[0]["input_schema"]["type"] == "object"
    res = await mcp_upstreams.call_tool(up, "resolve", {"library": "next.js"})
    assert res["content"][0]["text"] == "/org/next.js"
    with pytest.raises(mcp_upstreams.UpstreamError, match="exploded"):
        await mcp_upstreams.call_tool(up, "boom", {})


@pytest.mark.asyncio
async def test_external_tools_are_owner_only(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    try:
        from chronicum_mcp.request_token import reset_request_bearer, set_request_bearer

        _o, jo = await _user(factory, "u-own-00001", "own@example.com", owner=True)
        _g, jg = await _user(factory, "u-gst-00001", "guest@example.com")
        # Admin token counts as the owner where the API itself accepts it (local, Google off).
        for token, expected in ((jo, True), (jg, False), ("garbage", False), ("test-admin-token-value", True)):
            tok = set_request_bearer(token)
            try:
                assert await mcp_upstreams._caller_may_use() is expected, token[:12]
            finally:
                reset_request_bearer(tok)
    finally:
        await _cleanup(engine)


# --------------------------------------------------------------------------- local agent sync script


def _load_agent_sync():
    path = Path(__file__).resolve().parents[2] / "scripts" / "agent_sync.py"
    spec = importlib.util.spec_from_file_location("agent_sync", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["agent_sync"] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeCloud:
    """In-memory /api/agent-docs with the server's hashing and conflict rules."""

    def __init__(self):
        self.docs: dict[str, dict] = {}

    def call(self, method, path, body=None, params=None):
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/api/agent-docs":
            return 200, {"items": [{k: v for k, v in d.items() if k not in ("content", "files")} for d in self.docs.values()]}
        kind, name = parts[2], parts[3]
        key = f"{kind}/{name}"
        d = self.docs.get(key)
        if method == "GET":
            return (200, d) if d and not d["deleted"] else (404, {"detail": "nf"})
        if method == "PUT":
            h = docs_svc.content_hash(body["content"], body.get("files") or {})
            if d and not d["deleted"] and body.get("base_hash") and body["base_hash"] != d["content_hash"]:
                return 409, {"detail": {"current": d}}
            self.docs[key] = {
                "kind": kind, "name": name, "content": body["content"], "files": body.get("files") or {},
                "content_hash": h, "deleted": False, "version": (d or {}).get("version", 0) + 1,
            }
            return 200, self.docs[key]
        if method == "DELETE":
            d["deleted"] = True
            return 200, {"ok": True}
        raise AssertionError(path)


def _write(p: Path, text: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(text.encode("utf-8"))


def test_agent_sync_two_devices_edits_conflicts_and_deletes(tmp_path):
    sync_mod = _load_agent_sync()
    cloud = FakeCloud()
    api = sync_mod.Api("https://chronicum.example", "t")
    api.call = cloud.call  # type: ignore[method-assign]
    pc1, pc2 = tmp_path / "pc1", tmp_path / "pc2"
    _write(pc1 / "rules" / "git.md", "# Git\r\nno force\r\n")
    _write(pc1 / "skills" / "deploy" / "SKILL.md", "---\ndescription: d\n---\nbody\n")
    _write(pc1 / "skills" / "deploy" / "ref" / "notes.md", "notes")
    (pc1 / "skills" / "deploy" / "logo.png").write_bytes(b"\x89PNG\x00\x00binary")
    _write(pc1 / "skills" / "deploy" / "node_modules" / "x.js", "skip me")
    _write(pc1 / "skills" / "_vendor" / "SKILL.md", "vendor")

    def run(pc):
        return sync_mod.sync(api, pc, dry_run=False, push_deletes=False, source="test")

    r = run(pc1)
    assert sorted(r["pushed"]) == ["rule/git", "skill/deploy"] and not r["errors"]
    assert cloud.docs["skill/deploy"]["files"] == {"ref/notes.md": "notes"}
    assert "skill/deploy/logo.png" in r["skipped_files"]

    r = run(pc2)  # new device: everything arrives
    assert sorted(r["pulled"]) == ["rule/git", "skill/deploy"]
    assert (pc2 / "rules" / "git.md").read_bytes() == b"# Git\r\nno force\r\n"
    assert (pc2 / "skills" / "deploy" / "ref" / "notes.md").read_text() == "notes"
    assert run(pc2) == {k: [] for k in r}  # nothing to do the second time

    _write(pc2 / "rules" / "git.md", "# Git\nno force, ever\n")  # edit on pc2 -> cloud -> pc1
    assert run(pc2)["pushed"] == ["rule/git"]
    assert run(pc1)["pulled"] == ["rule/git"]
    assert (pc1 / "rules" / "git.md").read_text() == "# Git\nno force, ever\n"

    _write(pc1 / "rules" / "git.md", "pc1 version\n")  # both sides edit: cloud wins, local kept
    _write(pc2 / "rules" / "git.md", "pc2 version\n")
    assert run(pc2)["pushed"] == ["rule/git"]
    r = run(pc1)
    assert r["conflicts"] == ["rule/git"]
    assert (pc1 / "rules" / "git.md").read_text() == "pc2 version\n"
    kept = list((pc1 / ".chronicum-conflicts").rglob("git.md"))
    assert kept and kept[0].read_text() == "pc1 version\n"

    (pc1 / "rules" / "git.md").unlink()  # deleted locally only: comes back, cloud untouched
    assert run(pc1)["pulled"] == ["rule/git"]
    assert not cloud.docs["rule/git"]["deleted"]

    cloud.docs["skill/deploy"]["deleted"] = True  # deleted in the cloud: moved to trash, not erased
    r = run(pc2)
    assert r["trashed"] == ["skill/deploy"]
    assert not (pc2 / "skills" / "deploy").exists()
    assert list((pc2 / ".chronicum-trash").rglob("SKILL.md"))


def test_agent_sync_devices_keep_personal_rules_on_their_own_pc(tmp_path, monkeypatch):
    sync_mod = _load_agent_sync()
    cloud = FakeCloud()
    gets: list[str] = []
    real_call = cloud.call

    def counting(method, path, body=None, params=None):
        if method == "GET" and path != "/api/agent-docs":
            gets.append(path)
        return real_call(method, path, body, params)

    api = sync_mod.Api("https://chronicum.example", "t")
    api.call = counting  # type: ignore[method-assign]
    sam, polina = tmp_path / "sam", tmp_path / "polina"

    def run(pc, device):
        monkeypatch.setenv("CHRONICUM_DEVICE", device)
        return sync_mod.sync(api, pc, dry_run=False, push_deletes=False, source="test")

    _write(sam / "rules" / "shared.md", "# Shared\n")
    _write(sam / "rules" / "paths.md", "# Work on my PC\n")
    run(sam, "SAM-PC")
    assert sorted(run(polina, "POLINA-PC")["pulled"]) == ["rule/paths", "rule/shared"]

    # Sam marks the rule as his own: it leaves Polina's PC (to the trash), stays on Sam's
    _write(sam / "rules" / "paths.md", "---\ndevices: [sam-pc]\n---\n# Work on my PC\n")
    assert run(sam, "SAM-PC")["pushed"] == ["rule/paths"]
    r = run(polina, "POLINA-PC")
    assert r["excluded"] == ["rule/paths"] and not r["pulled"] and not r["errors"]
    assert not (polina / "rules" / "paths.md").exists()
    assert list((polina / ".chronicum-trash").rglob("paths.md"))
    assert (polina / "rules" / "shared.md").exists()

    gets.clear()  # next syncs: nothing to do, and the excluded rule is not downloaded again
    assert run(polina, "POLINA-PC") == {k: [] for k in r}
    assert gets == []
    assert run(sam, "SAM-PC") == {k: [] for k in r}
    assert (sam / "rules" / "paths.md").exists()

    # Sam edits it: Polina checks it once more, it is still not hers
    _write(sam / "rules" / "paths.md", "---\ndevices: [sam-pc]\n---\n# Work on my PC, v2\n")
    run(sam, "SAM-PC")
    r = run(polina, "POLINA-PC")
    assert r["excluded"] == ["rule/paths"] and not (polina / "rules" / "paths.md").exists()

    # Shared with both again: it comes back
    _write(sam / "rules" / "paths.md", "---\ndevices: [SAM-PC, Polina-PC]\n---\n# Both\n")
    run(sam, "SAM-PC")
    assert run(polina, "POLINA-PC")["pulled"] == ["rule/paths"]
    assert (polina / "rules" / "paths.md").read_text().endswith("# Both\n")


def test_agent_sync_reads_devices_front_matter():
    sync_mod = _load_agent_sync()
    parse = sync_mod.doc_devices
    assert parse("# no front matter\ndevices: [x]\n") is None
    assert parse("---\nname: a\n---\nbody") is None
    assert parse("---\ndevices: [A-PC, 'b']\n---\n") == ["a-pc", "b"]
    assert parse("---\nname: a\ndevices: A-PC, B\ndescription: d\n---\n") == ["a-pc", "b"]
    assert parse("---\ndevices:\n  - A-PC\n  - b\nname: x\n---\n") == ["a-pc", "b"]
    assert parse("﻿---\ndevices: [one]\n---\n") == ["one"]


def test_agent_sync_without_token_does_not_break_a_session(tmp_path, monkeypatch, capsys):
    sync_mod = _load_agent_sync()
    monkeypatch.delenv("CHRONICUM_TOKEN", raising=False)
    monkeypatch.setenv("CHRONICUM_SESSION_FILE", str(tmp_path / "none.json"))
    monkeypatch.setattr(sync_mod, "env_sync_credentials", lambda: None)
    assert sync_mod.main(["--hook", "--claude-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""  # silent in Claude's context until signed in
    assert sync_mod.main(["--claude-dir", str(tmp_path)]) == 2
    assert "--login" in capsys.readouterr().err


def test_agent_sync_hook_respects_switch_lock_and_chronicum_sign_in(tmp_path, monkeypatch, capsys):
    sync_mod = _load_agent_sync()
    claude = tmp_path / "claude"
    _write(claude / "rules" / "r.md", "# R\n")
    cloud = FakeCloud()
    used = {}

    class SpyApi(sync_mod.Api):
        def __init__(self, base, token):
            super().__init__(base, token)
            used["base"], used["token"] = base, token

        def call(self, *a, **k):
            return cloud.call(*a, **k)

    monkeypatch.setattr(sync_mod, "Api", SpyApi)
    monkeypatch.delenv("CHRONICUM_TOKEN", raising=False)
    sess = tmp_path / "sess.json"
    sess.write_text(json.dumps({"server": "https://srv.example/", "token": "jwt-from-chronicum"}), encoding="utf-8")
    monkeypatch.setenv("CHRONICUM_SESSION_FILE", str(sess))

    assert sync_mod.main(["--hook", "--claude-dir", str(claude)]) == 0
    assert used == {"base": "https://srv.example", "token": "jwt-from-chronicum"}  # no extra login needed
    assert "rule/r" in cloud.docs

    sync_mod.set_disabled(claude, True)  # switched off in Settings
    used.clear()
    assert sync_mod.main(["--hook", "--claude-dir", str(claude)]) == 0 and used == {}
    assert sync_mod.load_state(claude)["disabled"] is True
    sync_mod.set_disabled(claude, False)

    (claude / sync_mod.LOCK_NAME).write_text("123")  # the Chronicum app is syncing right now
    with pytest.raises(sync_mod.SyncBusy):
        sync_mod.sync_locked(sync_mod.Api("https://srv.example", "t"), claude, dry_run=True, push_deletes=False, source="t")
    assert sync_mod.main(["--hook", "--claude-dir", str(claude)]) == 0  # busy is not an error
    capsys.readouterr()


@pytest.mark.asyncio
async def test_chronicum_app_claude_sync_switch_and_run(monkeypatch, tmp_path):
    engine, factory = await _make_app(monkeypatch, tmp_path)
    claude = tmp_path / "claude-home"
    _write(claude / "rules" / "git.md", "# Git\n")
    monkeypatch.setenv("CLAUDE_DIR", str(claude))
    get_settings.cache_clear()
    from app.services import claude_sync
    from app.services import sync as sync_svc

    _o, jo = await _user(factory, "u-dev-owner1", "dev@example.com", owner=True)
    h = {"Authorization": f"Bearer {jo}"}
    try:
        async with _client() as c:
            st = (await c.get("/api/claude-sync", headers=h)).json()
            assert st["enabled"] is False and st["available"] is False and st["unavailable_reason"] == "not_signed_in"
            r = await c.patch("/api/claude-sync", json={"enabled": True}, headers=h)
            assert r.status_code == 409  # cannot switch on before signing in through the server

            sync_svc.save_remote_session("https://srv.example", "server-jwt", "dev", user_id="u-dev-owner1")
            cloud = FakeCloud()
            mod = claude_sync._script()
            monkeypatch.setattr(mod.Api, "call", lambda self, *a, **k: cloud.call(*a, **k))

            r = await c.patch("/api/claude-sync", json={"enabled": True}, headers=h)
            assert r.status_code == 200, r.text
            st = r.json()
            assert st["enabled"] is True and st["last_report"]["pushed"] == 1 and "rule/git" in cloud.docs
            assert mod.load_state(claude)["disabled"] is False

            cloud.docs["rule/git"].update(content="# Git v2\n", content_hash=docs_svc.content_hash("# Git v2\n", {}))
            st = (await c.post("/api/claude-sync/run", headers=h)).json()
            assert st["last_report"]["pulled"] == 1 and (claude / "rules" / "git.md").read_text() == "# Git v2\n"

            st = (await c.patch("/api/claude-sync", json={"enabled": False}, headers=h)).json()
            assert st["enabled"] is False and mod.load_state(claude)["disabled"] is True

            # Someone else signed in locally cannot drive this device's Claude folder.
            _g, jg = await _user(factory, "u-dev-guest1", "guest@example.com")
            assert (await c.get("/api/claude-sync", headers={"Authorization": f"Bearer {jg}"})).status_code == 403
    finally:
        sync_svc.clear_remote_session()
        await _cleanup(engine)


def test_agent_sync_reads_the_apps_sync_key_from_env_files(tmp_path, monkeypatch):
    sync_mod = _load_agent_sync()
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    (root / "backend").mkdir()
    (root / ".env").write_text("CHRONICUM_SYNC_REMOTE_URL=https://old.example\nCHRONICUM_SYNC_TOKEN=root-key\n", encoding="utf-8")
    (root / "backend" / ".env").write_text('# comment\nCHRONICUM_SYNC_REMOTE_URL="https://srv.example/"\n', encoding="utf-8")
    monkeypatch.setattr(sync_mod, "__file__", str(root / "scripts" / "agent_sync.py"))
    assert sync_mod.env_sync_credentials() == ("https://srv.example", "root-key")  # backend/.env wins, like the app
    (root / ".env").write_text("CHRONICUM_SYNC_TOKEN=\n", encoding="utf-8")
    assert sync_mod.env_sync_credentials() is None


def test_skill_description_reads_yaml_block_scalars():
    assert docs_svc.describe("---\nname: x\ndescription: >-\n  First line\n  second line\nlicense: MIT\n---\nbody") == "First line second line"
    assert docs_svc.describe("---\ndescription: |\n  a\n  b\n---\n") == "a\nb"
    assert docs_svc.describe('---\ndescription: "Quoted"\n---\n# T') == "Quoted"
    assert docs_svc.describe("# Heading only\ntext") == "Heading only"
