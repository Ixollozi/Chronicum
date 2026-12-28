"""Two devices and a server with real databases, talking through the real sync API."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.services.storage as storage_mod
import app.services.sync as sync_mod
from app.api.deps import require_auth
from app.api.sync_routes import router
from app.db import Base, get_session
from app.models import Material, SyncTombstone
from app.services.auth import AuthContext
from app.services.sync_plan import build_plan

T0 = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
ADMIN = AuthContext(user_id="u1", is_admin=True)
REAL_CLIENT = httpx.AsyncClient


def card(mid: str, when: datetime = T0, **kw) -> Material:
    kw.setdefault("title", mid)
    kw.setdefault("processing_status", "done")
    return Material(
        id=mid, source_type="note", user_id="u1", content_hash=f"h-{mid}", created_at=when, updated_at=when, **kw
    )


class World:
    def __init__(self, tmp: Path):
        self.tmp, self.db, self.state, self.engines, self.calls = tmp, {}, {}, [], []
        self.api = FastAPI()

    async def start(self):
        for name in ("server", "a", "b"):
            engine = create_async_engine(f"sqlite+aiosqlite:///{(self.tmp / name).as_posix()}.db")
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            self.engines.append(engine)
            self.db[name] = async_sessionmaker(engine, expire_on_commit=False)
            self.state[name] = (None, {})

        async def session():
            async with self.db["server"]() as s:
                yield s

        self.api.include_router(router)
        self.api.dependency_overrides[get_session] = session
        self.api.dependency_overrides[require_auth] = lambda: AuthContext(user_id="u1", is_admin=False)

    async def add(self, node: str, *rows):
        async with self.db[node]() as s:
            s.add_all(rows)
            await s.commit()

    async def sync(self, node: str):
        sync_mod._clean_state, sync_mod._retry_at = self.state[node]
        async with self.db[node]() as s:
            result = await sync_mod.run_sync(s, ADMIN)
        self.state[node] = (sync_mod._clean_state, sync_mod._retry_at)
        return result

    async def cards(self, node: str) -> dict[str, tuple[str, datetime]]:
        async with self.db[node]() as s:
            rows = (await s.execute(select(Material))).scalars().all()
            return {m.id: (m.title, m.updated_at) for m in rows}


@pytest.fixture
async def world(tmp_path: Path, monkeypatch):
    w = World(tmp_path)
    await w.start()

    async def seen(request):
        w.calls.append((request.method, request.url.path))

    def client(**kw):
        return REAL_CLIENT(transport=httpx.ASGITransport(app=w.api), event_hooks={"request": [seen]})

    monkeypatch.setattr(sync_mod.httpx, "AsyncClient", client)
    monkeypatch.setattr(sync_mod, "_clean_state", None)
    monkeypatch.setattr(sync_mod, "_retry_at", {})
    monkeypatch.setattr(sync_mod, "load_remote_session", lambda: {"server": "http://srv", "token": "t"})
    monkeypatch.setattr(sync_mod, "device_id", lambda: "dev")
    monkeypatch.setattr(sync_mod, "resolve_storage_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(storage_mod, "resolve_storage_root", lambda *a, **k: tmp_path)
    yield w
    for e in w.engines:
        await e.dispose()


@pytest.mark.asyncio
async def test_late_card_with_old_date_reaches_the_other_device(world: World):
    await world.add("b", card("new", T0 + timedelta(days=5)))
    await world.sync("b")
    await world.sync("a")
    # b was offline with an older card; a has already seen a newer date.
    await world.add("b", card("late", T0))
    await world.sync("b")
    await world.sync("a")
    assert await world.cards("a") == await world.cards("b") == await world.cards("server")
    assert set(await world.cards("a")) == {"new", "late"}


@pytest.mark.asyncio
async def test_newer_edit_wins_and_dates_do_not_drift(world: World):
    await world.add("a", card("x", T0, title="old"))
    await world.add("b", card("x", T0 + timedelta(hours=1), title="edited"))
    for node in ("a", "b", "a", "b"):
        await world.sync(node)
    a, b, srv = [await world.cards(n) for n in ("a", "b", "server")]
    assert a == b == srv
    assert a["x"][0] == "edited"
    assert a["x"][1].replace(tzinfo=timezone.utc) == T0 + timedelta(hours=1)


@pytest.mark.asyncio
async def test_delete_travels_and_card_does_not_come_back(world: World):
    await world.add("a", card("gone"), card("stays"))
    await world.sync("a")
    await world.sync("b")
    async with world.db["b"]() as s:
        await s.delete(await s.get(Material, "gone"))
        s.add(SyncTombstone(entity_type="material", entity_id="gone", user_id="u1", deleted_at=T0 + timedelta(hours=1)))
        await s.commit()
    for node in ("b", "a", "b", "a"):
        await world.sync(node)
    for node in ("a", "b", "server"):
        assert set(await world.cards(node)) == {"stays"}


@pytest.mark.asyncio
async def test_file_reaches_server_and_other_device_without_changing_dates(world: World):
    (world.tmp / "src.bin").write_bytes(b"photo")
    await world.add("a", card("pic", file_path="src.bin"))
    await world.sync("a")
    await world.sync("b")
    for node in ("server", "b"):
        async with world.db[node]() as s:
            m = await s.get(Material, "pic")
            assert m.file_path and sync_mod._has_file(m)
            assert m.updated_at.replace(tzinfo=timezone.utc) == T0


@pytest.mark.asyncio
async def test_unfinished_card_waits_until_done(world: World):
    await world.add("server", card("job", processing_status="processing"))
    await world.sync("a")
    assert await world.cards("a") == {}
    async with world.db["server"]() as s:
        m = await s.get(Material, "job")
        m.processing_status, m.updated_at = "done", T0 + timedelta(minutes=1)
        await s.commit()
    await world.sync("a")
    assert set(await world.cards("a")) == {"job"}


@pytest.mark.asyncio
async def test_idle_sync_is_one_request(world: World):
    await world.add("a", card("x"))
    await world.sync("a")
    await world.sync("a")
    world.calls.clear()
    await world.sync("a")
    assert world.calls == [("GET", "/api/sync/manifest")]


@pytest.mark.asyncio
async def test_many_cards_arrive_in_one_run(world: World):
    await world.add("server", *[card(f"m{i:03}", T0) for i in range(130)])
    await world.sync("a")
    assert await world.cards("a") == await world.cards("server")


@pytest.mark.asyncio
async def test_old_server_without_manifest_still_syncs(world: World):
    @world.api.middleware("http")
    async def no_new_routes(request, call_next):
        if request.url.path.endswith(("/manifest", "/fetch")):
            return Response(status_code=404)
        return await call_next(request)

    await world.add("server", card("x"))
    assert (await world.sync("a"))["ok"]
    assert set(await world.cards("a")) == {"x"}


def test_purged_media_is_not_requested_again():
    row = {"id": "x", "u": T0.isoformat(), "s": "done"}
    has, purged = {"material": [{**row, "f": True, "p": False}]}, {"material": [{**row, "f": False, "p": True}]}
    assert sync_mod.file_transfers(purged, has) == ([], [])
    assert build_plan(has, purged).empty
