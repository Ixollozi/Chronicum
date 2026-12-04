"""Regression test for lifespan shutdown when backup_task is cancelled."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import FastAPI


@pytest.mark.asyncio
async def test_lifespan_shutdown_releases_lock_and_queue_when_backup_task_cancelled(monkeypatch, tmp_path):
    from app import main as main_mod
    from app.config import get_settings

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("CHRONICUM_LITE", "true")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("WEB_API_TOKEN", "strong-prod-token-for-lifespan-test-01")
    monkeypatch.setenv("JWT_SECRET", "0123456789abcdef0123456789abcdef")
    monkeypatch.setenv("AI_PROVIDER", "google")
    monkeypatch.setenv("GOOGLE_AI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "")
    get_settings.cache_clear()

    calls: list[str] = []

    class _FakeLock:
        def release(self) -> None:
            calls.append("lock_release")

    def _fake_acquire(_db_path):
        calls.append("lock_acquire")
        return _FakeLock()

    async def _fake_init_lite_db():
        calls.append("init_lite_db")

    async def _fake_recover():
        calls.append("recover")

    def _fake_watchdog():
        calls.append("watchdog")

    async def _fake_shutdown():
        calls.append("shutdown_lite_queue")

    async def _sleeping_backup():
        calls.append("backup_started")
        await asyncio.sleep(3600)

    def _fake_start_backup(_cfg):
        return asyncio.create_task(_sleeping_backup())

    monkeypatch.setattr("app.services.sqlite_lock.acquire_sqlite_process_lock", _fake_acquire)
    monkeypatch.setattr("app.db.init_lite_db", _fake_init_lite_db)
    monkeypatch.setattr("app.services.queue.recover_lite_queue", _fake_recover)
    monkeypatch.setattr("app.services.queue.start_lite_watchdog", _fake_watchdog)
    monkeypatch.setattr("app.services.queue.shutdown_lite_queue", _fake_shutdown)
    monkeypatch.setattr("app.services.backup.start_auto_backup_task", _fake_start_backup)
    monkeypatch.setattr(main_mod, "_mcp_server", SimpleNamespace(session_manager=None))

    try:
        async with main_mod.lifespan(FastAPI()):
            await asyncio.sleep(0)
        assert "lock_acquire" in calls
        assert "backup_started" in calls
        assert "shutdown_lite_queue" in calls
        assert "lock_release" in calls
        assert calls.index("shutdown_lite_queue") < calls.index("lock_release")
    finally:
        get_settings.cache_clear()
