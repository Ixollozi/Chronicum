from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai import LLMClient
from app.config import get_settings
from app.db import Base
from app.main import app
from app.models import (
    ApiKey,
    AppSetting,
    Client,
    Material,
    MaterialTag,
    ProcessingStatus,
    SourceType,
    Tag,
    TagStatus,
    User,
    UserApiToken,
    UserRecoveryCode,
    UserSetting,
)
from app.services import auth as auth_svc
from app.services.schema_migrate import ensure_schema, migrate_users_table_sqlite


async def _make_test_app(monkeypatch, tmp_path, **env_overrides):
    db_path = tmp_path / "test_auth_iso.db"
    storage_dir = tmp_path / "storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    db_url = f"sqlite+aiosqlite:///{db_path}"

    defaults = {
        "DATABASE_URL": db_url,
        "STORAGE_PATH": str(storage_dir),
        "JWT_SECRET": "test-jwt-secret-key-32-chars-minimum",
        "APP_SECRET_KEY": "test-app-secret-key-32-chars-minimum",
        "WEB_API_TOKEN": "test-admin-token-value",
        "ALLOW_ADMIN_TOKEN": "false",
        "ALLOW_PLACEHOLDER_SECRETS": "false",
        "PASSWORD_AUTH_ENABLED": "true",
        "REGISTRATION_OPEN": "true",
        "GOOGLE_CLIENT_ID": "",
        "GOOGLE_CLIENT_SECRET": "",
        "GROQ_API_KEY": "",
        "GOOGLE_AI_API_KEY": "",
        "EMBEDDING_PROVIDER": "local",
    }
    defaults.update(env_overrides)
    for k, v in defaults.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()

    engine = create_async_engine(db_url, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _override_get_session():
        async with factory() as s:
            yield s

    import app.db as app_db

    monkeypatch.setattr(app_db, "engine", engine)
    monkeypatch.setattr(app_db, "SessionLocal", factory)
    app.dependency_overrides[app_db.get_session] = _override_get_session
    return engine, factory, db_path


async def _cleanup_app(engine):
    app.dependency_overrides.clear()
    await engine.dispose()
    get_settings.cache_clear()


@pytest.mark.asyncio
async def test_password_register_login_validation_lockout_and_recovery(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch,
        tmp_path,
        AUTH_LOGIN_RATE_PER_MIN="50",
        AUTH_LOGIN_USER_RATE_PER_MIN="50",
        AUTH_RECOVERY_RATE_PER_MIN="50",
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            st = await client.get("/api/auth/status")
            assert st.status_code == 200
            st_json = st.json()
            assert st_json["password_enabled"] is True
            assert st_json["registration_open"] is True

            # Invalid username
            r = await client.post("/api/auth/register", json={"username": "ab", "password": "StrongPass!91"})
            assert r.status_code == 400
            assert r.json()["code"] == "invalid_username"

            # Weak password
            r = await client.post("/api/auth/register", json={"username": "alice_1", "password": "password123"})
            assert r.status_code == 400
            assert r.json()["code"] == "weak_password"

            # Password equals/contains username
            r = await client.post("/api/auth/register", json={"username": "alice_1", "password": "my_alice_1_pass"})
            assert r.status_code == 400
            assert r.json()["code"] == "weak_password"

            # Successful registration returns JWT + 10 one-time recovery codes
            reg = await client.post(
                "/api/auth/register",
                json={"username": "Alice_One", "password": "Correct!Horse99"},
            )
            assert reg.status_code == 200
            reg_data = reg.json()
            assert reg_data["token_type"] == "bearer"
            assert reg_data["token"]
            codes = reg_data["recovery_codes"]
            assert len(codes) == 10
            assert len(set(codes)) == 10

            # Recovery codes are hashed in DB, never stored in plaintext
            async with factory() as s:
                rc_rows = (await s.execute(select(UserRecoveryCode))).scalars().all()
                assert len(rc_rows) == 10
                assert all(codes[0].replace("-", "") not in row.code_hash for row in rc_rows)

            # Case-insensitive duplicate username rejected
            dup = await client.post(
                "/api/auth/register",
                json={"username": "alice_one", "password": "AnotherStrong!77"},
            )
            assert dup.status_code == 409
            assert dup.json()["code"] == "username_taken"

            # JWT works on /api/auth/me
            me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {reg_data['token']}"})
            assert me.status_code == 200
            assert me.json()["username"] == "Alice_One"
            assert me.json()["is_owner"] is False
            assert me.json()["is_admin"] is False

            # Case-insensitive login works
            ok_login = await client.post(
                "/api/auth/login",
                json={"username": "ALICE_ONE", "password": "Correct!Horse99"},
            )
            assert ok_login.status_code == 200
            jwt_before_reset = ok_login.json()["token"]

            # Anti-enumeration: unknown username vs wrong password produce identical error shape
            bad_pw = await client.post(
                "/api/auth/login",
                json={"username": "Alice_One", "password": "Wrong!Password99"},
            )
            bad_user = await client.post(
                "/api/auth/login",
                json={"username": "no_such_user_xyz", "password": "Wrong!Password99"},
            )
            assert bad_pw.status_code == 401
            assert bad_user.status_code == 401
            assert bad_pw.json() == bad_user.json()
            assert bad_pw.json()["code"] == "invalid_credentials"

            # Remaining 4 failures trigger account lockout (1 previous + 3 -> 401, 5th -> 429)
            for _ in range(3):
                r = await client.post(
                    "/api/auth/login",
                    json={"username": "Alice_One", "password": "Wrong!Password99"},
                )
                assert r.status_code == 401
            fifth_fail = await client.post(
                "/api/auth/login",
                json={"username": "Alice_One", "password": "Wrong!Password99"},
            )
            assert fifth_fail.status_code == 429
            assert fifth_fail.json()["code"] == "too_many_attempts"
            assert int(fifth_fail.headers["retry-after"]) >= 1

            # Even the correct password is rejected while locked
            locked = await client.post(
                "/api/auth/login",
                json={"username": "Alice_One", "password": "Correct!Horse99"},
            )
            assert locked.status_code == 429
            assert locked.json()["code"] == "too_many_attempts"

            # Non-existent username also exhibits identical virtual lockout (1 previous + 3 -> 401, 5th -> 429)
            for _ in range(3):
                r = await client.post(
                    "/api/auth/login",
                    json={"username": "no_such_user_xyz", "password": "Wrong!Password99"},
                )
                assert r.status_code == 401
            locked_unknown = await client.post(
                "/api/auth/login",
                json={"username": "no_such_user_xyz", "password": "Wrong!Password99"},
            )
            assert locked_unknown.status_code == 429
            assert locked_unknown.json()["code"] == "too_many_attempts"

            # Recovery code resets password, unlocks account, and invalidates older JWT
            reset = await client.post(
                "/api/auth/recovery/reset",
                json={
                    "username": "alice_one",
                    "recovery_code": codes[0],
                    "new_password": "BrandNew!Pass2026",
                },
            )
            assert reset.status_code == 200
            jwt_after_reset = reset.json()["token"]
            assert jwt_after_reset

            old_me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {jwt_before_reset}"})
            assert old_me.status_code == 401

            new_me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {jwt_after_reset}"})
            assert new_me.status_code == 200

            # Same recovery code cannot be reused
            reuse = await client.post(
                "/api/auth/recovery/reset",
                json={
                    "username": "alice_one",
                    "recovery_code": codes[0],
                    "new_password": "AnotherNew!Pass2026",
                },
            )
            assert reuse.status_code == 401
            assert reuse.json()["code"] == "invalid_recovery_code"

            # Password change rejects wrong current password, then rotates JWT
            bad_chg = await client.post(
                "/api/auth/password/change",
                headers={"Authorization": f"Bearer {jwt_after_reset}"},
                json={"current_password": "WrongCurrent!99", "new_password": "Rotated!Pass2026"},
            )
            assert bad_chg.status_code == 401

            good_chg = await client.post(
                "/api/auth/password/change",
                headers={"Authorization": f"Bearer {jwt_after_reset}"},
                json={"current_password": "BrandNew!Pass2026", "new_password": "Rotated!Pass2026"},
            )
            assert good_chg.status_code == 200
            jwt_final = good_chg.json()["token"]

            stale_me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {jwt_after_reset}"})
            assert stale_me.status_code == 401
            ok_me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {jwt_final}"})
            assert ok_me.status_code == 200
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_registration_closed_flag(monkeypatch, tmp_path):
    engine, _, _ = await _make_test_app(monkeypatch, tmp_path, REGISTRATION_OPEN="false")
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            st = await client.get("/api/auth/status")
            assert st.status_code == 200
            assert st.json()["registration_open"] is False

            reg = await client.post(
                "/api/auth/register",
                json={"username": "bob_user", "password": "Strong!Password99"},
            )
            assert reg.status_code == 403
            assert reg.json()["code"] == "registration_closed"
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_multi_user_isolation_across_endpoints(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch,
        tmp_path,
        GROQ_API_KEY="gsk_owner_env_secret_key_for_tests",
    )
    try:
        # Disable background queue dispatch during unit API tests
        import app.api.routes as routes_mod

        monkeypatch.setattr(routes_mod, "_enqueue", AsyncMock())
        monkeypatch.setattr(routes_mod, "_enqueue_batch", AsyncMock())

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Seed an owner + two regular users
            reg_a = await client.post(
                "/api/auth/register", json={"username": "user_alpha", "password": "Alpha!Pass2026"}
            )
            reg_b = await client.post(
                "/api/auth/register", json={"username": "user_beta", "password": "Beta!Pass2026"}
            )
            tok_a = reg_a.json()["token"]
            tok_b = reg_b.json()["token"]
            hdr_a = {"Authorization": f"Bearer {tok_a}"}
            hdr_b = {"Authorization": f"Bearer {tok_b}"}

            async with factory() as s:
                owner = User(
                    id="owner-uuid-1",
                    google_sub="sub-owner-1",
                    email="owner@example.com",
                    name="Owner",
                    is_owner=True,
                )
                s.add(owner)
                await s.commit()
                tok_owner = auth_svc.issue_session_jwt(owner, get_settings())
                hdr_owner = {"Authorization": f"Bearer {tok_owner}"}

                # Give User A a DONE material + tag + client
                ua = (await s.execute(select(User).where(User.username_norm == "user_alpha"))).scalar_one()
                t_priv = Tag(name="alpha-secret-tag", status=TagStatus.PENDING.value)
                s.add(t_priv)
                await s.flush()
                mat_a = Material(
                    id="mat-alpha-1",
                    user_id=ua.id,
                    source_type=SourceType.NOTE.value,
                    title="Alpha Secret Architecture",
                    summary="UniqueAlphaKeyword987 summary",
                    main_idea="Alpha main idea",
                    raw_text="UniqueAlphaKeyword987 raw text",
                    processing_status=ProcessingStatus.DONE.value,
                )
                s.add(mat_a)
                await s.flush()
                s.add(MaterialTag(material_id=mat_a.id, tag_id=t_priv.id, proposed=True))
                cl_a = Client(id="client-alpha-1", user_id=ua.id, display_name="AlphaClient")
                s.add(cl_a)
                await s.commit()

            # B cannot list or view or patch A's material
            list_b = await client.get("/api/materials", headers=hdr_b)
            assert list_b.status_code == 200
            assert list_b.json()["total"] == 0

            get_b = await client.get("/api/materials/mat-alpha-1", headers=hdr_b)
            assert get_b.status_code == 404

            # Search isolation: B does not find A's UniqueAlphaKeyword987
            search_b = await client.post("/api/search", headers=hdr_b, json={"query": "UniqueAlphaKeyword987"})
            assert search_b.status_code == 200
            assert search_b.json()["sources"] == []

            # Graph isolation
            graph_b = await client.get("/api/graph", headers=hdr_b)
            assert graph_b.status_code == 200
            assert graph_b.json()["nodes"] == []

            # Clients isolation
            cl_list_b = await client.get("/api/clients", headers=hdr_b)
            assert cl_list_b.status_code == 200
            assert cl_list_b.json() == []
            cl_get_b = await client.get("/api/clients/client-alpha-1", headers=hdr_b)
            assert cl_get_b.status_code == 404

            # Settings isolation
            patch_a = await client.patch(
                "/api/settings",
                headers=hdr_a,
                json={"default_depth": "detailed", "personal_profile": {"role": "AlphaRole"}},
            )
            assert patch_a.status_code == 200
            get_set_b = await client.get("/api/settings", headers=hdr_b)
            assert get_set_b.status_code == 200
            assert get_set_b.json()["default_depth"] == "standard"
            assert get_set_b.json()["personal_profile"]["role"] == ""

            # Cookies restricted to owner/admin
            assert (await client.get("/api/settings/cookies", headers=hdr_b)).status_code == 403
            assert (await client.get("/api/settings/cookies", headers=hdr_owner)).status_code == 200

            # API keys isolation: B does NOT see .env key or A's key
            add_a = await client.post(
                "/api/settings/keys",
                headers=hdr_a,
                json={"provider": "groq", "keys": "gsk_alpha_private_key_1234", "label": "A"},
            )
            assert add_a.status_code == 200
            keys_a = (await client.get("/api/settings/keys", headers=hdr_a)).json()
            keys_b = (await client.get("/api/settings/keys", headers=hdr_b)).json()
            keys_owner = (await client.get("/api/settings/keys", headers=hdr_owner)).json()
            assert len(keys_a) == 1
            assert keys_a[0]["label"] == "A"
            assert keys_b == []  # neither A's key nor .env key!
            assert any(k["source"] == "env" for k in keys_owner)

            # B cannot delete A's key
            del_b = await client.delete(f"/api/settings/keys/{keys_a[0]['id']}", headers=hdr_b)
            assert del_b.status_code == 404

            # Search feedback isolation
            await client.post(
                "/api/search/feedback",
                headers=hdr_a,
                json={"query": "alpha q", "helpful": True},
            )
            fb_b = (await client.get("/api/search/feedback", headers=hdr_b)).json()
            assert fb_b == []

            # Tags isolation: B doesn't see A's tag and cannot approve it
            tags_b = (await client.get("/api/tags", headers=hdr_b)).json()
            assert tags_b == []
            tags_a = (await client.get("/api/tags", headers=hdr_a)).json()
            assert len(tags_a) == 1
            assert (await client.post(f"/api/tags/{tags_a[0]['id']}/approve", headers=hdr_b)).status_code == 404

            # Non-owner approve updates only MaterialTag.proposed without changing global Tag.status
            assert (await client.post(f"/api/tags/{tags_a[0]['id']}/approve", headers=hdr_a)).status_code == 200
            async with factory() as s:
                t_row = (await s.execute(select(Tag).where(Tag.id == tags_a[0]["id"]))).scalar_one()
                mt_row = (await s.execute(select(MaterialTag).where(MaterialTag.tag_id == t_row.id))).scalar_one()
                assert t_row.status == TagStatus.PENDING.value
                assert mt_row.proposed is False

            # Embeddings reindex scoped to caller's materials
            reidx_b = await client.post("/api/embeddings/reindex", headers=hdr_b)
            assert reidx_b.status_code == 200
            assert reidx_b.json()["updated"] == 0
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_quotas_materials_upload_and_shared_llm_calls(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch,
        tmp_path,
        GROQ_API_KEY="gsk_owner_env_secret_key_for_tests",
        USER_DAILY_MATERIALS_LIMIT="2",
        USER_DAILY_LLM_CALLS_LIMIT="2",
        USER_MAX_UPLOAD_MB="1",
    )
    try:
        import app.api.routes as routes_mod
        import app.ai as ai_mod

        monkeypatch.setattr(routes_mod, "_enqueue", AsyncMock())
        monkeypatch.setattr(routes_mod, "_enqueue_batch", AsyncMock())

        class _FakeLLM(LLMClient):
            provider = "groq"
            model = "fake"

            async def complete_json(self, system: str, user: str):
                raise NotImplementedError

            async def complete_text(self, system: str, user: str) -> str:
                return "Ответ из тестовой модели. Sources: [1] Test"

        monkeypatch.setattr(ai_mod, "_client_for", lambda *_a: _FakeLLM())

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            reg = await client.post(
                "/api/auth/register", json={"username": "quota_user", "password": "Quota!Pass2026"}
            )
            tok = reg.json()["token"]
            hdr = {"Authorization": f"Bearer {tok}"}

            async with factory() as s:
                u = (await s.execute(select(User).where(User.username_norm == "quota_user"))).scalar_one()
                owner = User(id="owner-q-1", google_sub="sub-oq", email="oq@example.com", is_owner=True)
                s.add_all(
                    [
                        owner,
                        Material(
                            id="mat-q-search",
                            user_id=u.id,
                            source_type=SourceType.NOTE.value,
                            title="QuotaSearchDoc",
                            summary="QuotaTopic999 summary",
                            main_idea="QuotaTopic999 idea",
                            raw_text="QuotaTopic999 raw text",
                            processing_status=ProcessingStatus.DONE.value,
                        ),
                    ]
                )
                await s.commit()
                owner_hdr = {"Authorization": f"Bearer {auth_svc.issue_session_jwt(owner, get_settings())}"}

            # 1) Upload size limit (USER_MAX_UPLOAD_MB=1) checked before exhausting daily material quota
            big_png = b"\x89PNG\r\n\x1a\n" + (b"0" * (1024 * 1024 + 64))
            up_big = await client.post(
                "/api/materials/upload",
                headers=hdr,
                files={"file": ("big.png", big_png, "image/png")},
            )
            assert up_big.status_code == 413

            # 2) Daily materials quota = 2 (duplicates do not consume extra quota)
            n1 = await client.post("/api/materials/note", headers=hdr, json={"text": "First note for quota"})
            assert n1.status_code == 200
            n1_dup = await client.post("/api/materials/note", headers=hdr, json={"text": "First note for quota"})
            assert n1_dup.status_code == 200
            n2 = await client.post("/api/materials/note", headers=hdr, json={"text": "Second note for quota"})
            assert n2.status_code == 200
            n3 = await client.post("/api/materials/note", headers=hdr, json={"text": "Third note exceeds quota"})
            assert n3.status_code == 429
            assert n3.json()["code"] == "daily_materials_quota_exceeded"

            # Owner bypasses material quota
            for i in range(4):
                ro = await client.post(
                    "/api/materials/note", headers=owner_hdr, json={"text": f"Owner unlimited note {i}"}
                )
                assert ro.status_code == 200

            # 3) Shared LLM quota = 2 for non-owner using owner/.env key
            s1 = await client.post("/api/search", headers=hdr, json={"query": "QuotaTopic999"})
            assert s1.status_code == 200
            assert "Ответ из тестовой модели" in s1.json()["answer"]

            s2 = await client.post("/api/search", headers=hdr, json={"query": "QuotaTopic999"})
            assert s2.status_code == 200

            s3 = await client.post("/api/search", headers=hdr, json={"query": "QuotaTopic999"})
            assert s3.status_code == 429
            assert s3.json()["code"] == "daily_llm_quota_exceeded"
            assert "лимит" in s3.json()["detail"].lower()

            # Adding own key removes reliance on shared quota -> search works again!
            add_own = await client.post(
                "/api/settings/keys",
                headers=hdr,
                json={"provider": "groq", "keys": "gsk_user_own_key_99999", "label": "Mine"},
            )
            assert add_own.status_code == 200
            s4 = await client.post("/api/search", headers=hdr, json={"query": "QuotaTopic999"})
            assert s4.status_code == 200
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_idempotent_sqlite_migration_preserves_owner_cards_and_tokens(tmp_path):
    """Simulate upgrading an existing pre-auth DB with 3 owner materials and 1 PAT."""
    db_file = tmp_path / "legacy_live.db"
    eng = create_async_engine(f"sqlite+aiosqlite:///{db_file}", future=True)
    try:
        async with eng.begin() as conn:
            await conn.execute(
                text(
                    """
                    CREATE TABLE users (
                        id VARCHAR(36) PRIMARY KEY,
                        google_sub VARCHAR(64) NOT NULL UNIQUE,
                        email VARCHAR(320) NOT NULL,
                        name VARCHAR(200),
                        picture_url VARCHAR(1000),
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE user_api_tokens (
                        id VARCHAR(36) PRIMARY KEY,
                        user_id VARCHAR(36) NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        token_hash VARCHAR(64) NOT NULL UNIQUE,
                        token_prefix VARCHAR(12) NOT NULL,
                        label VARCHAR(120),
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        last_used_at DATETIME,
                        revoked_at DATETIME
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE categories (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name VARCHAR(100) NOT NULL UNIQUE
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE tags (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name VARCHAR(80) NOT NULL UNIQUE
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE material_tags (
                        material_id VARCHAR(36) NOT NULL,
                        tag_id INTEGER NOT NULL,
                        PRIMARY KEY (material_id, tag_id)
                    )
                    """
                )
            )
            await conn.execute(
                text(
                    """
                    CREATE TABLE materials (
                        id VARCHAR(36) PRIMARY KEY,
                        user_id VARCHAR(36),
                        source_type VARCHAR(20) NOT NULL,
                        title VARCHAR(500),
                        summary TEXT,
                        main_idea TEXT,
                        digest TEXT,
                        raw_text TEXT,
                        tools TEXT,
                        technologies TEXT,
                        key_ideas TEXT,
                        practical_takeaways TEXT,
                        category_id INTEGER REFERENCES categories(id),
                        processing_status VARCHAR(20) NOT NULL DEFAULT 'done',
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                    )
                    """
                )
            )
            await conn.execute(
                text("CREATE TABLE clients (id VARCHAR(36) PRIMARY KEY, user_id VARCHAR(36), display_name VARCHAR(200) NOT NULL)")
            )
            await conn.execute(
                text("CREATE TABLE api_keys (id INTEGER PRIMARY KEY AUTOINCREMENT, provider VARCHAR(20) NOT NULL, key_enc TEXT NOT NULL, key_hint VARCHAR(24) NOT NULL)")
            )
            await conn.execute(
                text("CREATE TABLE app_settings (key VARCHAR(100) PRIMARY KEY, value TEXT NOT NULL)")
            )
            await conn.execute(
                text("CREATE TABLE corrections (id INTEGER PRIMARY KEY AUTOINCREMENT, scope VARCHAR(20) NOT NULL, field VARCHAR(40) NOT NULL)")
            )
            await conn.execute(
                text("CREATE TABLE search_feedback (id INTEGER PRIMARY KEY AUTOINCREMENT, query VARCHAR(500) NOT NULL)")
            )

            await conn.execute(
                text("INSERT INTO users (id, google_sub, email, name) VALUES ('u-owner', 'sub-1', 'owner@gmail.com', 'Owner')")
            )
            await conn.execute(
                text("INSERT INTO user_api_tokens (id, user_id, token_hash, token_prefix) VALUES ('t-1', 'u-owner', 'hash1', 'chr_1234')")
            )
            await conn.execute(
                text("INSERT INTO materials (id, user_id, source_type) VALUES ('m1', 'u-owner', 'note'), ('m2', 'u-owner', 'note'), ('m3', NULL, 'note')")
            )
            await conn.execute(text("INSERT INTO clients (id, user_id, display_name) VALUES ('c1', NULL, 'LegacyClient')"))
            await conn.execute(text("INSERT INTO api_keys (provider, key_enc, key_hint) VALUES ('groq', 'enc', '1234')"))
            await conn.execute(text("INSERT INTO app_settings (key, value) VALUES ('default_depth', 'detailed')"))
            await conn.execute(text("INSERT INTO corrections (scope, field) VALUES ('global', 'alias')"))
            await conn.execute(text("INSERT INTO search_feedback (query) VALUES ('q1')"))

        # Run sqlite users rebuild with foreign_keys=OFF in AUTOCOMMIT, just like init_lite_db()
        async with eng.connect() as conn:
            auto_conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await auto_conn.execute(text("PRAGMA foreign_keys=OFF"))
            rebuilt_1 = await migrate_users_table_sqlite(auto_conn)
            rebuilt_2 = await migrate_users_table_sqlite(auto_conn)
            await auto_conn.execute(text("PRAGMA foreign_keys=ON"))
        assert rebuilt_1 is True
        assert rebuilt_2 is False

        async with eng.begin() as conn:
            await ensure_schema(conn, owner_email="owner@gmail.com")
            await ensure_schema(conn, owner_email="owner@gmail.com")

            assert (await conn.execute(text("SELECT COUNT(*) FROM user_api_tokens"))).scalar_one() == 1
            assert (await conn.execute(text("SELECT is_owner FROM users WHERE id='u-owner'"))).scalar_one() == 1
            assert (await conn.execute(text("SELECT COUNT(*) FROM materials WHERE user_id='u-owner'"))).scalar_one() == 3
            assert (await conn.execute(text("SELECT user_id FROM clients WHERE id='c1'"))).scalar_one() == "u-owner"
            assert (await conn.execute(text("SELECT user_id FROM api_keys"))).scalar_one() == "u-owner"
            assert (await conn.execute(text("SELECT user_id FROM corrections"))).scalar_one() == "u-owner"
            assert (await conn.execute(text("SELECT user_id FROM search_feedback"))).scalar_one() == "u-owner"
            assert (await conn.execute(text("SELECT value FROM user_settings WHERE user_id='u-owner' AND key='default_depth'"))).scalar_one() == "detailed"
            fk_issues = (await conn.execute(text("PRAGMA foreign_key_check"))).fetchall()
            assert fk_issues == []
    finally:
        await eng.dispose()


@pytest.mark.asyncio
async def test_me_has_password_flag(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            reg = await client.post(
                "/api/auth/register", json={"username": "flag_user", "password": "Flag!Pass2026x"}
            )
            hdr = {"Authorization": f"Bearer {reg.json()['token']}"}
            me = await client.get("/api/auth/me", headers=hdr)
            assert me.status_code == 200
            assert me.json()["has_password"] is True

            async with factory() as s:
                g = User(id="g-user-1", google_sub="sub-g1", email="g1@example.com")
                s.add(g)
                await s.commit()
                g_hdr = {"Authorization": f"Bearer {auth_svc.issue_session_jwt(g, get_settings())}"}
            me_g = await client.get("/api/auth/me", headers=g_hdr)
            assert me_g.status_code == 200
            assert me_g.json()["has_password"] is False
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_logout_revokes_only_current_token_and_purges_expired(monkeypatch, tmp_path):
    from datetime import datetime, timedelta, timezone

    from app.models import RevokedToken

    engine, factory, _ = await _make_test_app(
        monkeypatch, tmp_path, AUTH_LOGIN_RATE_PER_MIN="50", AUTH_LOGIN_USER_RATE_PER_MIN="50"
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            reg = await client.post(
                "/api/auth/register", json={"username": "logout_user", "password": "Logout!Pass2026"}
            )
            tok_a = reg.json()["token"]
            login_b = await client.post(
                "/api/auth/login", json={"username": "logout_user", "password": "Logout!Pass2026"}
            )
            tok_b = login_b.json()["token"]
            assert tok_a != tok_b
            hdr_a = {"Authorization": f"Bearer {tok_a}"}
            hdr_b = {"Authorization": f"Bearer {tok_b}"}

            async with factory() as s:
                s.add(
                    RevokedToken(
                        token_key="expired-key-1",
                        user_id=None,
                        expires_at=datetime.now(timezone.utc) - timedelta(days=1),
                    )
                )
                await s.commit()

            out = await client.post("/api/auth/logout", headers=hdr_a)
            assert out.status_code == 200
            assert out.json() == {"ok": True}

            assert (await client.get("/api/auth/me", headers=hdr_a)).status_code == 401
            assert (await client.get("/api/materials?limit=1", headers=hdr_a)).status_code == 401
            assert (await client.get("/api/auth/me", headers=hdr_b)).status_code == 200

            again = await client.post("/api/auth/logout", headers=hdr_a)
            assert again.status_code == 401

            out_b = await client.post("/api/auth/logout", headers=hdr_b)
            assert out_b.status_code == 200
            assert (await client.get("/api/auth/me", headers=hdr_b)).status_code == 401

            async with factory() as s:
                keys = {r for (r,) in (await s.execute(select(RevokedToken.token_key))).all()}
            assert "expired-key-1" not in keys
            assert len(keys) == 2

            relogin = await client.post(
                "/api/auth/login", json={"username": "logout_user", "password": "Logout!Pass2026"}
            )
            assert relogin.status_code == 200
            me = await client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {relogin.json()['token']}"}
            )
            assert me.status_code == 200
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_logout_revokes_legacy_jwt_without_jti(monkeypatch, tmp_path):
    import jwt as pyjwt
    from datetime import datetime, timedelta, timezone

    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with factory() as s:
                u = User(id="legacy-u-1", google_sub="sub-leg", email="leg@example.com")
                s.add(u)
                await s.commit()
            now = datetime.now(timezone.utc)
            legacy = pyjwt.encode(
                {
                    "sub": "legacy-u-1",
                    "typ": "session",
                    "iat": int(now.timestamp()),
                    "exp": int((now + timedelta(days=5)).timestamp()),
                },
                get_settings().jwt_secret,
                algorithm="HS256",
            )
            hdr = {"Authorization": f"Bearer {legacy}"}
            assert (await client.get("/api/auth/me", headers=hdr)).status_code == 200
            assert (await client.post("/api/auth/logout", headers=hdr)).status_code == 200
            assert (await client.get("/api/auth/me", headers=hdr)).status_code == 401
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_google_user_sets_initial_login_and_password(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch, tmp_path, AUTH_LOGIN_RATE_PER_MIN="50", AUTH_LOGIN_USER_RATE_PER_MIN="50"
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with factory() as s:
                g = User(id="g-set-1", google_sub="sub-set1", email="set1@example.com", is_owner=True)
                other = User(
                    id="taken-1", username="Taken_Name", username_norm="taken_name", password_hash="x"
                )
                s.add_all([g, other])
                await s.commit()
                tok_g = auth_svc.issue_session_jwt(g, get_settings())
                tok_g2 = auth_svc.issue_session_jwt(g, get_settings())
            hdr = {"Authorization": f"Bearer {tok_g}"}

            assert (await client.get("/api/auth/me", headers=hdr)).json()["has_password"] is False

            # No session -> 401
            r = await client.post(
                "/api/auth/password/set", json={"username": "owner_login", "new_password": "Owner!Pass2026x"}
            )
            assert r.status_code == 401

            # change without a password set is rejected with a clear code
            r = await client.post(
                "/api/auth/password/change", headers=hdr, json={"new_password": "Owner!Pass2026x"}
            )
            assert r.status_code == 400
            assert r.json()["code"] == "password_not_set"

            r = await client.post(
                "/api/auth/password/set", headers=hdr, json={"username": "ab", "new_password": "Owner!Pass2026x"}
            )
            assert r.status_code == 400 and r.json()["code"] == "invalid_username"

            r = await client.post(
                "/api/auth/password/set",
                headers=hdr,
                json={"username": "owner_login", "new_password": "password123"},
            )
            assert r.status_code == 400 and r.json()["code"] == "weak_password"

            r = await client.post(
                "/api/auth/password/set",
                headers=hdr,
                json={"username": "taken_NAME", "new_password": "Owner!Pass2026x"},
            )
            assert r.status_code == 409 and r.json()["code"] == "username_taken"

            ok = await client.post(
                "/api/auth/password/set",
                headers=hdr,
                json={"username": "Owner_Login", "new_password": "Owner!Pass2026x"},
            )
            assert ok.status_code == 200
            data = ok.json()
            assert data["token_type"] == "bearer" and data["token"]
            assert len(data["recovery_codes"]) == 10 and len(set(data["recovery_codes"])) == 10

            # old sessions are superseded, new token works; Google identity/ownership preserved
            assert (await client.get("/api/auth/me", headers=hdr)).status_code == 401
            assert (await client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok_g2}"})).status_code == 401
            me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {data['token']}"})
            assert me.status_code == 200
            me_j = me.json()
            assert me_j["has_password"] is True
            assert me_j["username"] == "Owner_Login"
            assert me_j["is_owner"] is True
            assert me_j["email"] == "set1@example.com"

            async with factory() as s:
                rows = (await s.execute(select(UserRecoveryCode).where(UserRecoveryCode.user_id == "g-set-1"))).scalars().all()
                assert len(rows) == 10
                assert all(data["recovery_codes"][0].replace("-", "") not in r_.code_hash for r_ in rows)

            login = await client.post(
                "/api/auth/login", json={"username": "owner_login", "password": "Owner!Pass2026x"}
            )
            assert login.status_code == 200

            # second attempt: password already set -> must use change
            again = await client.post(
                "/api/auth/password/set",
                headers={"Authorization": f"Bearer {login.json()['token']}"},
                json={"username": "another_name", "new_password": "Another!Pass2026"},
            )
            assert again.status_code == 409 and again.json()["code"] == "password_already_set"
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_password_set_rejects_pat_and_admin(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with factory() as s:
                g = User(id="g-pat-1", google_sub="sub-pat1", email="pat1@example.com")
                s.add(g)
                await s.commit()
                _row, raw = await auth_svc.create_api_token(s, "g-pat-1", label="t")
            r = await client.post(
                "/api/auth/password/set",
                headers={"Authorization": f"Bearer {raw}"},
                json={"username": "pat_user", "new_password": "Pat!Pass2026xyz"},
            )
            assert r.status_code == 403
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_email_password_set_without_username_login_and_recovery(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with factory() as s:
                g = User(
                    id="g-email-1",
                    google_sub="sub-em1",
                    email="owner.sam@example.com",
                    email_norm="owner.sam@example.com",
                    email_verified=True,
                    is_owner=True,
                )
                unverified = User(
                    id="g-unv-1",
                    google_sub=None,
                    email="unv@example.com",
                    email_norm="unv@example.com",
                    email_verified=False,
                )
                s.add_all([g, unverified])
                await s.commit()
                tok_g = auth_svc.issue_session_jwt(g, get_settings())
                tok_unv = auth_svc.issue_session_jwt(unverified, get_settings())

            hdr = {"Authorization": f"Bearer {tok_g}"}
            # Password containing email local-part is rejected
            bad_pw = await client.post(
                "/api/auth/password/set",
                headers=hdr,
                json={"new_password": "My-Owner.Sam-2026!"},
            )
            assert bad_pw.status_code == 400 and bad_pw.json()["code"] == "weak_password"

            # Unverified-email user cannot omit username
            no_uname = await client.post(
                "/api/auth/password/set",
                headers={"Authorization": f"Bearer {tok_unv}"},
                json={"new_password": "Strong!Pass2026x"},
            )
            assert no_uname.status_code == 400 and no_uname.json()["code"] == "invalid_username"

            # Verified Google user sets password WITHOUT username
            ok = await client.post(
                "/api/auth/password/set",
                headers=hdr,
                json={"new_password": "Strong!Backup2026"},
            )
            assert ok.status_code == 200
            data = ok.json()
            assert data["token"] and len(data["recovery_codes"]) == 10
            # Old session is invalidated
            assert (await client.get("/api/auth/me", headers=hdr)).status_code == 401

            # Case-insensitive email login succeeds
            login = await client.post(
                "/api/auth/login",
                json={"username": "  Owner.SAM@Example.COM ", "password": "Strong!Backup2026"},
            )
            assert login.status_code == 200
            me = await client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {login.json()['token']}"}
            )
            assert me.status_code == 200
            me_j = me.json()
            assert me_j["email"] == "owner.sam@example.com"
            assert me_j["email_verified"] is True
            assert me_j["has_password"] is True
            assert me_j["username"] is None
            assert me_j["is_owner"] is True

            # Recovery reset by email (case-insensitive) rotates password & revokes old JWT
            reset = await client.post(
                "/api/auth/recovery/reset",
                json={
                    "username": "OWNER.SAM@EXAMPLE.COM",
                    "recovery_code": data["recovery_codes"][0],
                    "new_password": "Rotated!Backup2026",
                },
            )
            assert reset.status_code == 200
            assert (
                await client.get(
                    "/api/auth/me", headers={"Authorization": f"Bearer {login.json()['token']}"}
                )
            ).status_code == 401
            login2 = await client.post(
                "/api/auth/login",
                json={"username": "owner.sam@example.com", "password": "Rotated!Backup2026"},
            )
            assert login2.status_code == 200
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_email_anti_enumeration_and_dummy_argon2_verify(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with factory() as s:
                google_no_pw = User(
                    id="g-nopw-1",
                    google_sub="sub-nopw",
                    email="nopw@example.com",
                    email_norm="nopw@example.com",
                    email_verified=True,
                    password_hash=None,
                )
                unverified_with_pw = User(
                    id="g-unvpw-1",
                    google_sub=None,
                    email="unverified@example.com",
                    email_norm="unverified@example.com",
                    email_verified=False,
                    password_hash=auth_svc.hash_password("Valid!Pass2026x"),
                )
                google_with_pw = User(
                    id="g-withpw-1",
                    google_sub="sub-withpw",
                    email="withpw@example.com",
                    email_norm="withpw@example.com",
                    email_verified=True,
                    password_hash=auth_svc.hash_password("Valid!Pass2026x"),
                )
                s.add_all([google_no_pw, unverified_with_pw, google_with_pw])
                await s.commit()

            verify_calls: list[bool] = []
            real_verify = auth_svc.verify_password

            def spy_verify(stored_hash, password):
                verify_calls.append(stored_hash is None)
                return real_verify(stored_hash, password)

            monkeypatch.setattr(auth_svc, "verify_password", spy_verify)

            cases = [
                ("ghost@example.com", "Wrong!Pass2026", True),
                ("nopw@example.com", "Wrong!Pass2026", True),
                ("unverified@example.com", "Valid!Pass2026x", True),  # unverified email rejected
                ("withpw@example.com", "Wrong!Pass2026", False),
            ]
            responses = []
            for ident, pw, expect_dummy in cases:
                verify_calls.clear()
                r = await client.post("/api/auth/login", json={"username": ident, "password": pw})
                assert r.status_code == 401
                assert verify_calls == [expect_dummy], f"case={ident} verify_calls={verify_calls}"
                responses.append(r.json())

            # Identical error payload across all 4 cases (zero user/password enumeration)
            assert all(res == responses[0] for res in responses)
            assert responses[0]["code"] == "invalid_credentials"

            # Recovery reset on Google-only account without recovery codes still runs dummy verify
            verify_calls.clear()
            r_rec_nopw = await client.post(
                "/api/auth/recovery/reset",
                json={
                    "username": "nopw@example.com",
                    "recovery_code": "AAAA-BBBB-CCCC",
                    "new_password": "Reset!Pass2026x",
                },
            )
            assert r_rec_nopw.status_code == 401
            assert verify_calls == [True]

            verify_calls.clear()
            r_rec_ghost = await client.post(
                "/api/auth/recovery/reset",
                json={
                    "username": "ghost@example.com",
                    "recovery_code": "AAAA-BBBB-CCCC",
                    "new_password": "Reset!Pass2026x",
                },
            )
            assert r_rec_ghost.status_code == 401
            assert verify_calls == [True]
            assert r_rec_nopw.json() == r_rec_ghost.json()
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_password_lockout_does_not_block_google_oauth(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch,
        tmp_path,
        GOOGLE_CLIENT_ID="gid",
        GOOGLE_CLIENT_SECRET="gsec",
        GOOGLE_REDIRECT_URI="http://test/api/auth/google/callback",
        WEB_ORIGIN="http://testweb",
        AUTH_LOCKOUT_MAX_FAILURES="3",
        AUTH_LOGIN_RATE_PER_MIN="50",
        AUTH_LOGIN_USER_RATE_PER_MIN="50",
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as client:
            async with factory() as s:
                u = User(
                    id="g-lock-1",
                    google_sub="sub-lock-1",
                    email="locked@example.com",
                    email_norm="locked@example.com",
                    email_verified=True,
                    password_hash=auth_svc.hash_password("Real!Secret2026"),
                )
                s.add(u)
                await s.commit()

            # 3 failed password attempts lock password login
            for _ in range(2):
                r = await client.post(
                    "/api/auth/login", json={"username": "locked@example.com", "password": "wrong"}
                )
                assert r.status_code == 401
            locked_r = await client.post(
                "/api/auth/login", json={"username": "locked@example.com", "password": "wrong"}
            )
            assert locked_r.status_code == 429

            # Even with right password, password login stays locked
            blocked = await client.post(
                "/api/auth/login", json={"username": "locked@example.com", "password": "Real!Secret2026"}
            )
            assert blocked.status_code == 429

            # Google OAuth STILL succeeds while password login is locked
            async def fake_exchange(code, settings=None, redirect_uri=None):
                return {
                    "sub": "sub-lock-1",
                    "email": "locked@example.com",
                    "email_verified": True,
                    "name": "Locked Owner",
                }

            monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
            init = await client.get("/api/auth/google")
            state = init.cookies.get("chr_oauth_state")
            cb = await client.get("/api/auth/google/callback", params={"code": "ok", "state": state})
            assert cb.status_code in {302, 307}
            loc = cb.headers["location"]
            assert "#token=" in loc
            jwt_tok = loc.split("#token=", 1)[1]
            me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {jwt_tok}"})
            assert me.status_code == 200 and me.json()["email"] == "locked@example.com"
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_google_oauth_rejects_unverified_email_and_prehijack(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(
        monkeypatch,
        tmp_path,
        GOOGLE_CLIENT_ID="gid",
        GOOGLE_CLIENT_SECRET="gsec",
        GOOGLE_REDIRECT_URI="http://test/api/auth/google/callback",
        WEB_ORIGIN="http://testweb",
    )
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", follow_redirects=False) as client:
            # Registration forbids '@' so nobody can squat an email in username namespace
            reg = await client.post(
                "/api/auth/register",
                json={"username": "victim@gmail.com", "password": "Strong!Pass2026x"},
            )
            assert reg.status_code == 400 and reg.json()["code"] == "invalid_username"

            for bad_payload in (
                {"sub": "sub-unv-1", "email": "unv@gmail.com", "email_verified": False, "name": "Bad"},
                {"sub": "sub-unv-2", "email": "missing@gmail.com", "name": "Missing"},
            ):
                async def fake_exchange(code, settings=None, redirect_uri=None, _p=bad_payload):
                    return _p

                monkeypatch.setattr("app.services.auth.exchange_google_code", fake_exchange)
                client.cookies.clear()
                init = await client.get("/api/auth/google")
                state = init.cookies.get("chr_oauth_state")
                cb = await client.get("/api/auth/google/callback", params={"code": "c", "state": state})
                assert cb.status_code in {302, 307}
                assert "error=email_not_verified" in cb.headers["location"]

            async with factory() as s:
                users = (await s.execute(select(User))).scalars().all()
                assert users == []
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_cli_break_glass_set_password(monkeypatch, tmp_path):
    from app import cli_auth

    # Parser must never accept --password as a CLI argument
    parser = cli_auth.build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["set-password", "--email", "a@b.com", "--password", "leak"])

    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        async with factory() as s:
            owner = User(
                id="cli-owner-1",
                google_sub="sub-cli-1",
                email="cli.owner@example.com",
                email_norm="cli.owner@example.com",
                email_verified=True,
                is_owner=True,
                failed_login_count=4,
            )
            unv = User(
                id="cli-unv-1",
                email="unv.cli@example.com",
                email_norm="unv.cli@example.com",
                email_verified=False,
            )
            s.add_all([owner, unv])
            await s.commit()
            old_jwt = auth_svc.issue_session_jwt(owner, get_settings())

            # Rejects unverified & unknown emails
            with pytest.raises(auth_svc.AuthError) as e_unv:
                await cli_auth.set_password_for_email(
                    s, email="unv.cli@example.com", new_password="Strong!CliPass2026"
                )
            assert e_unv.value.code == "user_not_found"

            # Rejects password containing email local part
            with pytest.raises(auth_svc.AuthError) as e_weak:
                await cli_auth.set_password_for_email(
                    s, email="CLI.OWNER@Example.com", new_password="My-cli.owner-2026!"
                )
            assert e_weak.value.code == "weak_password"

            user, codes = await cli_auth.set_password_for_email(
                s, email="CLI.OWNER@Example.com", new_password="BreakGlass!Pass2026"
            )
            assert user.id == "cli-owner-1"
            assert user.password_hash and user.password_updated_at is not None
            assert user.failed_login_count == 0
            assert len(codes) == 10 and len(set(codes)) == 10

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Old JWT was revoked by password_updated_at bump
            assert (
                await client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_jwt}"})
            ).status_code == 401
            # Can now log in by email with the CLI-set password
            login = await client.post(
                "/api/auth/login",
                json={"username": "cli.owner@example.com", "password": "BreakGlass!Pass2026"},
            )
            assert login.status_code == 200
    finally:
        await _cleanup_app(engine)


@pytest.mark.asyncio
async def test_dev_auto_login_default_off_and_guarded_by_env_and_ip(monkeypatch, tmp_path):
    engine, factory, _ = await _make_test_app(monkeypatch, tmp_path)
    try:
        async with factory() as s:
            owner = User(
                id="dev-owner-1",
                email="dev.owner@example.com",
                email_norm="dev.owner@example.com",
                email_verified=True,
                is_owner=True,
            )
            other = User(
                id="dev-other-1",
                username="dev_other",
                is_owner=False,
            )
            s.add_all([owner, other])
            s.add_all([
                Material(
                    id="m-dev-owner",
                    user_id="dev-owner-1",
                    source_type="text",
                    title="Owner item",
                    raw_text="owner secret note",
                    processing_status="done",
                ),
                Material(
                    id="m-dev-other",
                    user_id="dev-other-1",
                    source_type="text",
                    title="Other item",
                    raw_text="other user note",
                    processing_status="done",
                ),
            ])
            await s.commit()

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Default OFF: status reports dev_auto_login=False and endpoint returns 404
            st_off = await client.get("/api/auth/status")
            assert st_off.status_code == 200
            assert st_off.json()["dev_auto_login"] is False
            assert (await client.post("/api/auth/dev-login")).status_code == 404

            # 2. Enabled in development on loopback & RFC1918 LAN
            monkeypatch.setenv("DEV_AUTO_LOGIN_OWNER", "true")
            monkeypatch.setenv("APP_ENV", "development")
            get_settings.cache_clear()

            st_on = await client.get("/api/auth/status")
            assert st_on.status_code == 200
            assert st_on.json()["dev_auto_login"] is True

            dev_res = await client.post("/api/auth/dev-login")
            assert dev_res.status_code == 200
            tok = dev_res.json()["token"]
            assert dev_res.json()["token_type"] == "bearer"

            # Issued token is a real owner JWT with normal per-user isolation
            me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok}"})
            assert me.status_code == 200
            assert me.json()["id"] == "dev-owner-1"
            assert me.json()["is_owner"] is True

            mats = await client.get("/api/materials", headers={"Authorization": f"Bearer {tok}"})
            assert mats.status_code == 200
            body = mats.json()
            assert body["total"] == 1
            ids = [m["id"] for m in body["items"]]
            assert ids == ["m-dev-owner"]

            # Other LAN devices are refused by default: anyone on the Wi-Fi would become the owner
            for lan_ip in ("192.168.68.110", "10.0.1.5", "172.16.0.9"):
                st_lan = await client.get("/api/auth/status", headers={"X-Forwarded-For": lan_ip})
                assert st_lan.json()["dev_auto_login"] is False
                assert (
                    await client.post("/api/auth/dev-login", headers={"X-Forwarded-For": lan_ip})
                ).status_code == 404

            # ...and allowed only with DEV_AUTO_LOGIN_LAN=true
            monkeypatch.setenv("DEV_AUTO_LOGIN_LAN", "true")
            get_settings.cache_clear()
            for lan_ip in ("192.168.68.110", "10.0.1.5", "172.16.0.9"):
                assert (
                    await client.post("/api/auth/dev-login", headers={"X-Forwarded-For": lan_ip})
                ).status_code == 200
            monkeypatch.delenv("DEV_AUTO_LOGIN_LAN")
            get_settings.cache_clear()

            # 3. Public IP in X-Forwarded-For or X-Real-IP -> strictly 404 & status False
            for bad_xff in ("8.8.8.8", "192.168.68.110, 203.0.113.9", "not-an-ip"):
                st_pub = await client.get("/api/auth/status", headers={"X-Forwarded-For": bad_xff})
                assert st_pub.json()["dev_auto_login"] is False
                assert (
                    await client.post("/api/auth/dev-login", headers={"X-Forwarded-For": bad_xff})
                ).status_code == 404

            assert (
                await client.post("/api/auth/dev-login", headers={"X-Real-IP": "1.1.1.1"})
            ).status_code == 404

            # 4. APP_ENV=production -> hard-disabled even on loopback
            monkeypatch.setenv("APP_ENV", "production")
            get_settings.cache_clear()
            assert (await client.get("/api/auth/status")).json()["dev_auto_login"] is False
            assert (await client.post("/api/auth/dev-login")).status_code == 404
    finally:
        await _cleanup_app(engine)


