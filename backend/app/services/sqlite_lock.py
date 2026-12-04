"""Single-process advisory lock for SQLite Lite mode."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from app.logging_setup import get_logger

log = get_logger(__name__)


@dataclass
class SqliteProcessLock:
    lock_path: Path
    _fh: object | None = None

    def release(self) -> None:
        fh = self._fh
        if fh is None:
            return
        self._fh = None
        try:
            if os.name == "nt":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                fh.close()
            except OSError:
                pass


def acquire_sqlite_process_lock(db_path: Path) -> SqliteProcessLock:
    """Acquire an exclusive non-blocking process lock beside `db_path`.

    Prevents running multiple uvicorn workers or parallel backend processes
    against the same SQLite database in Lite mode.
    """
    lock_path = db_path.with_name(f"{db_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if os.name == "nt":
            import msvcrt

            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n".encode("ascii"))
            fh.flush()
    except OSError as exc:
        try:
            fh.close()
        except OSError:
            pass
        raise RuntimeError(
            f"SQLite Lite lock already held at {lock_path}. "
            "Run strictly 1 backend process (--workers 1) on the same SQLite database."
        ) from exc

    log.info("sqlite_process_lock_acquired", lock_path=str(lock_path), pid=os.getpid())
    return SqliteProcessLock(lock_path=lock_path, _fh=fh)
