"""Back up chronicum.db, then (re)index material embeddings. Idempotent.

Run from the repo root (loads .env like the backend does):

    . .\\scripts\\load-env.ps1
    $env:PYTHONPATH = "backend"
    .\\.venv\\Scripts\\python.exe scripts\\reindex_embeddings.py [--dry-run] [--force] [--limit N]

A second run with the same provider/model updates 0 rows. Prints counts only, never keys.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
os.chdir(ROOT)
sys.path.insert(0, str(ROOT / "backend"))


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--force", action="store_true", help="re-embed rows already on the target model")
    parser.add_argument("--limit", type=int, default=None, help="max rows to (re)embed this run")
    parser.add_argument("--dry-run", action="store_true", help="only report target model and pending rows")
    parser.add_argument("--no-backup", action="store_true", help="skip the pre-reindex backup (not recommended)")
    args = parser.parse_args()

    from sqlalchemy import select

    from app.config import get_settings
    from app.db import SessionLocal
    from app.models import Material
    from app.search.embeddings import reindex_embeddings, resolve_target_model
    from app.services.backup import backup_sqlite_db, resolve_sqlite_db_path

    settings = get_settings()

    async with SessionLocal() as session:
        target, keys = await resolve_target_model(settings, session=session)
        embeddings = (await session.execute(select(Material.embedding))).scalars().all()
        total = len(embeddings)
        on_target = sum(1 for e in embeddings if isinstance(e, dict) and e.get("model") == target)
    print(f"provider={settings.embedding_provider} target_model={target} gemini_keys={len(keys)}")
    print(f"materials={total} already_on_target={on_target}")
    if args.dry_run or target is None:
        return 0

    if not args.no_backup:
        db_path = resolve_sqlite_db_path(settings.database_url)
        if db_path is None:
            print("backup: skipped (database is not a file-backed SQLite)")
        else:
            dest = backup_sqlite_db(db_path, force=True, keep=50, prefix="chronicum_pre_age25_")
            if dest is None:
                print("backup: FAILED (database file missing); aborting", file=sys.stderr)
                return 2
            print(f"backup: {dest}")

    async with SessionLocal() as session:
        stats = await reindex_embeddings(session, force=args.force, limit=args.limit)
    print(f"reindex: {stats}")
    return 0 if not stats.get("failed") else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
