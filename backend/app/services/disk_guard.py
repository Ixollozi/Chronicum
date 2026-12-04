"""Shared disk-space guard for both the backend API and the media retention CLI."""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import app.config as _app_config
from app.config import (
    Settings,
    resolve_media_cleanup_log_path,
    resolve_media_disk_path,
)

_BYTES_PER_GB = float(1024**3)
_URL_MEDIA_TYPES = frozenset({"youtube", "instagram", "tiktok"})
_HEAVY_UPLOAD_TYPES = frozenset({"video", "voice", "image"})
_SMALL_DOC_BYTES = 5 * 1024 * 1024
_ALERT_LEVELS = frozenset({"alert", "short_window", "critical"})

_STATUS_CACHE: tuple[tuple[Any, ...], float, "DiskStatus"] | None = None


class DiskGuardError(RuntimeError):
    """Raised when low disk space pauses new media downloads or uploads."""

    def __init__(self, message: str, *, level: str = "alert", free_gb: float = 0.0, status_code: int = 503):
        super().__init__(message)
        self.message = message
        self.level = level
        self.free_gb = free_gb
        self.status_code = status_code


@dataclass(frozen=True)
class DiskStatus:
    level: str  # ok | alert | short_window | critical
    free_bytes: int
    total_bytes: int
    free_gb: float
    alert_gb: float
    short_window_gb: float
    hard_gb: float
    resume_gb: float
    path: str

    @property
    def disk_ok(self) -> bool:
        return self.level == "ok"

    @property
    def media_ingest(self) -> str:
        return "ok" if self.disk_ok else "paused"


def _cfg(settings: Settings | None) -> Settings:
    return settings if settings is not None else _app_config.get_settings()


def disk_state_path(settings: Settings | None = None) -> Path:
    cfg = _cfg(settings)
    return resolve_media_cleanup_log_path(cfg).parent / "media-disk-state.json"


def read_disk_state(settings: Settings | None = None) -> dict[str, Any]:
    p = disk_state_path(settings)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_disk_state(state: dict[str, Any], settings: Settings | None = None) -> None:
    p = disk_state_path(settings)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    tmp.replace(p)


def get_disk_usage(settings: Settings | None = None) -> tuple[int, int, float, Path]:
    cfg = _cfg(settings)
    path = resolve_media_disk_path(cfg)
    usage = shutil.disk_usage(str(path))
    free_bytes = int(usage.free)
    total_bytes = int(usage.total)
    free_gb = round(free_bytes / _BYTES_PER_GB, 3)
    return free_bytes, total_bytes, free_gb, path


def evaluate_disk_status(
    settings: Settings | None = None,
    *,
    prev_level: str | None = None,
) -> DiskStatus:
    cfg = _cfg(settings)
    free_bytes, total_bytes, free_gb, path = get_disk_usage(cfg)
    alert_gb = float(getattr(cfg, "media_disk_alert_gb", 5.0) or 0.0)
    short_gb = float(getattr(cfg, "media_disk_short_window_gb", 3.0) or 0.0)
    hard_gb = float(getattr(cfg, "media_disk_hard_gb", 1.5) or 0.0)
    resume_gb = max(alert_gb, float(getattr(cfg, "media_disk_resume_gb", 7.0) or 0.0))

    if alert_gb <= 0:
        level = "ok"
    elif hard_gb > 0 and free_gb < hard_gb:
        level = "critical"
    elif short_gb > 0 and free_gb < short_gb:
        level = "short_window"
    elif free_gb < alert_gb:
        level = "alert"
    elif prev_level in _ALERT_LEVELS and free_gb < resume_gb:
        level = "alert"
    else:
        level = "ok"

    return DiskStatus(
        level=level,
        free_bytes=free_bytes,
        total_bytes=total_bytes,
        free_gb=free_gb,
        alert_gb=alert_gb,
        short_window_gb=short_gb,
        hard_gb=hard_gb,
        resume_gb=resume_gb,
        path=str(path),
    )


def reset_disk_guard_cache() -> None:
    global _STATUS_CACHE
    _STATUS_CACHE = None


def get_cached_disk_status(
    settings: Settings | None = None,
    *,
    ttl_sec: float = 30.0,
) -> DiskStatus:
    global _STATUS_CACHE
    cfg = _cfg(settings)
    key = (
        str(resolve_media_disk_path(cfg)),
        float(getattr(cfg, "media_disk_alert_gb", 5.0) or 0.0),
        float(getattr(cfg, "media_disk_short_window_gb", 3.0) or 0.0),
        float(getattr(cfg, "media_disk_hard_gb", 1.5) or 0.0),
        float(getattr(cfg, "media_disk_resume_gb", 7.0) or 0.0),
        str(resolve_media_cleanup_log_path(cfg)),
    )
    now = time.monotonic()
    if _STATUS_CACHE is not None and _STATUS_CACHE[0] == key and (now - _STATUS_CACHE[1]) < ttl_sec:
        return _STATUS_CACHE[2]
    prev_state = read_disk_state(cfg)
    prev_level = str(prev_state.get("level") or "") or None
    st = evaluate_disk_status(cfg, prev_level=prev_level)
    _STATUS_CACHE = (key, now, st)
    return st


def assert_media_ingest_allowed(
    settings: Settings | None = None,
    *,
    source_type: str | None = None,
    is_upload: bool = False,
    file_size_bytes: int = 0,
) -> DiskStatus:
    cfg = _cfg(settings)
    st = get_cached_disk_status(cfg)
    if st.disk_ok:
        return st

    st_type = (source_type or "").strip().lower()
    if st.level == "critical":
        if st_type in _URL_MEDIA_TYPES or is_upload:
            raise DiskGuardError(
                "Критически мало места на диске, загрузка медиа остановлена. Обратитесь к администратору.",
                level=st.level,
                free_gb=st.free_gb,
            )
        return st

    if st_type in _URL_MEDIA_TYPES:
        raise DiskGuardError(
            "Диск почти заполнен, загрузка медиа временно приостановлена. Попробуйте позже.",
            level=st.level,
            free_gb=st.free_gb,
        )

    if is_upload and (st_type in _HEAVY_UPLOAD_TYPES or file_size_bytes >= _SMALL_DOC_BYTES):
        raise DiskGuardError(
            "Диск почти заполнен, загрузка медиафайлов временно приостановлена. Попробуйте позже.",
            level=st.level,
            free_gb=st.free_gb,
        )

    return st
