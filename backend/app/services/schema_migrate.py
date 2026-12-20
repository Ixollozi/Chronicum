"""Lite SQLite: create_all + additive ALTER + idempotent multi-user auth migration."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

# column_name -> SQL type fragment for SQLite ALTER
MATERIAL_EXTRA_COLUMNS: dict[str, str] = {
    "digest": "TEXT",
    "detailed_explanation": "TEXT",
    "objective_evaluation": "JSON",
    "ai_opinion": "TEXT",
    "ai_opinion_sources": "JSON",
    "ai_opinion_at": "DATETIME",
    "key_moments": "JSON",
    "code_blocks": "JSON",
    "entry_kind": "TEXT DEFAULT 'knowledge'",
    "embedding": "JSON",
    "analysis_confidence": "FLOAT",
    "trust_level": "TEXT",
    "evidence": "JSON",
    "locked_fields": "JSON",
    "media_state": "VARCHAR(20)",
    "media_purged_at": "DATETIME",
    "claims": "JSON",
    "self_conflict": "TEXT",
    "contradictions": "JSON",
    "contradiction_scan": "JSON",
    "fact_check_result": "JSON",
}

SEARCH_FEEDBACK_EXTRA_COLUMNS: dict[str, str] = {
    "user_id": "VARCHAR(36)",
    "answer": "TEXT",
    "source_ids": "JSON",
    "helpful": "BOOLEAN DEFAULT 1",
    "useful": "BOOLEAN",
    "comment": "TEXT",
}

CLIENT_EXTRA_COLUMNS: dict[str, str] = {
    "canon_facts": "TEXT",
    "summary_up_to_message_id": "VARCHAR(36)",
    "user_id": "VARCHAR(36)",
}

# materials.user_id was INTEGER (telegram); SQLite affinity accepts UUID strings without rewrite.
MATERIAL_USER_ID_NOTE = "user_id stored as TEXT affinity for Google account UUIDs"

CLIENT_MESSAGE_EXTRA_COLUMNS: dict[str, str] = {
    "speaker": "VARCHAR(20) DEFAULT 'unknown'",
    "speaker_name": "VARCHAR(200)",
    "kind": "VARCHAR(20) DEFAULT 'text'",
    "event_at": "DATETIME",
    "content_hash": "VARCHAR(64)",
}

API_KEY_EXTRA_COLUMNS: dict[str, str] = {
    "user_id": "VARCHAR(36)",
}

CORRECTION_EXTRA_COLUMNS: dict[str, str] = {
    "user_id": "VARCHAR(36)",
}

USER_EXTRA_COLUMNS: dict[str, str] = {
    "email_norm": "VARCHAR(320)",
    "email_verified": "BOOLEAN DEFAULT 0",
    "username": "VARCHAR(32)",
    "username_norm": "VARCHAR(32)",
    "password_hash": "TEXT",
    "is_owner": "BOOLEAN DEFAULT 0",
    "failed_login_count": "INTEGER DEFAULT 0",
    "locked_until": "DATETIME",
    "password_updated_at": "DATETIME",
}


async def _add_missing(conn: AsyncConnection, table: str, columns: dict[str, str]) -> None:
    rows = (await conn.execute(text(f"PRAGMA table_info({table})"))).mappings().all()
    if not rows:
        return
    existing = {r["name"] for r in rows}
    for col, typ in columns.items():
        if col not in existing:
            await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {typ}"))


async def migrate_users_table_sqlite(conn: AsyncConnection) -> bool:
    """Rebuild SQLite `users` if `google_sub` or `email` still have NOT NULL constraint.

    Must run on a connection where `PRAGMA foreign_keys = OFF` is active (outside a transaction)
    so `DROP TABLE users` never triggers `ON DELETE CASCADE` on `user_api_tokens`.
    Returns True if a rebuild ran.
    """
    if conn.dialect.name != "sqlite":
        return False

    rows = (await conn.execute(text("PRAGMA table_info(users)"))).mappings().all()
    if not rows:
        return False

    by_name = {r["name"]: r for r in rows}
    needs_rebuild = (
        int(by_name.get("google_sub", {}).get("notnull") or 0) == 1
        or int(by_name.get("email", {}).get("notnull") or 0) == 1
    )
    if not needs_rebuild:
        await _add_missing(conn, "users", USER_EXTRA_COLUMNS)
        await _backfill_verified_google_emails(conn)
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username_norm ON users (username_norm)")
        )
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email_norm ON users (email_norm)")
        )
        return False

    await conn.execute(text("BEGIN IMMEDIATE"))
    try:
        await conn.execute(
            text(
                """
                CREATE TABLE users__new (
                    id VARCHAR(36) NOT NULL PRIMARY KEY,
                    google_sub VARCHAR(64) UNIQUE,
                    email VARCHAR(320),
                    email_norm VARCHAR(320) UNIQUE,
                    email_verified BOOLEAN NOT NULL DEFAULT 0,
                    username VARCHAR(32),
                    username_norm VARCHAR(32) UNIQUE,
                    password_hash TEXT,
                    is_owner BOOLEAN NOT NULL DEFAULT 0,
                    failed_login_count INTEGER NOT NULL DEFAULT 0,
                    locked_until DATETIME,
                    password_updated_at DATETIME,
                    name VARCHAR(200),
                    picture_url VARCHAR(1000),
                    created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        )
        existing_cols = set(by_name.keys())
        sel_email_norm = (
            "email_norm"
            if "email_norm" in existing_cols
            else "CASE WHEN google_sub IS NOT NULL AND email IS NOT NULL AND TRIM(email) != '' THEN LOWER(TRIM(email)) ELSE NULL END"
        )
        sel_email_verified = (
            "COALESCE(email_verified, 0)"
            if "email_verified" in existing_cols
            else "CASE WHEN google_sub IS NOT NULL AND email IS NOT NULL AND TRIM(email) != '' THEN 1 ELSE 0 END"
        )
        sel_username = "username" if "username" in existing_cols else "NULL"
        sel_username_norm = "username_norm" if "username_norm" in existing_cols else "NULL"
        sel_pw = "password_hash" if "password_hash" in existing_cols else "NULL"
        sel_owner = "COALESCE(is_owner, 0)" if "is_owner" in existing_cols else "0"
        sel_fails = "COALESCE(failed_login_count, 0)" if "failed_login_count" in existing_cols else "0"
        sel_locked = "locked_until" if "locked_until" in existing_cols else "NULL"
        sel_pw_at = "password_updated_at" if "password_updated_at" in existing_cols else "NULL"

        await conn.execute(
            text(
                f"""
                INSERT INTO users__new (
                    id, google_sub, email, email_norm, email_verified,
                    username, username_norm, password_hash,
                    is_owner, failed_login_count, locked_until, password_updated_at,
                    name, picture_url, created_at
                )
                SELECT
                    id, google_sub, email, {sel_email_norm}, {sel_email_verified},
                    {sel_username}, {sel_username_norm}, {sel_pw},
                    {sel_owner}, {sel_fails}, {sel_locked}, {sel_pw_at},
                    name, picture_url, created_at
                FROM users
                """
            )
        )
        await conn.execute(text("DROP TABLE users"))
        await conn.execute(text("ALTER TABLE users__new RENAME TO users"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_google_sub ON users (google_sub)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_users_email ON users (email)"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email_norm ON users (email_norm)"))
        await conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username_norm ON users (username_norm)"))
        await conn.execute(text("COMMIT"))
    except Exception:
        await conn.execute(text("ROLLBACK"))
        raise
    return True


async def _backfill_verified_google_emails(conn: AsyncConnection) -> None:
    """Idempotently populate email_norm and email_verified for existing Google-backed users."""
    await conn.execute(
        text(
            "UPDATE users "
            "SET email_norm = LOWER(TRIM(email)), email_verified = 1 "
            "WHERE google_sub IS NOT NULL AND email IS NOT NULL AND TRIM(email) != '' "
            "AND email_norm IS NULL"
        )
    )


async def _resolve_owner_user_id(conn: AsyncConnection, owner_email: str = "") -> str | None:
    row = (await conn.execute(text("SELECT id FROM users WHERE is_owner = 1 LIMIT 1"))).first()
    if row:
        return str(row[0])

    # Account that owns existing materials (the 156 owner cards)
    row = (
        await conn.execute(
            text(
                "SELECT m.user_id FROM materials m "
                "JOIN users u ON u.id = m.user_id "
                "WHERE m.user_id IS NOT NULL "
                "GROUP BY m.user_id ORDER BY COUNT(*) DESC LIMIT 1"
            )
        )
    ).first()
    if row:
        return str(row[0])

    if owner_email.strip():
        row = (
            await conn.execute(
                text("SELECT id FROM users WHERE LOWER(email) = :em LIMIT 1"),
                {"em": owner_email.strip().lower()},
            )
        ).first()
        if row:
            return str(row[0])

    row = (
        await conn.execute(
            text(
                "SELECT u.id FROM users u "
                "LEFT JOIN materials m ON m.user_id = u.id "
                "WHERE u.google_sub IS NOT NULL "
                "GROUP BY u.id "
                "ORDER BY COUNT(m.id) DESC, u.created_at ASC LIMIT 1"
            )
        )
    ).first()
    if row:
        return str(row[0])
    return None


async def backfill_owner_isolation(conn: AsyncConnection, *, owner_email: str = "") -> str | None:
    """Idempotently assign existing owner cards, keys, settings, corrections, feedback to owner."""
    owner_id = await _resolve_owner_user_id(conn, owner_email=owner_email)
    if not owner_id:
        return None

    await conn.execute(
        text("UPDATE users SET is_owner = 1 WHERE id = :oid AND COALESCE(is_owner, 0) = 0"),
        {"oid": owner_id},
    )

    for tbl in ("materials", "clients", "api_keys", "corrections", "search_feedback"):
        await conn.execute(
            text(f"UPDATE {tbl} SET user_id = :oid WHERE user_id IS NULL"),
            {"oid": owner_id},
        )

    # Copy existing global app_settings into owner's user_settings (once)
    has_app_settings = (
        await conn.execute(text("SELECT name FROM sqlite_master WHERE type='table' AND name='app_settings'"))
    ).first()
    if has_app_settings:
        rows = (await conn.execute(text("SELECT key, value FROM app_settings"))).all()
        for k, v in rows:
            if k in {"default_depth", "auto_moments", "moments_vision_gate", "video_full", "personal_profile"}:
                await conn.execute(
                    text(
                        "INSERT OR IGNORE INTO user_settings (user_id, key, value) "
                        "VALUES (:uid, :k, :v)"
                    ),
                    {"uid": owner_id, "k": str(k), "v": str(v or "")},
                )
    return owner_id


SYNC_PEER_EXTRA_COLUMNS: dict[str, str] = {
    "last_push_cursor": "VARCHAR(64)",
}


async def ensure_schema(conn: AsyncConnection, *, owner_email: str = "") -> None:
    from app.db import Base
    from app.search.fts5 import sync_sqlite_fts

    await conn.run_sync(Base.metadata.create_all)
    if conn.dialect.name == "sqlite":
        await _add_missing(conn, "users", USER_EXTRA_COLUMNS)
        await _add_missing(conn, "materials", MATERIAL_EXTRA_COLUMNS)
        await _add_missing(conn, "clients", CLIENT_EXTRA_COLUMNS)
        await _add_missing(conn, "client_messages", CLIENT_MESSAGE_EXTRA_COLUMNS)
        await _add_missing(conn, "search_feedback", SEARCH_FEEDBACK_EXTRA_COLUMNS)
        await _add_missing(conn, "api_keys", API_KEY_EXTRA_COLUMNS)
        await _add_missing(conn, "corrections", CORRECTION_EXTRA_COLUMNS)
        await _add_missing(conn, "sync_peer_state", SYNC_PEER_EXTRA_COLUMNS)
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username_norm ON users (username_norm)")
        )
        await _backfill_verified_google_emails(conn)
        await conn.execute(
            text("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email_norm ON users (email_norm)")
        )
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_api_keys_user_id ON api_keys (user_id)"))
        await conn.execute(text("CREATE INDEX IF NOT EXISTS ix_corrections_user_id ON corrections (user_id)"))
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_search_feedback_user_id ON search_feedback (user_id)")
        )
        await backfill_owner_isolation(conn, owner_email=owner_email)
        await sync_sqlite_fts(conn)
