"""Tests for lightweight material card endpoint, lazy raw_text endpoint, and API gzip."""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db import Base, get_session
from app.main import app
from app.models import Material, ProcessingStatus, SourceType


@pytest.mark.asyncio
async def test_material_card_view_raw_text_and_gzip(tmp_path: Path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{(tmp_path / 'perf_card.db').as_posix()}"
    monkeypatch.setenv("CHRONICUM_LITE", "true")
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("WEB_API_TOKEN", "test-admin-token-perf-1234567890")
    monkeypatch.setenv("APP_ENV", "development")
    get_settings.cache_clear()

    engine = create_async_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    Session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def override_session():
        async with Session() as s:
            yield s

    app.dependency_overrides[get_session] = override_session
    try:
        big_raw = ("Подробный транскрипт лекции про оптимизацию веба. " * 200).strip()
        big_evidence = [{"kind": "ocr", "text": "x" * 500, "t_sec": i} for i in range(40)]

        async with Session() as session:
            session.add(
                Material(
                    id="mat-perf-1",
                    title="Тестовая тяжёлая карточка",
                    source_type=SourceType.TIKTOK.value,
                    summary="Краткая выжимка карточки",
                    main_idea="Главная мысль",
                    digest="- Пункт один\n- Пункт два",
                    raw_text=big_raw,
                    evidence=big_evidence,
                    locked_fields=["title"],
                    key_ideas=["Идея 1", "Идея 2"],
                    processing_status=ProcessingStatus.DONE.value,
                    duration_seconds=125.0,
                )
            )
            await session.commit()

        headers = {
            "Authorization": "Bearer test-admin-token-perf-1234567890",
            "Accept-Encoding": "gzip",
        }

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1) Lightweight card view omits raw_text and evidence while preserving metadata
            r_card = await client.get("/api/materials/mat-perf-1?view=card", headers=headers)
            assert r_card.status_code == 200
            card = r_card.json()
            assert card["id"] == "mat-perf-1"
            assert card["title"] == "Тестовая тяжёлая карточка"
            assert card["raw_text"] is None
            assert card["has_raw_text"] is True
            assert card["raw_text_length"] == len(big_raw)
            assert card["evidence"] == []
            assert card["locked_fields"] == []
            assert card["key_ideas"] == ["Идея 1", "Идея 2"]

            # 2) Default full view stays backwards-compatible (e.g., MCP client)
            r_full = await client.get("/api/materials/mat-perf-1", headers=headers)
            assert r_full.status_code == 200
            assert r_full.headers.get("content-encoding") == "gzip"
            full = r_full.json()
            assert full["raw_text"] == big_raw
            assert len(full["evidence"]) == 40
            assert full["has_raw_text"] is True
            assert full["raw_text_length"] == len(big_raw)

            # 3) Dedicated lazy raw-text endpoint returns full transcript
            r_raw = await client.get("/api/materials/mat-perf-1/raw-text", headers=headers)
            assert r_raw.status_code == 200
            assert r_raw.headers.get("content-encoding") == "gzip"
            raw_body = r_raw.json()
            assert raw_body["id"] == "mat-perf-1"
            assert raw_body["raw_text"] == big_raw
            assert raw_body["duration_seconds"] == 125.0

            # 4) List endpoint still works with deferred columns
            r_list = await client.get("/api/materials", headers=headers)
            assert r_list.status_code == 200
            assert r_list.json()["total"] == 1
            assert r_list.json()["items"][0]["id"] == "mat-perf-1"
    finally:
        app.dependency_overrides.pop(get_session, None)
        await engine.dispose()
        get_settings.cache_clear()
