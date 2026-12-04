"""Scheduled & emergency media retention, disk watch, and DB-storage reconciliation."""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from app.config import (
    Settings,
    get_settings,
    resolve_media_cleanup_log_path,
    resolve_storage_root,
)
from app.logging_setup import get_logger
from app.services.backup import resolve_sqlite_db_path
from app.services.disk_guard import (
    DiskStatus,
    evaluate_disk_status,
    read_disk_state,
    reset_disk_guard_cache,
    write_disk_state,
)

log = get_logger(__name__)

_ISOLATED_DOWNLOAD_BUCKETS = frozenset({"youtube", "instagram", "tiktok", "media"})
_URL_MEDIA_SOURCE_TYPES = frozenset({"youtube", "instagram", "tiktok"})
_UPLOAD_SOURCE_TYPES = frozenset({"image", "pdf", "voice", "video", "note"})
_ELIGIBLE_STATUSES = frozenset({"done", "failed"})
_PARTIAL_SUFFIXES = (".part", ".ytdl")
_WINDOWS_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_BYTES_PER_GB = float(1024**3)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_utc(dt: datetime | None = None) -> str:
    val = dt or _utc_now()
    if val.tzinfo is None:
        val = val.replace(tzinfo=timezone.utc)
    return val.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return None


def _is_uuid(value: str) -> bool:
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _has_symlink_component(path: Path, root: Path) -> bool:
    """Return True if path or any intermediate component up to root is a symlink."""
    cur = path
    while True:
        try:
            if cur.is_symlink():
                return True
        except OSError:
            return True
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    return False


def resolve_inside_storage(raw_path: str | None, root: Path) -> tuple[Path | None, str | None]:
    """Resolve candidate path strictly inside `root`. Returns (resolved, skip_reason)."""
    raw = (raw_path or "").strip()
    if not raw or raw in {".", "./", ".."}:
        return None, "outside_root"
    if _WINDOWS_ABS_RE.match(raw) and os.name != "nt":
        return None, "outside_root"
    if "\\" in raw and os.name != "nt":
        return None, "outside_root"

    cand = Path(raw)
    if not cand.is_absolute():
        cand = root / cand

    # Check lexical symlink before resolving targets
    if _has_symlink_component(cand, root):
        return None, "symlink"

    try:
        resolved = cand.resolve()
    except OSError:
        return None, "outside_root"

    if resolved == root:
        return None, "outside_root"

    try:
        resolved.relative_to(root)
    except ValueError:
        return None, "outside_root"

    if _has_symlink_component(resolved, root):
        return None, "symlink"

    return resolved, None


def _rel_pos(path: Path, root: Path) -> str:
    return path.resolve().relative_to(root).as_posix()


def _dir_size(path: Path) -> int:
    total = 0
    if not path.exists() or path.is_symlink():
        return 0
    if path.is_file():
        try:
            return int(path.stat().st_size)
        except OSError:
            return 0
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        total += int(entry.stat(follow_symlinks=False).st_size)
                    elif entry.is_dir(follow_symlinks=False):
                        total += _dir_size(Path(entry.path))
                except OSError:
                    continue
    except OSError:
        return total
    return total


def _file_or_dir_size(path: Path) -> int:
    try:
        if path.is_symlink():
            return 0
        if path.is_file():
            return int(path.stat().st_size)
        if path.is_dir():
            return _dir_size(path)
    except OSError:
        return 0
    return 0


def _delete_target(path: Path, root: Path) -> tuple[int, int]:
    """Delete an already-validated file or dir strictly inside `root`. Returns (files, bytes)."""
    resolved = path.resolve()
    if resolved == root:
        raise ValueError("Refusing to delete storage root")
    resolved.relative_to(root)
    if _has_symlink_component(resolved, root):
        raise ValueError("Refusing to delete symlink")

    if resolved.is_file():
        sz = _file_or_dir_size(resolved)
        resolved.unlink(missing_ok=True)
        return 1, sz

    if resolved.is_dir():
        files = 0
        sz = 0
        for cur_root, dirs, fnames in os.walk(resolved, topdown=False, followlinks=False):
            cur_p = Path(cur_root)
            for fname in fnames:
                fp = cur_p / fname
                if fp.is_symlink():
                    continue
                try:
                    sz += int(fp.stat().st_size)
                    fp.unlink(missing_ok=True)
                    files += 1
                except OSError:
                    pass
            for dname in dirs:
                dp = cur_p / dname
                if dp.is_symlink():
                    continue
                try:
                    dp.rmdir()
                except OSError:
                    pass
        try:
            resolved.rmdir()
        except OSError:
            pass
        return files, sz

    return 0, 0


def _is_isolated_bucket_dir(dir_path: Path, root: Path) -> bool:
    try:
        rel = dir_path.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return len(rel.parts) == 2 and rel.parts[0] in _ISOLATED_DOWNLOAD_BUCKETS


def _is_material_subdir(dir_path: Path, root: Path) -> bool:
    try:
        rel = dir_path.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return (
        len(rel.parts) == 3
        and rel.parts[0] == "materials"
        and _is_uuid(rel.parts[1])
        and rel.parts[2] in {"moments", "atlas", "slides"}
    )


def _is_flat_root_file(path: Path, root: Path) -> bool:
    try:
        rel = path.resolve().relative_to(root)
    except (OSError, ValueError):
        return False
    return len(rel.parts) == 1


def _open_sqlite(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table,),
    ).fetchone()
    return row is not None


def _ensure_retention_columns(conn: sqlite3.Connection) -> None:
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(materials)").fetchall()}
    if "media_state" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN media_state VARCHAR(20)")
    if "media_purged_at" not in cols:
        conn.execute("ALTER TABLE materials ADD COLUMN media_purged_at DATETIME")
    conn.commit()


def _load_protection_sets(conn: sqlite3.Connection) -> tuple[set[str], set[str], set[str]]:
    correction_ids: set[str] = set()
    client_link_ids: set[str] = set()
    keep_tag_ids: set[str] = set()

    if _table_exists(conn, "corrections"):
        for r in conn.execute("SELECT DISTINCT material_id FROM corrections WHERE material_id IS NOT NULL"):
            correction_ids.add(str(r[0]))
    if _table_exists(conn, "material_client_links"):
        for r in conn.execute("SELECT DISTINCT material_id FROM material_client_links WHERE material_id IS NOT NULL"):
            client_link_ids.add(str(r[0]))
    if _table_exists(conn, "material_tags") and _table_exists(conn, "tags"):
        for r in conn.execute(
            "SELECT DISTINCT mt.material_id FROM material_tags mt "
            "JOIN tags t ON t.id = mt.tag_id "
            "WHERE LOWER(TRIM(t.name)) = 'keep'"
        ):
            keep_tag_ids.add(str(r[0]))
    return correction_ids, client_link_ids, keep_tag_ids


def _has_nonempty_locked_fields(raw: Any) -> bool:
    if raw is None:
        return False
    if isinstance(raw, list):
        return len(raw) > 0
    s = str(raw).strip()
    if not s or s in {"[]", "null", "None"}:
        return False
    try:
        parsed = json.loads(s)
        return isinstance(parsed, list) and len(parsed) > 0
    except Exception:
        return True


def _is_protected_row(
    row: sqlite3.Row,
    *,
    correction_ids: set[str],
    client_link_ids: set[str],
    keep_tag_ids: set[str],
    usefulness_min: int,
) -> bool:
    mid = str(row["id"])
    if _has_nonempty_locked_fields(row["locked_fields"]):
        return True
    if mid in correction_ids or mid in client_link_ids or mid in keep_tag_ids:
        return True
    entry_kind = (row["entry_kind"] or "knowledge").strip().lower()
    if entry_kind != "knowledge":
        return True
    if usefulness_min > 0:
        score = row["usefulness_score"]
        if score is not None and int(score) >= usefulness_min:
            return True
    return False


_LOG_MAX_BYTES = 10 * 1024 * 1024
_LOG_BACKUP_COUNT = 5


def _rotate_log_if_needed(log_path: Path, max_bytes: int = _LOG_MAX_BYTES, backups: int = _LOG_BACKUP_COUNT) -> None:
    try:
        if not log_path.exists() or log_path.stat().st_size < max_bytes:
            return
    except OSError:
        return
    for idx in range(backups, 0, -1):
        src = log_path.with_name(f"{log_path.name}.{idx}")
        dst = log_path.with_name(f"{log_path.name}.{idx + 1}")
        if idx == backups:
            src.unlink(missing_ok=True)
        elif src.exists():
            src.replace(dst)
    try:
        log_path.replace(log_path.with_name(f"{log_path.name}.1"))
    except OSError:
        pass


def _append_jsonl(log_path: Path, events: list[dict[str, Any]]) -> None:
    if not events:
        return
    log_path.parent.mkdir(parents=True, exist_ok=True)
    _rotate_log_if_needed(log_path)
    with log_path.open("a", encoding="utf-8") as fh:
        for ev in events:
            fh.write(json.dumps(ev, ensure_ascii=False, separators=(",", ":")) + "\n")


@dataclass
class RunStats:
    run_id: str
    mode: str
    dry_run: bool
    scanned: int = 0
    eligible: int = 0
    deleted_files: int = 0
    freed_bytes: int = 0
    errors: int = 0
    skipped: dict[str, int] = field(default_factory=dict)
    events: list[dict[str, Any]] = field(default_factory=list)

    def inc_skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def _companion_derived_paths(main_file: Path) -> list[Path]:
    stem = main_file.with_suffix("")
    return [
        main_file.with_suffix(".mp3"),
        Path(str(stem) + "_preview.mp3"),
        Path(str(stem) + "_frames"),
        Path(str(stem) + "_preview_frames"),
        Path(str(stem) + "_atlas"),
    ]


def _stage1_targets(main_file: Path, root: Path) -> list[Path]:
    """Files to delete in Stage 1 (video original + partial yt-dlp tails, preserving .mp3/frames)."""
    targets: list[Path] = []
    if main_file.exists() and not main_file.is_symlink():
        targets.append(main_file)
    parent = main_file.parent
    if _is_isolated_bucket_dir(parent, root) and parent.is_dir():
        try:
            with os.scandir(parent) as it:
                for entry in it:
                    if entry.is_symlink():
                        continue
                    p = Path(entry.path)
                    if entry.is_file(follow_symlinks=False) and p.name.endswith(_PARTIAL_SUFFIXES):
                        if p != main_file:
                            targets.append(p)
        except OSError:
            pass
    return targets


def _cleanup_empty_isolated_dir(dir_path: Path, root: Path, *, dry_run: bool) -> None:
    if dry_run or not _is_isolated_bucket_dir(dir_path, root) or not dir_path.is_dir():
        return
    try:
        if not any(os.scandir(dir_path)):
            dir_path.rmdir()
    except OSError:
        pass


def _parse_emergency_steps(settings: Settings) -> list[int]:
    raw = str(getattr(settings, "media_emergency_steps_days", "14,7,3,1") or "14,7,3,1")
    steps: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            v = int(part)
            if v >= 0:
                steps.append(v)
        except ValueError:
            continue
    return steps or [14, 7, 3, 1]


def _run_orphan_sweep(
    conn: sqlite3.Connection,
    root: Path,
    stats: RunStats,
    *,
    orphan_days: int,
    dry_run: bool,
    now_ts: float,
    reason: str = "orphan",
) -> None:
    referenced_dirs: set[Path] = set()
    material_ids: set[str] = set()
    for r in conn.execute("SELECT id, file_path FROM materials"):
        material_ids.add(str(r["id"]))
        fp_raw = r["file_path"]
        if fp_raw:
            resolved, skip_r = resolve_inside_storage(fp_raw, root)
            if resolved is not None and skip_r is None:
                referenced_dirs.add(resolved.parent)

    min_age_s = max(0, orphan_days) * 86400.0
    ts_str = _iso_utc()

    for bucket in sorted(_ISOLATED_DOWNLOAD_BUCKETS):
        bdir = root / bucket
        if not bdir.is_dir() or bdir.is_symlink():
            continue
        try:
            with os.scandir(bdir) as it:
                for entry in it:
                    p = Path(entry.path)
                    if entry.is_symlink():
                        stats.inc_skip("symlink")
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    resolved = p.resolve()
                    if resolved in referenced_dirs:
                        continue
                    try:
                        age_s = now_ts - resolved.stat().st_ctime
                    except OSError:
                        continue
                    if age_s < min_age_s:
                        stats.inc_skip("too_young")
                        continue
                    sz = _file_or_dir_size(resolved)
                    if dry_run:
                        files_cnt = sum(
                            1 for _, _, fs in os.walk(resolved, followlinks=False) for _f in fs
                        ) or 1
                    else:
                        files_cnt, sz = _delete_target(resolved, root)
                    stats.eligible += 1
                    stats.deleted_files += files_cnt
                    stats.freed_bytes += sz
                    stats.events.append(
                        {
                            "ts": ts_str,
                            "run_id": stats.run_id,
                            "mode": stats.mode,
                            "event": "delete",
                            "dry_run": dry_run,
                            "material_id": None,
                            "source_type": bucket,
                            "class": "orphan",
                            "path": _rel_pos(resolved, root),
                            "bytes": sz,
                            "reason": reason,
                            "age_days": round(age_s / 86400.0, 2),
                        }
                    )
        except OSError:
            continue

    mat_root = root / "materials"
    if mat_root.is_dir() and not mat_root.is_symlink():
        try:
            with os.scandir(mat_root) as it:
                for entry in it:
                    p = Path(entry.path)
                    if entry.is_symlink():
                        stats.inc_skip("symlink")
                        continue
                    if not entry.is_dir(follow_symlinks=False):
                        continue
                    if not _is_uuid(entry.name) or entry.name in material_ids:
                        continue
                    resolved = p.resolve()
                    try:
                        age_s = now_ts - resolved.stat().st_ctime
                    except OSError:
                        continue
                    if age_s < min_age_s:
                        stats.inc_skip("too_young")
                        continue
                    sz = _file_or_dir_size(resolved)
                    if dry_run:
                        files_cnt = sum(
                            1 for _, _, fs in os.walk(resolved, followlinks=False) for _f in fs
                        ) or 1
                    else:
                        files_cnt, sz = _delete_target(resolved, root)
                    stats.eligible += 1
                    stats.deleted_files += files_cnt
                    stats.freed_bytes += sz
                    stats.events.append(
                        {
                            "ts": ts_str,
                            "run_id": stats.run_id,
                            "mode": stats.mode,
                            "event": "delete",
                            "dry_run": dry_run,
                            "material_id": None,
                            "source_type": "materials",
                            "class": "orphan",
                            "path": _rel_pos(resolved, root),
                            "bytes": sz,
                            "reason": reason,
                            "age_days": round(age_s / 86400.0, 2),
                        }
                    )
        except OSError:
            pass


def _run_tts_cache_cleanup(root: Path, stats: RunStats, *, dry_run: bool) -> None:
    tts_dir = root / "tts_cache"
    if not tts_dir.is_dir() or tts_dir.is_symlink():
        return
    sz = _dir_size(tts_dir)
    if sz <= 0:
        return
    if dry_run:
        files_cnt = sum(1 for _, _, fs in os.walk(tts_dir, followlinks=False) for _f in fs)
    else:
        files_cnt = 0
        for entry in list(tts_dir.iterdir()):
            if entry.is_symlink():
                continue
            fc, _ = _delete_target(entry, root)
            files_cnt += fc
    if files_cnt > 0:
        stats.eligible += 1
        stats.deleted_files += files_cnt
        stats.freed_bytes += sz
        stats.events.append(
            {
                "ts": _iso_utc(),
                "run_id": stats.run_id,
                "mode": stats.mode,
                "event": "delete",
                "dry_run": dry_run,
                "material_id": None,
                "source_type": "tts_cache",
                "class": "tts",
                "path": "tts_cache",
                "bytes": sz,
                "reason": "emergency_tts",
                "age_days": 0.0,
            }
        )


def _execute_stage(
    conn: sqlite3.Connection,
    settings: Settings,
    root: Path,
    stats: RunStats,
    *,
    stage: int,  # 1=video, 2=derived, 3=moments/slides
    age_days_threshold: int,
    reason: str,
    dry_run: bool,
    max_items: int,
    now_dt: datetime,
    now_ts: float,
) -> int:
    """Process one retention stage across eligible materials. Returns count of handled items."""
    correction_ids, client_link_ids, keep_tag_ids = _load_protection_sets(conn)
    usefulness_min = int(getattr(settings, "media_protect_usefulness_min", 0) or 0)
    min_age_hours = max(0, int(getattr(settings, "media_retention_min_age_hours", 24) or 0))
    ts_str = _iso_utc(now_dt)
    handled = 0

    rows = conn.execute(
        """
        SELECT id, source_type, entry_kind, source_url, processing_status,
               file_path, locked_fields, usefulness_score,
               created_at, updated_at, media_state
        FROM materials
        ORDER BY COALESCE(updated_at, created_at) ASC
        """
    ).fetchall()

    for row in rows:
        if max_items > 0 and handled >= max_items:
            break
        stats.scanned += 1
        mid = str(row["id"])
        stype = (row["source_type"] or "").strip().lower()
        status = (row["processing_status"] or "").strip().lower()
        mstate = row["media_state"]

        if stype in _UPLOAD_SOURCE_TYPES:
            stats.inc_skip("upload")
            continue

        if stype not in _URL_MEDIA_SOURCE_TYPES:
            stats.inc_skip("upload")
            continue

        if not (row["source_url"] or "").strip():
            stats.inc_skip("no_source_url")
            continue

        if status not in _ELIGIBLE_STATUSES:
            stats.inc_skip("status")
            continue

        if _is_protected_row(
            row,
            correction_ids=correction_ids,
            client_link_ids=client_link_ids,
            keep_tag_ids=keep_tag_ids,
            usefulness_min=usefulness_min,
        ):
            stats.inc_skip("protected")
            continue

        if stage == 1 and mstate in {"video_purged", "derived_purged", "all_purged", "absent"}:
            continue
        if stage == 2 and mstate in {"derived_purged", "all_purged", "absent"}:
            continue
        if stage == 3 and mstate in {"all_purged", "absent"}:
            continue

        activity_dt = _parse_dt(row["updated_at"]) or _parse_dt(row["created_at"])
        if activity_dt is None:
            stats.inc_skip("too_young")
            continue
        age_days = (now_dt - activity_dt).total_seconds() / 86400.0
        if age_days < float(age_days_threshold):
            stats.inc_skip("too_young")
            continue

        fp_raw = (row["file_path"] or "").strip()
        if not fp_raw and stage in {1, 2}:
            stats.inc_skip("missing")
            continue

        targets: list[tuple[Path, str]] = []
        main_resolved: Path | None = None
        if fp_raw:
            main_resolved, skip_reason = resolve_inside_storage(fp_raw, root)
            if skip_reason is not None:
                stats.inc_skip(skip_reason)
                stats.events.append(
                    {
                        "ts": ts_str,
                        "run_id": stats.run_id,
                        "mode": stats.mode,
                        "event": "skip",
                        "dry_run": dry_run,
                        "material_id": mid,
                        "source_type": stype,
                        "reason": skip_reason,
                    }
                )
                continue
            assert main_resolved is not None
            if _is_flat_root_file(main_resolved, root):
                stats.inc_skip("upload")
                continue

        if stage == 1:
            assert main_resolved is not None
            if not main_resolved.exists():
                stats.inc_skip("missing")
                continue
            try:
                ctime_age_h = (now_ts - main_resolved.stat().st_ctime) / 3600.0
            except OSError:
                stats.inc_skip("missing")
                continue
            if ctime_age_h < float(min_age_hours):
                stats.inc_skip("too_young")
                continue
            for tp in _stage1_targets(main_resolved, root):
                targets.append((tp, "video"))
            next_state = "video_purged"
        elif stage == 2:
            assert main_resolved is not None
            for cp in _companion_derived_paths(main_resolved):
                c_res, c_skip = resolve_inside_storage(str(cp), root)
                if c_skip is not None or c_res is None or not c_res.exists():
                    continue
                try:
                    if (now_ts - c_res.stat().st_ctime) / 3600.0 < float(min_age_hours):
                        continue
                except OSError:
                    continue
                cls = "audio" if c_res.suffix == ".mp3" else ("atlas" if "atlas" in c_res.name else "frames")
                targets.append((c_res, cls))
            if _is_isolated_bucket_dir(main_resolved.parent, root) and main_resolved.parent.is_dir():
                for entry in list(main_resolved.parent.iterdir()):
                    if entry.is_symlink():
                        continue
                    e_res, e_skip = resolve_inside_storage(str(entry), root)
                    if e_skip is None and e_res is not None and e_res.exists():
                        if e_res not in {t[0] for t in targets}:
                            cls = "audio" if e_res.suffix == ".mp3" else "frames"
                            targets.append((e_res, cls))
            next_state = "derived_purged"
        else:
            for sub in ("slides", "moments", "atlas"):
                sp = root / "materials" / mid / sub
                s_res, s_skip = resolve_inside_storage(str(sp), root)
                if s_skip is not None or s_res is None or not s_res.exists():
                    continue
                if not _is_material_subdir(s_res, root):
                    continue
                cls = "slides" if sub == "slides" else ("moments" if sub == "moments" else "atlas")
                targets.append((s_res, cls))
            next_state = "all_purged"

        if not targets:
            continue

        stats.eligible += 1
        handled += 1
        item_freed = 0
        item_files = 0
        for tp, cls_name in targets:
            try:
                sz = _file_or_dir_size(tp)
                if dry_run:
                    fc = 1 if tp.is_file() else (sum(1 for _, _, fs in os.walk(tp, followlinks=False) for _f in fs) or 1)
                else:
                    fc, sz = _delete_target(tp, root)
                item_freed += sz
                item_files += fc
                stats.deleted_files += fc
                stats.freed_bytes += sz
                stats.events.append(
                    {
                        "ts": ts_str,
                        "run_id": stats.run_id,
                        "mode": stats.mode,
                        "event": "delete",
                        "dry_run": dry_run,
                        "material_id": mid,
                        "source_type": stype,
                        "class": cls_name,
                        "path": _rel_pos(tp, root),
                        "bytes": sz,
                        "reason": reason,
                        "age_days": round(age_days, 2),
                    }
                )
            except Exception as exc:
                stats.errors += 1
                stats.events.append(
                    {
                        "ts": ts_str,
                        "run_id": stats.run_id,
                        "mode": stats.mode,
                        "event": "error",
                        "dry_run": dry_run,
                        "material_id": mid,
                        "error": str(exc)[:160],
                    }
                )

        if main_resolved is not None:
            _cleanup_empty_isolated_dir(main_resolved.parent, root, dry_run=dry_run)
        if stage == 3 and not dry_run:
            mat_dir = root / "materials" / mid
            try:
                if mat_dir.is_dir() and not any(os.scandir(mat_dir)):
                    mat_dir.rmdir()
            except OSError:
                pass

        if not dry_run and item_files > 0:
            conn.execute(
                "UPDATE materials SET media_state = ?, media_purged_at = ? WHERE id = ?",
                (next_state, ts_str, mid),
            )
            conn.commit()

    return handled


def run_cleanup(
    settings: Settings | None = None,
    *,
    dry_run: bool | None = None,
    max_items: int | None = None,
    mode: str = "scheduled",
) -> dict[str, Any]:
    cfg = settings or get_settings()
    eff_dry = bool(cfg.media_cleanup_dry_run) if dry_run is None else bool(dry_run)
    eff_max = int(cfg.media_cleanup_max_items) if max_items is None else int(max_items)
    retention_days = int(getattr(cfg, "media_retention_days", 30) or 0)
    derived_days = max(retention_days, int(getattr(cfg, "media_derived_retention_days", 90) or 90))
    log_path = resolve_media_cleanup_log_path(cfg)
    root = resolve_storage_root(cfg)
    db_path = resolve_sqlite_db_path(cfg.database_url)
    run_id = uuid4().hex[:12]

    if retention_days <= 0:
        summary = {
            "ts": _iso_utc(),
            "run_id": run_id,
            "mode": mode,
            "event": "summary",
            "disabled": True,
            "dry_run": eff_dry,
            "scanned": 0,
            "eligible": 0,
            "deleted_files": 0,
            "freed_bytes": 0,
            "skipped": {},
            "errors": 0,
        }
        _append_jsonl(log_path, [summary])
        return summary

    if db_path is None or not db_path.exists():
        raise FileNotFoundError(f"SQLite DB not found: {db_path}")

    root.mkdir(parents=True, exist_ok=True)
    disk_before = evaluate_disk_status(cfg)
    t0 = time.monotonic()
    now_dt = _utc_now()
    now_ts = time.time()
    stats = RunStats(run_id=run_id, mode=mode, dry_run=eff_dry)

    conn = _open_sqlite(db_path)
    try:
        _ensure_retention_columns(conn)
        handled = _execute_stage(
            conn,
            cfg,
            root,
            stats,
            stage=1,
            age_days_threshold=retention_days,
            reason="age",
            dry_run=eff_dry,
            max_items=eff_max,
            now_dt=now_dt,
            now_ts=now_ts,
        )
        rem = (eff_max - handled) if eff_max > 0 else 0
        if eff_max <= 0 or rem > 0:
            _execute_stage(
                conn,
                cfg,
                root,
                stats,
                stage=2,
                age_days_threshold=derived_days,
                reason="derived_age",
                dry_run=eff_dry,
                max_items=rem if eff_max > 0 else 0,
                now_dt=now_dt,
                now_ts=now_ts,
            )
        if bool(getattr(cfg, "media_orphan_sweep", False)):
            _run_orphan_sweep(
                conn,
                root,
                stats,
                orphan_days=int(getattr(cfg, "media_orphan_days", 7) or 7),
                dry_run=eff_dry,
                now_ts=now_ts,
            )
    finally:
        conn.close()

    disk_after = evaluate_disk_status(cfg)
    summary = {
        "ts": _iso_utc(),
        "run_id": stats.run_id,
        "mode": stats.mode,
        "event": "summary",
        "dry_run": eff_dry,
        "scanned": stats.scanned,
        "eligible": stats.eligible,
        "deleted_files": stats.deleted_files,
        "freed_bytes": stats.freed_bytes,
        "skipped": stats.skipped,
        "errors": stats.errors,
        "free_gb_before": disk_before.free_gb,
        "free_gb_after": disk_after.free_gb,
        "duration_s": round(time.monotonic() - t0, 3),
    }
    stats.events.append(summary)
    _append_jsonl(log_path, stats.events)
    log.info("media_cleanup_summary", **{k: v for k, v in summary.items() if k != "event"})
    return summary


def _send_telegram_alert(settings: Settings, text: str) -> bool:
    mode = (getattr(settings, "media_alert_telegram", "auto") or "auto").strip().lower()
    if mode == "off":
        return False
    token = (getattr(settings, "telegram_bot_token", "") or "").strip()
    owner_id = int(getattr(settings, "telegram_owner_id", 0) or 0)
    if not token or token in {"replace_me", "changeme", "xxx"} or owner_id <= 0:
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    body = json.dumps({"chat_id": owner_id, "text": text}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log.warning("media_alert_telegram_failed", error=str(exc)[:140])
        return False


def run_watch(
    settings: Settings | None = None,
    *,
    dry_run: bool | None = None,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    eff_dry = bool(cfg.media_cleanup_dry_run) if dry_run is None else bool(dry_run)
    log_path = resolve_media_cleanup_log_path(cfg)
    root = resolve_storage_root(cfg)
    db_path = resolve_sqlite_db_path(cfg.database_url)
    run_id = uuid4().hex[:12]

    prev_state = read_disk_state(cfg)
    prev_level = str(prev_state.get("level") or "ok")
    disk_before = evaluate_disk_status(cfg, prev_level=prev_level)
    now_dt = _utc_now()
    now_ts = time.time()
    t0 = time.monotonic()

    stats = RunStats(run_id=run_id, mode="emergency", dry_run=eff_dry)
    emitted_events: list[dict[str, Any]] = []

    if disk_before.level != "ok":
        emitted_events.append(
            {
                "ts": _iso_utc(now_dt),
                "run_id": run_id,
                "mode": "emergency",
                "event": "disk_alert",
                "level": disk_before.level,
                "free_gb": disk_before.free_gb,
                "alert_gb": disk_before.alert_gb,
                "short_window_gb": disk_before.short_window_gb,
                "hard_gb": disk_before.hard_gb,
                "dry_run": eff_dry,
            }
        )
        if disk_before.level == "critical":
            log.error("media_disk_critical", free_gb=disk_before.free_gb, hard_gb=disk_before.hard_gb)
        else:
            log.warning("media_disk_alert", level=disk_before.level, free_gb=disk_before.free_gb)

        root.mkdir(parents=True, exist_ok=True)
        _run_tts_cache_cleanup(root, stats, dry_run=eff_dry)

        if db_path is not None and db_path.exists():
            conn = _open_sqlite(db_path)
            try:
                _ensure_retention_columns(conn)
                _run_orphan_sweep(
                    conn,
                    root,
                    stats,
                    orphan_days=int(getattr(cfg, "media_orphan_days", 7) or 7),
                    dry_run=eff_dry,
                    now_ts=now_ts,
                    reason="emergency_orphan",
                )
                steps = _parse_emergency_steps(cfg)
                if disk_before.level == "short_window":
                    steps_to_run = steps[:2]
                elif disk_before.level == "critical":
                    steps_to_run = steps
                else:
                    steps_to_run = []

                for step_d in steps_to_run:
                    cur_disk = evaluate_disk_status(cfg, prev_level=disk_before.level)
                    if not eff_dry and cur_disk.free_gb >= cur_disk.resume_gb:
                        break
                    _execute_stage(
                        conn,
                        cfg,
                        root,
                        stats,
                        stage=1,
                        age_days_threshold=step_d,
                        reason=f"emergency_step_{step_d}d",
                        dry_run=eff_dry,
                        max_items=int(getattr(cfg, "media_cleanup_max_items", 500) or 500),
                        now_dt=now_dt,
                        now_ts=now_ts,
                    )

                if disk_before.level == "critical":
                    cur_disk = evaluate_disk_status(cfg, prev_level="critical")
                    if eff_dry or cur_disk.free_gb < cur_disk.resume_gb:
                        _execute_stage(
                            conn,
                            cfg,
                            root,
                            stats,
                            stage=2,
                            age_days_threshold=1,
                            reason="emergency_derived",
                            dry_run=eff_dry,
                            max_items=int(getattr(cfg, "media_cleanup_max_items", 500) or 500),
                            now_dt=now_dt,
                            now_ts=now_ts,
                        )
                    cur_disk = evaluate_disk_status(cfg, prev_level="critical")
                    if eff_dry or cur_disk.free_gb < cur_disk.resume_gb:
                        _execute_stage(
                            conn,
                            cfg,
                            root,
                            stats,
                            stage=3,
                            age_days_threshold=1,
                            reason="emergency_moments_slides",
                            dry_run=eff_dry,
                            max_items=int(getattr(cfg, "media_cleanup_max_items", 500) or 500),
                            now_dt=now_dt,
                            now_ts=now_ts,
                        )
            finally:
                conn.close()

    disk_after = evaluate_disk_status(cfg, prev_level=disk_before.level)
    summary: dict[str, Any] = {
        "ts": _iso_utc(),
        "run_id": run_id,
        "mode": "emergency",
        "event": "summary",
        "dry_run": eff_dry,
        "level_before": disk_before.level,
        "level_after": disk_after.level,
        "free_gb_before": disk_before.free_gb,
        "free_gb_after": disk_after.free_gb,
        "scanned": stats.scanned,
        "eligible": stats.eligible,
        "deleted_files": stats.deleted_files,
        "freed_bytes": stats.freed_bytes,
        "skipped": stats.skipped,
        "errors": stats.errors,
        "duration_s": round(time.monotonic() - t0, 3),
    }

    if disk_before.level != "ok" or stats.events or prev_level != "ok":
        emitted_events.extend(stats.events)
        emitted_events.append(summary)
        _append_jsonl(log_path, emitted_events)

    # Alert cooldown & Telegram notifications
    cooldown_s = max(0, int(getattr(cfg, "media_alert_cooldown_min", 360) or 0)) * 60
    last_alert_ts = float(prev_state.get("last_alert_ts") or 0.0)
    last_notified_level = str(prev_state.get("last_notified_level") or "ok")
    should_notify = False
    msg_text = ""

    if disk_after.level != "ok":
        escalated = disk_after.level != last_notified_level
        cooldown_elapsed = (now_ts - last_alert_ts) >= cooldown_s
        if escalated or cooldown_elapsed:
            should_notify = True
            freed_mb = round(stats.freed_bytes / (1024 * 1024), 1)
            need_manual = " Требуется ручное вмешательство." if disk_after.level == "critical" else ""
            msg_text = (
                f"[Chronicum Disk {disk_after.level.upper()}] "
                f"Свободно {disk_after.free_gb:.2f} ГБ (порог {disk_after.alert_gb} ГБ). "
                f"Очистка (dry_run={eff_dry}): {freed_mb} МБ. "
                f"Загрузка новых медиа приостановлена.{need_manual}"
            )
    elif prev_level != "ok" and disk_after.level == "ok":
        should_notify = True
        msg_text = (
            f"[Chronicum Disk OK] Место восстановлено: {disk_after.free_gb:.2f} ГБ "
            f"(>= {disk_after.resume_gb} ГБ). Загрузка медиа возобновлена."
        )

    new_state = {
        "level": disk_after.level,
        "free_gb": disk_after.free_gb,
        "updated_at": _iso_utc(),
        "entered_at": prev_state.get("entered_at") or (_iso_utc() if disk_after.level != "ok" else None),
        "last_alert_ts": now_ts if should_notify else last_alert_ts,
        "last_notified_level": disk_after.level if should_notify else last_notified_level,
        "last_summary": summary if (disk_before.level != "ok" or prev_level != "ok") else prev_state.get("last_summary"),
    }
    if disk_after.level == "ok":
        new_state["entered_at"] = None
    write_disk_state(new_state, cfg)
    reset_disk_guard_cache()

    if should_notify and msg_text:
        _send_telegram_alert(cfg, msg_text)

    return summary


def run_reconcile(
    settings: Settings | None = None,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    cfg = settings or get_settings()
    root = resolve_storage_root(cfg)
    db_path = resolve_sqlite_db_path(cfg.database_url)
    log_path = resolve_media_cleanup_log_path(cfg)
    if db_path is None or not db_path.exists():
        raise FileNotFoundError(f"SQLite DB not found: {db_path}")

    root.mkdir(parents=True, exist_ok=True)
    now_str = _iso_utc()
    run_id = uuid4().hex[:12]
    scanned = 0
    marked_absent = 0
    marked_derived = 0
    already_ok = 0

    conn = _open_sqlite(db_path)
    try:
        _ensure_retention_columns(conn)
        rows = conn.execute(
            "SELECT id, source_type, file_path, media_state FROM materials WHERE file_path IS NOT NULL AND TRIM(file_path) != ''"
        ).fetchall()
        for row in rows:
            scanned += 1
            mid = str(row["id"])
            mstate = row["media_state"]
            resolved, skip_reason = resolve_inside_storage(row["file_path"], root)
            exists_inside = resolved is not None and skip_reason is None and resolved.exists()
            if not exists_inside:
                if mstate is None:
                    marked_absent += 1
                    if not dry_run:
                        conn.execute(
                            "UPDATE materials SET media_state = 'absent', media_purged_at = ? WHERE id = ?",
                            (now_str, mid),
                        )
                        conn.commit()
                elif mstate == "video_purged" and resolved is not None:
                    has_any_derived = any(cp.exists() for cp in _companion_derived_paths(resolved))
                    if not has_any_derived:
                        marked_derived += 1
                        if not dry_run:
                            conn.execute(
                                "UPDATE materials SET media_state = 'derived_purged', media_purged_at = ? WHERE id = ?",
                                (now_str, mid),
                            )
                            conn.commit()
                else:
                    already_ok += 1
            else:
                already_ok += 1
    finally:
        conn.close()

    summary = {
        "ts": now_str,
        "run_id": run_id,
        "mode": "reconcile",
        "event": "summary",
        "dry_run": dry_run,
        "scanned": scanned,
        "marked_absent": marked_absent,
        "marked_derived": marked_derived,
        "already_ok": already_ok,
    }
    _append_jsonl(log_path, [summary])
    log.info("media_reconcile_summary", **{k: v for k, v in summary.items() if k != "event"})
    return summary


def run_report(settings: Settings | None = None) -> dict[str, Any]:
    cfg = settings or get_settings()
    root = resolve_storage_root(cfg)
    db_path = resolve_sqlite_db_path(cfg.database_url)
    disk = evaluate_disk_status(cfg)
    retention_days = int(getattr(cfg, "media_retention_days", 30) or 0)
    min_age_hours = max(0, int(getattr(cfg, "media_retention_min_age_hours", 24) or 0))
    now_dt = _utc_now()
    now_ts = time.time()

    classes: dict[str, dict[str, int]] = {
        "video_url": {"files": 0, "bytes": 0},
        "derived": {"files": 0, "bytes": 0},
        "moments_slides": {"files": 0, "bytes": 0},
        "tts_cache": {"files": 0, "bytes": 0},
        "uploads": {"files": 0, "bytes": 0},
        "orphans": {"files": 0, "bytes": 0},
    }
    candidates = 0
    protected = 0
    absent_count = 0

    if root.exists():
        tts_dir = root / "tts_cache"
        if tts_dir.is_dir():
            classes["tts_cache"]["bytes"] = _dir_size(tts_dir)
            classes["tts_cache"]["files"] = sum(1 for _, _, fs in os.walk(tts_dir, followlinks=False) for _f in fs)

    if db_path is not None and db_path.exists():
        conn = _open_sqlite(db_path)
        try:
            correction_ids, client_link_ids, keep_tag_ids = _load_protection_sets(conn)
            usefulness_min = int(getattr(cfg, "media_protect_usefulness_min", 0) or 0)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(materials)").fetchall()}
            sel_mstate = "media_state" if "media_state" in cols else "NULL AS media_state"
            rows = conn.execute(
                f"""
                SELECT id, source_type, entry_kind, source_url, processing_status,
                       file_path, locked_fields, usefulness_score,
                       created_at, updated_at, {sel_mstate}
                FROM materials
                """
            ).fetchall()

            referenced_dirs: set[Path] = set()
            material_ids: set[str] = set()
            for row in rows:
                mid = str(row["id"])
                material_ids.add(mid)
                stype = (row["source_type"] or "").strip().lower()
                fp_raw = (row["file_path"] or "").strip()
                resolved, skip_r = resolve_inside_storage(fp_raw, root) if fp_raw else (None, "missing")
                if resolved is not None and skip_r is None and resolved.exists():
                    referenced_dirs.add(resolved.parent)
                    sz = _file_or_dir_size(resolved)
                    if stype in _UPLOAD_SOURCE_TYPES or _is_flat_root_file(resolved, root):
                        classes["uploads"]["files"] += 1
                        classes["uploads"]["bytes"] += sz
                    elif stype in _URL_MEDIA_SOURCE_TYPES:
                        classes["video_url"]["files"] += 1
                        classes["video_url"]["bytes"] += sz
                        for cp in _companion_derived_paths(resolved):
                            if cp.exists() and not cp.is_symlink():
                                classes["derived"]["bytes"] += _file_or_dir_size(cp)
                                classes["derived"]["files"] += 1 if cp.is_file() else sum(
                                    1 for _, _, fs in os.walk(cp, followlinks=False) for _f in fs
                                )
                        is_prot = _is_protected_row(
                            row,
                            correction_ids=correction_ids,
                            client_link_ids=client_link_ids,
                            keep_tag_ids=keep_tag_ids,
                            usefulness_min=usefulness_min,
                        )
                        if is_prot:
                            protected += 1
                        else:
                            act_dt = _parse_dt(row["updated_at"]) or _parse_dt(row["created_at"])
                            if (
                                act_dt is not None
                                and retention_days > 0
                                and (now_dt - act_dt).total_seconds() / 86400.0 >= retention_days
                                and (now_ts - resolved.stat().st_ctime) / 3600.0 >= min_age_hours
                                and (row["processing_status"] or "").lower() in _ELIGIBLE_STATUSES
                                and bool((row["source_url"] or "").strip())
                            ):
                                candidates += 1
                else:
                    absent_count += 1

                mat_dir = root / "materials" / mid
                if mat_dir.is_dir() and not mat_dir.is_symlink():
                    classes["moments_slides"]["bytes"] += _dir_size(mat_dir)
                    classes["moments_slides"]["files"] += sum(
                        1 for _, _, fs in os.walk(mat_dir, followlinks=False) for _f in fs
                    )

            for bucket in sorted(_ISOLATED_DOWNLOAD_BUCKETS):
                bdir = root / bucket
                if not bdir.is_dir() or bdir.is_symlink():
                    continue
                for entry in bdir.iterdir():
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                    if entry.resolve() not in referenced_dirs:
                        classes["orphans"]["bytes"] += _dir_size(entry)
                        classes["orphans"]["files"] += sum(
                            1 for _, _, fs in os.walk(entry, followlinks=False) for _f in fs
                        )
            mat_root = root / "materials"
            if mat_root.is_dir() and not mat_root.is_symlink():
                for entry in mat_root.iterdir():
                    if entry.is_symlink() or not entry.is_dir():
                        continue
                    if _is_uuid(entry.name) and entry.name not in material_ids:
                        classes["orphans"]["bytes"] += _dir_size(entry)
                        classes["orphans"]["files"] += sum(
                            1 for _, _, fs in os.walk(entry, followlinks=False) for _f in fs
                        )
        finally:
            conn.close()

    return {
        "disk": {
            "path": disk.path,
            "level": disk.level,
            "free_gb": disk.free_gb,
            "alert_gb": disk.alert_gb,
            "short_window_gb": disk.short_window_gb,
            "hard_gb": disk.hard_gb,
            "resume_gb": disk.resume_gb,
        },
        "dry_run_default": bool(cfg.media_cleanup_dry_run),
        "retention_days": retention_days,
        "derived_retention_days": int(getattr(cfg, "media_derived_retention_days", 90) or 90),
        "candidates_stage1": candidates,
        "protected_with_local_media": protected,
        "absent_or_missing_local_file": absent_count,
        "classes": classes,
    }
