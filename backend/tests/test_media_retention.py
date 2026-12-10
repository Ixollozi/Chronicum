"""Tests for media retention cleanup, disk guard, path safety, reconcile, and deploy units."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from app.config import PROJECT_ROOT, Settings, get_settings
from app.services.disk_guard import (
    DiskGuardError,
    assert_media_ingest_allowed,
    evaluate_disk_status,
    reset_disk_guard_cache,
)
from app.services.media_retention import (
    run_cleanup,
    run_reconcile,
    run_report,
    run_watch,
)


def _create_test_db(db_path: Path) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT UNIQUE, status TEXT);
        CREATE TABLE materials (
            id TEXT PRIMARY KEY,
            title TEXT,
            source_type TEXT NOT NULL,
            entry_kind TEXT DEFAULT 'knowledge',
            source_url TEXT,
            processing_status TEXT DEFAULT 'done',
            file_path TEXT,
            locked_fields TEXT,
            usefulness_score INTEGER,
            created_at DATETIME,
            updated_at DATETIME,
            media_state TEXT,
            media_purged_at DATETIME
        );
        CREATE TABLE material_tags (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            material_id TEXT,
            tag_id INTEGER,
            proposed BOOLEAN DEFAULT 0
        );
        CREATE TABLE corrections (
            id TEXT PRIMARY KEY,
            material_id TEXT,
            note TEXT
        );
        CREATE TABLE material_client_links (
            id TEXT PRIMARY KEY,
            material_id TEXT,
            client_id TEXT
        );
        """
    )
    conn.commit()
    conn.close()


def _insert_material(
    db_path: Path,
    *,
    mid: str | None = None,
    source_type: str = "youtube",
    entry_kind: str = "knowledge",
    source_url: str | None = "https://youtube.com/watch?v=abc",
    processing_status: str = "done",
    file_path: str | None = None,
    locked_fields: list | None = None,
    usefulness_score: int | None = None,
    age_days: float = 40.0,
    updated_age_days: float | None = None,
    media_state: str | None = None,
) -> str:
    mid = mid or str(uuid4())
    now = datetime.now(timezone.utc)
    created = (now - timedelta(days=age_days)).strftime("%Y-%m-%d %H:%M:%S")
    updated = (
        (now - timedelta(days=updated_age_days)).strftime("%Y-%m-%d %H:%M:%S")
        if updated_age_days is not None
        else created
    )
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        INSERT INTO materials (
            id, title, source_type, entry_kind, source_url, processing_status,
            file_path, locked_fields, usefulness_score, created_at, updated_at, media_state
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            mid,
            "Secret Title That Must Never Be Logged",
            source_type,
            entry_kind,
            source_url,
            processing_status,
            file_path,
            json.dumps(locked_fields) if locked_fields is not None else None,
            usefulness_score,
            created,
            updated,
            media_state,
        ),
    )
    conn.commit()
    conn.close()
    return mid


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    db_path = tmp_path / "chronicum.db"
    storage = tmp_path / "files"
    log_path = tmp_path / "logs" / "media-cleanup.log"
    storage.mkdir(parents=True, exist_ok=True)
    defaults = dict(
        _env_file=None,
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        storage_path=str(storage),
        media_cleanup_log_path=str(log_path),
        media_disk_path=str(storage),
        media_retention_days=30,
        media_derived_retention_days=90,
        media_retention_min_age_hours=0,
        media_cleanup_dry_run=False,
        media_cleanup_max_items=500,
        media_disk_alert_gb=5.0,
        media_disk_short_window_gb=3.0,
        media_disk_hard_gb=1.5,
        media_disk_resume_gb=7.0,
        media_alert_telegram="off",
    )
    defaults.update(overrides)
    return Settings(**defaults)


def _mock_disk_free_gb(monkeypatch: pytest.MonkeyPatch, gb: float) -> None:
    reset_disk_guard_cache()
    free_b = int(gb * (1024**3))
    total_b = int(40 * (1024**3))
    monkeypatch.setattr(
        "app.services.disk_guard.shutil.disk_usage",
        lambda _p: SimpleNamespace(total=total_b, used=total_b - free_b, free=free_b),
    )


def test_cleanup_age_status_uploads_and_protections(tmp_path, monkeypatch):
    _mock_disk_free_gb(monkeypatch, 20.0)
    db_path = tmp_path / "chronicum.db"
    _create_test_db(db_path)
    cfg = _make_settings(tmp_path)
    root = Path(cfg.storage_path)

    # 1. Eligible old YouTube video -> deleted (and companion .mp3 kept in Stage 1)
    yt_dir = root / "youtube" / "run000000001"
    yt_dir.mkdir(parents=True)
    yt_mp4 = yt_dir / "clip.mp4"
    yt_mp3 = yt_dir / "clip.mp3"
    yt_mp4.write_bytes(b"v" * 2048)
    yt_mp3.write_bytes(b"a" * 512)
    m_old = _insert_material(db_path, source_type="youtube", file_path=str(yt_mp4), age_days=35.0)

    # 2. Exactly at boundary (29 days) or updated recently -> kept
    yt2_dir = root / "instagram" / "run000000002"
    yt2_dir.mkdir(parents=True)
    yt2_mp4 = yt2_dir / "reel.mp4"
    yt2_mp4.write_bytes(b"v" * 1024)
    _insert_material(
        db_path,
        source_type="instagram",
        source_url="https://instagram.com/reel/xyz",
        file_path=str(yt2_mp4),
        age_days=60.0,
        updated_age_days=5.0,
    )

    # 3. Processing / awaiting_full -> skipped
    yt3_dir = root / "tiktok" / "run000000003"
    yt3_dir.mkdir(parents=True)
    yt3_mp4 = yt3_dir / "tt.mp4"
    yt3_mp4.write_bytes(b"v" * 1024)
    _insert_material(
        db_path,
        source_type="tiktok",
        source_url="https://tiktok.com/@u/video/1",
        processing_status="awaiting_full",
        file_path=str(yt3_mp4),
        age_days=50.0,
    )

    # 4. User uploads (video/pdf/voice/image) -> NEVER deleted
    up_file = root / f"{uuid4().hex}.mp4"
    up_file.write_bytes(b"user-upload" * 100)
    _insert_material(db_path, source_type="video", source_url=None, file_path=str(up_file), age_days=200.0)

    # 5. Without source_url -> skipped
    no_url_dir = root / "youtube" / "run000000005"
    no_url_dir.mkdir(parents=True)
    no_url_mp4 = no_url_dir / "nourl.mp4"
    no_url_mp4.write_bytes(b"v" * 512)
    _insert_material(db_path, source_type="youtube", source_url="", file_path=str(no_url_mp4), age_days=90.0)

    # 6. Protected via locked_fields, Correction, MaterialClientLink, entry_kind != knowledge, keep tag
    prot_files: list[Path] = []
    for idx, kw in enumerate(
        [
            {"locked_fields": ["summary"]},
            {"entry_kind": "task"},
            {},  # Correction
            {},  # MaterialClientLink
            {},  # keep tag
        ]
    ):
        d = root / "youtube" / f"prot0000000{idx}"
        d.mkdir(parents=True)
        fp = d / "p.mp4"
        fp.write_bytes(b"keep-me")
        prot_files.append(fp)
        pid = _insert_material(db_path, source_type="youtube", file_path=str(fp), age_days=120.0, **kw)
        conn = sqlite3.connect(str(db_path))
        if idx == 2:
            conn.execute("INSERT INTO corrections (id, material_id, note) VALUES (?, ?, ?)", (str(uuid4()), pid, "canon"))
        elif idx == 3:
            conn.execute("INSERT INTO material_client_links (id, material_id, client_id) VALUES (?, ?, ?)", (str(uuid4()), pid, "c1"))
        elif idx == 4:
            conn.execute("INSERT INTO tags (id, name, status) VALUES (1, 'keep', 'approved')")
            conn.execute("INSERT INTO material_tags (material_id, tag_id) VALUES (?, 1)", (pid,))
        conn.commit()
        conn.close()

    res = run_cleanup(cfg)
    assert res["eligible"] == 1
    assert res["deleted_files"] == 1
    assert res["freed_bytes"] == 2048
    assert not yt_mp4.exists()
    assert yt_mp3.exists()  # audio stays until Stage 2 (90d)
    assert yt2_mp4.exists()
    assert yt3_mp4.exists()
    assert up_file.exists()
    assert no_url_mp4.exists()
    for pf in prot_files:
        assert pf.exists()

    # Check DB updated cleanly & idempotent second run
    conn = sqlite3.connect(str(db_path))
    row = conn.execute("SELECT media_state, media_purged_at FROM materials WHERE id=?", (m_old,)).fetchone()
    conn.close()
    assert row[0] == "video_purged"
    assert row[1] is not None

    res2 = run_cleanup(cfg)
    assert res2["eligible"] == 0
    assert res2["deleted_files"] == 0

    # Check JSONL log: valid JSON, relative paths only, no URLs or titles
    log_lines = Path(cfg.media_cleanup_log_path).read_text(encoding="utf-8").splitlines()
    assert len(log_lines) >= 2
    for line in log_lines:
        obj = json.loads(line)
        assert "Secret Title" not in line
        assert "youtube.com/watch" not in line
        if "path" in obj:
            assert not Path(obj["path"]).is_absolute()


def test_min_age_ctime_dry_run_and_disabled(tmp_path, monkeypatch):
    _mock_disk_free_gb(monkeypatch, 20.0)
    db_path = tmp_path / "chronicum.db"
    _create_test_db(db_path)

    cfg = _make_settings(tmp_path, media_retention_min_age_hours=24, media_cleanup_dry_run=True)
    root = Path(cfg.storage_path)
    yt_dir = root / "youtube" / "run_young01"
    yt_dir.mkdir(parents=True)
    fp = yt_dir / "clip.mp4"
    fp.write_bytes(b"video-bytes")
    # Simulate yt-dlp setting mtime to 2018 while ctime is right now
    os.utime(fp, (1514764800, 1514764800))
    _insert_material(db_path, source_type="youtube", file_path=str(fp), age_days=45.0)

    res_young = run_cleanup(cfg, dry_run=False)
    assert res_young["eligible"] == 0
    assert fp.exists()

    # Now disable min_age, test dry_run=True
    cfg2 = _make_settings(tmp_path, media_retention_min_age_hours=0, media_cleanup_dry_run=True)
    res_dry = run_cleanup(cfg2)
    assert res_dry["dry_run"] is True
    assert res_dry["eligible"] == 1
    assert fp.exists()

    # MEDIA_RETENTION_DAYS=0 disables completely
    cfg_off = _make_settings(tmp_path, media_retention_days=0, media_cleanup_dry_run=False)
    res_off = run_cleanup(cfg_off)
    assert res_off.get("disabled") is True
    assert fp.exists()


def test_path_safety_outside_root_windows_paths_and_symlinks(tmp_path, monkeypatch):
    _mock_disk_free_gb(monkeypatch, 20.0)
    db_path = tmp_path / "chronicum.db"
    _create_test_db(db_path)
    cfg = _make_settings(tmp_path)
    root = Path(cfg.storage_path)

    outside_file = tmp_path / "outside_secret.mp4"
    outside_file.write_bytes(b"must-not-delete")

    # Outside relative traversal + absolute outside + Windows-style path
    _insert_material(db_path, source_type="youtube", file_path="../outside_secret.mp4", age_days=80.0)
    _insert_material(db_path, source_type="youtube", file_path=str(outside_file), age_days=80.0)
    _insert_material(db_path, source_type="youtube", file_path=r"D:\Cursor\Chronicum\data\files\youtube\abc\x.mp4", age_days=80.0)

    # Symlink test (skip gracefully on Windows if unprivileged symlink creation fails)
    sym_dir = root / "youtube" / "symdir"
    sym_dir.mkdir(parents=True)
    sym_file = sym_dir / "link.mp4"
    try:
        sym_file.symlink_to(outside_file)
        _insert_material(db_path, source_type="youtube", file_path=str(sym_file), age_days=80.0)
    except OSError:
        pass

    res = run_cleanup(cfg)
    assert res["deleted_files"] == 0
    assert outside_file.exists()
    assert res["skipped"].get("outside_root", 0) >= 2


def test_reconcile_marks_absent_and_report(tmp_path, monkeypatch):
    _mock_disk_free_gb(monkeypatch, 15.0)
    db_path = tmp_path / "chronicum.db"
    _create_test_db(db_path)
    cfg = _make_settings(tmp_path)
    root = Path(cfg.storage_path)

    # Simulated transferred Windows path (absent on server)
    mid_win = _insert_material(
        db_path,
        source_type="instagram",
        file_path=r"D:\Cursor\Chronicum\data\files\instagram\123456\vid.mp4",
        age_days=10.0,
    )
    # Local file present
    yt_dir = root / "youtube" / "present01"
    yt_dir.mkdir(parents=True)
    fp = yt_dir / "v.mp4"
    fp.write_bytes(b"x" * 100)
    mid_ok = _insert_material(db_path, source_type="youtube", file_path=str(fp), age_days=10.0)

    rec = run_reconcile(cfg)
    assert rec["marked_absent"] == 1
    assert rec["already_ok"] == 1

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT media_state FROM materials WHERE id=?", (mid_win,)).fetchone()[0] == "absent"
    assert conn.execute("SELECT media_state FROM materials WHERE id=?", (mid_ok,)).fetchone()[0] is None
    conn.close()

    rep = run_report(cfg)
    assert rep["classes"]["video_url"]["bytes"] == 100
    assert rep["absent_or_missing_local_file"] == 1


def test_disk_guard_hysteresis_emergency_steps_and_api_503(tmp_path, monkeypatch):
    db_path = tmp_path / "chronicum.db"
    _create_test_db(db_path)
    cfg = _make_settings(tmp_path, media_cleanup_dry_run=False)
    root = Path(cfg.storage_path)

    # Put a 10-day-old YouTube video + a 100-day-old user upload + tts_cache
    yt_dir = root / "youtube" / "emerg01"
    yt_dir.mkdir(parents=True)
    yt_mp4 = yt_dir / "v.mp4"
    yt_mp4.write_bytes(b"v" * 4096)
    _insert_material(db_path, source_type="youtube", file_path=str(yt_mp4), age_days=10.0)

    up_file = root / f"{uuid4().hex}.mp4"
    up_file.write_bytes(b"upload" * 50)
    _insert_material(db_path, source_type="video", source_url=None, file_path=str(up_file), age_days=100.0)

    tts = root / "tts_cache"
    tts.mkdir(parents=True)
    (tts / "abc.mp3").write_bytes(b"tts")

    # 1. Above alert (6 GB), prev ok -> ok
    _mock_disk_free_gb(monkeypatch, 6.0)
    assert evaluate_disk_status(cfg, prev_level="ok").level == "ok"

    # 2. Below 5 GB (4.2 GB) -> alert; hysteresis keeps alert at 6.0 GB until >= 7 GB
    _mock_disk_free_gb(monkeypatch, 4.2)
    assert evaluate_disk_status(cfg, prev_level="ok").level == "alert"
    _mock_disk_free_gb(monkeypatch, 6.0)
    assert evaluate_disk_status(cfg, prev_level="alert").level == "alert"
    _mock_disk_free_gb(monkeypatch, 7.1)
    assert evaluate_disk_status(cfg, prev_level="alert").level == "ok"

    # 3. Critical (< 1.5 GB) triggers stepped emergency cleanup (14,7,3,1) -> deletes 10d video & tts_cache, keeps upload!
    _mock_disk_free_gb(monkeypatch, 1.2)
    w_res = run_watch(cfg, dry_run=False)
    assert w_res["level_before"] == "critical"
    assert not yt_mp4.exists()
    assert not (tts / "abc.mp3").exists()
    assert up_file.exists()

    # 4. assert_media_ingest_allowed blocks URL media & heavy uploads at alert, lets small notes/articles pass
    _mock_disk_free_gb(monkeypatch, 4.0)
    with pytest.raises(DiskGuardError) as exc_info:
        assert_media_ingest_allowed(cfg, source_type="youtube")
    assert "Диск почти заполнен" in exc_info.value.message
    assert_media_ingest_allowed(cfg, source_type="note")
    assert_media_ingest_allowed(cfg, source_type="article")


@pytest.mark.asyncio
async def test_health_exposes_disk_ok_without_numbers_and_details_requires_auth(tmp_path, monkeypatch):
    from app import main as main_mod

    _mock_disk_free_gb(monkeypatch, 3.5)
    monkeypatch.setenv("MEDIA_DISK_PATH", str(tmp_path))
    monkeypatch.setenv("MEDIA_CLEANUP_LOG_PATH", str(tmp_path / "media-cleanup.log"))
    monkeypatch.setenv("MEDIA_DISK_ALERT_GB", "5")
    get_settings.cache_clear()
    reset_disk_guard_cache()

    # /health now reads the key pool through get_session: point it at a throwaway DB, not data/.
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

    from app.db import configure_sqlite_engine, get_session
    from app.services.schema_migrate import ensure_schema

    db_path = tmp_path / "health.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    get_settings.cache_clear()
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    configure_sqlite_engine(engine)
    async with engine.begin() as conn:
        await ensure_schema(conn)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _test_session():
        async with factory() as session:
            yield session

    main_mod.app.dependency_overrides[get_session] = _test_session
    try:
        transport = httpx.ASGITransport(app=main_mod.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r = await client.get("/health")
            assert r.status_code == 200
            body = r.json()
            assert body["disk_ok"] is False
            assert body["media_ingest"] == "paused"
            assert "disk_free_gb" not in body

            r_det = await client.get("/api/health/details")
            assert r_det.status_code == 401
    finally:
        main_mod.app.dependency_overrides.pop(get_session, None)
        await engine.dispose()
        get_settings.cache_clear()
        reset_disk_guard_cache()


def test_deploy_units_and_env_prod_example_exist():
    systemd_dir = PROJECT_ROOT / "deploy" / "systemd"
    cleanup_svc = (systemd_dir / "chronicum-media-cleanup.service").read_text(encoding="utf-8")
    cleanup_tmr = (systemd_dir / "chronicum-media-cleanup.timer").read_text(encoding="utf-8")
    watch_svc = (systemd_dir / "chronicum-media-watch.service").read_text(encoding="utf-8")
    watch_tmr = (systemd_dir / "chronicum-media-watch.timer").read_text(encoding="utf-8")
    logrotate_cfg = (PROJECT_ROOT / "deploy" / "logrotate-chronicum-media").read_text(encoding="utf-8")
    env_example = (PROJECT_ROOT / "deploy" / ".env.prod.example").read_text(encoding="utf-8")

    assert "RuntimeDirectory=chronicum-media" in cleanup_svc
    assert "RuntimeDirectory=chronicum-media" in watch_svc
    assert "flock -n /run/chronicum-media/cleanup.lock" in cleanup_svc
    assert "flock -n /run/chronicum-media/cleanup.lock" in watch_svc
    assert "Persistent=true" in cleanup_tmr
    assert "OnUnitActiveSec=10min" in watch_tmr
    assert "/opt/chronicum/data/logs/media-cleanup.log" in logrotate_cfg
    for key in (
        "MEDIA_RETENTION_DAYS=30",
        "MEDIA_CLEANUP_DRY_RUN=true",
        "MEDIA_CLEANUP_LOG_PATH=/opt/chronicum/data/logs/media-cleanup.log",
        "MEDIA_DISK_ALERT_GB=5",
        "MEDIA_DISK_SHORT_WINDOW_GB=3",
        "MEDIA_DISK_HARD_GB=1.5",
        "MEDIA_DISK_RESUME_GB=7",
    ):
        assert key in env_example


def test_log_rotation_respects_size_cap(tmp_path):
    from app.services.media_retention import _rotate_log_if_needed

    lp = tmp_path / "media-cleanup.log"
    lp.write_bytes(b"x" * 200)
    _rotate_log_if_needed(lp, max_bytes=100, backups=2)
    assert not lp.exists()
    assert (tmp_path / "media-cleanup.log.1").read_bytes() == b"x" * 200
    lp.write_bytes(b"y" * 200)
    _rotate_log_if_needed(lp, max_bytes=100, backups=2)
    assert (tmp_path / "media-cleanup.log.1").read_bytes() == b"y" * 200
    assert (tmp_path / "media-cleanup.log.2").read_bytes() == b"x" * 200


@pytest.mark.asyncio
async def test_health_ai_ready_counts_key_pool_and_fails_closed(monkeypatch):
    from app import main as main_mod
    from app.services import key_pool

    class _S:
        ai_ready = False

    async def _pool_yes(_session):
        return True

    async def _pool_error(_session):
        raise RuntimeError("db locked")

    monkeypatch.setattr(key_pool, "any_provider_ready", _pool_yes)
    assert await main_mod._ai_ready_including_pool(_S(), object()) is True

    monkeypatch.setattr(key_pool, "any_provider_ready", _pool_error)
    assert await main_mod._ai_ready_including_pool(_S(), object()) is False
