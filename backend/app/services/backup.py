"""Online-safe SQLite auto-backup with retention rotation."""

from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from app.config import PROJECT_ROOT, Settings, get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

DEFAULT_BACKUP_KEEP = 14
DEFAULT_BACKUP_INTERVAL_SEC = 6 * 3600.0
DEFAULT_BACKUP_PREFIX = "chronicum_auto_"


def resolve_sqlite_db_path(database_url: str) -> Path | None:
    """Return filesystem Path for a file-backed SQLite URL, or None for :memory:/non-SQLite."""
    url = (database_url or "").strip()
    if not url.startswith("sqlite") or ":///" not in url:
        return None
    raw = url.split(":///", 1)[1].split("?", 1)[0]
    if not raw or raw == ":memory:":
        return None
    path = Path(raw)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _latest_backup_mtime(backup_dir: Path, prefix: str) -> float | None:
    latest: float | None = None
    for p in backup_dir.glob(f"{prefix}*.db"):
        try:
            mt = p.stat().st_mtime
        except OSError:
            continue
        if latest is None or mt > latest:
            latest = mt
    return latest


def _rotate_backups(backup_dir: Path, prefix: str, keep: int) -> int:
    if keep < 1:
        return 0
    files = []
    for p in backup_dir.glob(f"{prefix}*.db"):
        try:
            files.append((p.stat().st_mtime, p.name, p))
        except OSError:
            continue
    files.sort(key=lambda item: (item[0], item[1]), reverse=True)
    removed = 0
    for _, _, old in files[keep:]:
        try:
            old.unlink()
            removed += 1
        except OSError as exc:
            log.warning("sqlite_backup_rotate_failed", path=str(old), error=str(exc)[:160])
    return removed


def backup_sqlite_db(
    db_path: Path,
    backup_dir: Path | None = None,
    *,
    keep: int = DEFAULT_BACKUP_KEEP,
    min_interval_sec: float = DEFAULT_BACKUP_INTERVAL_SEC,
    force: bool = False,
    prefix: str = DEFAULT_BACKUP_PREFIX,
) -> Path | None:
    """
    Create a consistent online backup of SQLite `db_path` (safe under WAL mode).
    Skips creation when `not force` and a backup newer than `min_interval_sec` exists.
    """
    if not db_path.exists() or not db_path.is_file():
        return None

    dest_dir = backup_dir or (PROJECT_ROOT / "backups")
    dest_dir.mkdir(parents=True, exist_ok=True)

    if not force and min_interval_sec > 0:
        latest = _latest_backup_mtime(dest_dir, prefix)
        if latest is not None and (time.time() - latest) < min_interval_sec:
            return None

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")[:-3]
    final_path = dest_dir / f"{prefix}{stamp}.db"
    tmp_path = dest_dir / f".{prefix}{stamp}.tmp"

    try:
        src_conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            dst_conn = sqlite3.connect(str(tmp_path), timeout=30.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
        finally:
            src_conn.close()
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    _rotate_backups(dest_dir, prefix, keep)
    log.info("sqlite_backup_created", path=str(final_path), size_bytes=final_path.stat().st_size)
    return final_path


async def run_auto_backup_once(
    settings: Settings | None = None,
    *,
    backup_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
    min_interval_sec: float = DEFAULT_BACKUP_INTERVAL_SEC,
    force: bool = False,
) -> Path | None:
    cfg = settings or get_settings()
    if not cfg.is_sqlite:
        return None
    db_path = resolve_sqlite_db_path(cfg.database_url)
    if db_path is None:
        return None
    return await asyncio.to_thread(
        backup_sqlite_db,
        db_path,
        backup_dir,
        keep=keep,
        min_interval_sec=min_interval_sec,
        force=force,
    )


def start_auto_backup_task(
    settings: Settings | None = None,
    *,
    interval_sec: float = DEFAULT_BACKUP_INTERVAL_SEC,
    backup_dir: Path | None = None,
) -> asyncio.Task | None:
    cfg = settings or get_settings()
    if not cfg.is_sqlite or resolve_sqlite_db_path(cfg.database_url) is None:
        return None

    async def _loop() -> None:
        while True:
            try:
                await run_auto_backup_once(
                    cfg,
                    backup_dir=backup_dir,
                    min_interval_sec=interval_sec,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("sqlite_auto_backup_failed", error=str(exc)[:300])
            await asyncio.sleep(max(60.0, interval_sec))

    return asyncio.create_task(_loop(), name="chronicum-sqlite-auto-backup")
