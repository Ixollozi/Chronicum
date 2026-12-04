"""CLI entry point for media retention, disk watch, reconcile, and reporting.

Runs out-of-process from uvicorn using standard-library sqlite3 (no app.db/lifespan
and no acquire_sqlite_process_lock).
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from pathlib import Path

from app.config import get_settings, resolve_media_cleanup_log_path
from app.logging_setup import get_logger, setup_logging
from app.services.media_retention import run_cleanup, run_reconcile, run_report, run_watch

log = get_logger(__name__)


@contextmanager
def _acquire_cli_lock(lock_path: Path):
    """Non-blocking exclusive flock on POSIX; no-op fallback on non-POSIX."""
    try:
        import fcntl
    except ImportError:
        yield True
        return

    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        fh.close()


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m app.cli_media", description="Chronicum media retention CLI")
    sub = p.add_subparsers(dest="command", required=True)

    for name in ("cleanup", "watch", "reconcile", "report"):
        sp = sub.add_parser(name)
        mode_grp = sp.add_mutually_exclusive_group()
        mode_grp.add_argument("--dry-run", action="store_true", help="Force dry-run (no deletions/DB updates)")
        mode_grp.add_argument("--apply", action="store_true", help="Force real deletions/DB updates")
        if name == "cleanup":
            sp.add_argument("--max-items", type=int, default=None, help="Override MEDIA_CLEANUP_MAX_ITEMS")
            sp.add_argument("--mode", default="manual", choices=["scheduled", "manual"], help="Run mode tag")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    settings = get_settings()
    setup_logging(settings.log_level)

    dry_override: bool | None = None
    if getattr(args, "dry_run", False):
        dry_override = True
    elif getattr(args, "apply", False):
        dry_override = False

    if args.command == "report":
        res = run_report(settings)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    lock_path = resolve_media_cleanup_log_path(settings).parent / "media-cleanup.lock"
    with _acquire_cli_lock(lock_path) as acquired:
        if not acquired:
            log.info("media_cli_lock_busy", command=args.command)
            print(json.dumps({"skipped": True, "reason": "lock_busy", "command": args.command}))
            return 0

        if args.command == "cleanup":
            res = run_cleanup(
                settings,
                dry_run=dry_override,
                max_items=args.max_items,
                mode=args.mode,
            )
        elif args.command == "watch":
            res = run_watch(settings, dry_run=dry_override)
        elif args.command == "reconcile":
            res = run_reconcile(settings, dry_run=bool(dry_override) if dry_override is not None else False)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2

    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
