"""SQLite FTS5 (BM25) full-text index with Russian/English morphology & ё->е normalization."""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.search.stemmer import normalize_text, stem_word

_FTS_WORD_RE = re.compile(r"[0-9a-zа-я]{2,}")

# BM25 weights aligned with column order: material_id(UNINDEXED), title, taxonomy, summary, body
_BM25_WEIGHTS = "0.0, 5.0, 4.0, 3.0, 1.0"


def build_fts_text(raw: str | None) -> str:
    """
    Produce space-separated normalized + stemmed tokens for SQLite FTS5 indexing.
    Preserves token multiplicity so BM25 term-frequency remains accurate,
    while emitting both surface normalized words and Snowball stems.
    """
    norm = normalize_text(raw or "")
    if not norm:
        return ""
    tokens = _FTS_WORD_RE.findall(norm)
    if not tokens:
        return ""
    out: list[str] = []
    for tok in tokens:
        out.append(tok)
        st = stem_word(tok)
        if st and st != tok:
            out.append(st)
    return " ".join(out)


def build_fts_query(query: str, tokens: list[str]) -> str:
    """
    Convert user query tokens into a safe SQLite FTS5 MATCH expression.
    Uses quoted prefix terms so FTS5 operators/punctuation cannot raise syntax errors.
    """
    candidates: list[str] = []
    seen: set[str] = set()

    def _add_term(term: str, *, prefix: bool = True) -> None:
        clean = "".join(_FTS_WORD_RE.findall(normalize_text(term)))
        if len(clean) < 2:
            return
        expr = f'"{clean}"*' if prefix and len(clean) >= 3 else f'"{clean}"'
        if expr not in seen:
            seen.add(expr)
            candidates.append(expr)

    for tok in tokens:
        norm_tok = normalize_text(tok)
        st = stem_word(norm_tok)
        if st:
            _add_term(st, prefix=True)
        _add_term(norm_tok, prefix=True)

    if not candidates:
        for part in _FTS_WORD_RE.findall(normalize_text(query)):
            st = stem_word(part)
            if st:
                _add_term(st, prefix=True)
            _add_term(part, prefix=True)

    return " OR ".join(candidates)


def _as_text_list(val: Any) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x) for x in parsed if x]
        except Exception:
            return [val]
    if isinstance(val, list):
        return [str(x) for x in val if x]
    return []


def _compute_sig(
    *,
    title: str | None,
    summary: str | None,
    main_idea: str | None,
    digest: str | None,
    raw_len: int,
    raw_head: str,
    category_name: str | None,
    tag_names: list[str],
    tools: list[str],
    technologies: list[str],
    key_ideas: list[str],
    practical_takeaways: list[str],
) -> str:
    h = hashlib.blake2b(digest_size=16)
    parts = [
        title or "",
        summary or "",
        main_idea or "",
        digest or "",
        category_name or "",
        "|".join(sorted(tag_names)),
        "|".join(tools),
        "|".join(technologies),
        "|".join(key_ideas),
        "|".join(practical_takeaways),
        str(raw_len),
        raw_head,
    ]
    h.update("\x1f".join(parts).encode("utf-8", errors="replace"))
    return h.hexdigest()


async def ensure_fts5_schema(executor: AsyncConnection | AsyncSession) -> None:
    """Idempotently create SQLite FTS5 virtual table, sync metadata table, delete trigger, and index."""
    await executor.execute(
        text(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS materials_fts USING fts5(
                material_id UNINDEXED,
                title,
                taxonomy,
                summary,
                body,
                tokenize='unicode61 remove_diacritics 2'
            )
            """
        )
    )
    await executor.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS materials_fts_meta (
                material_id TEXT PRIMARY KEY,
                content_sig TEXT NOT NULL
            )
            """
        )
    )
    await executor.execute(
        text(
            """
            CREATE TRIGGER IF NOT EXISTS trg_materials_fts_delete
            AFTER DELETE ON materials
            BEGIN
                DELETE FROM materials_fts WHERE material_id = OLD.id;
                DELETE FROM materials_fts_meta WHERE material_id = OLD.id;
            END
            """
        )
    )
    await executor.execute(
        text(
            """
            CREATE INDEX IF NOT EXISTS ix_materials_status_created
            ON materials (processing_status, created_at)
            """
        )
    )


async def sync_sqlite_fts(executor: AsyncConnection | AsyncSession) -> dict[str, int]:
    """
    Idempotently synchronize `materials_fts` with all DONE materials.
    Uses a lightweight signature check first so unchanged long documents are never re-read.
    """
    await ensure_fts5_schema(executor)

    rows = (
        await executor.execute(
            text(
                """
                SELECT
                    m.id,
                    m.title,
                    m.summary,
                    m.main_idea,
                    m.digest,
                    length(coalesce(m.raw_text, '')) AS raw_len,
                    substr(coalesce(m.raw_text, ''), 1, 256) AS raw_head,
                    m.tools,
                    m.technologies,
                    m.key_ideas,
                    m.practical_takeaways,
                    c.name AS category_name,
                    meta.content_sig AS indexed_sig
                FROM materials m
                LEFT JOIN categories c ON c.id = m.category_id
                LEFT JOIN materials_fts_meta meta ON meta.material_id = m.id
                WHERE m.processing_status = 'done'
                """
            )
        )
    ).mappings().all()

    tag_rows = (
        await executor.execute(
            text(
                """
                SELECT mt.material_id, t.name
                FROM material_tags mt
                JOIN tags t ON t.id = mt.tag_id
                """
            )
        )
    ).all()
    tags_by_mat: dict[str, list[str]] = {}
    for mid, tname in tag_rows:
        if tname:
            tags_by_mat.setdefault(str(mid), []).append(str(tname))

    done_ids: set[str] = set()
    dirty: list[dict[str, Any]] = []

    for r in rows:
        mid = str(r["id"])
        done_ids.add(mid)
        tag_names = tags_by_mat.get(mid, [])
        tools = _as_text_list(r["tools"])
        technologies = _as_text_list(r["technologies"])
        key_ideas = _as_text_list(r["key_ideas"])
        takeaways = _as_text_list(r["practical_takeaways"])
        sig = _compute_sig(
            title=r["title"],
            summary=r["summary"],
            main_idea=r["main_idea"],
            digest=r["digest"],
            raw_len=int(r["raw_len"] or 0),
            raw_head=str(r["raw_head"] or ""),
            category_name=r["category_name"],
            tag_names=tag_names,
            tools=tools,
            technologies=technologies,
            key_ideas=key_ideas,
            practical_takeaways=takeaways,
        )
        if r["indexed_sig"] == sig:
            continue
        dirty.append(
            {
                "id": mid,
                "sig": sig,
                "title": build_fts_text(r["title"]),
                "taxonomy": build_fts_text(
                    " ".join(
                        [
                            r["category_name"] or "",
                            *tag_names,
                            *tools,
                            *technologies,
                        ]
                    )
                ),
                "summary": build_fts_text(
                    " ".join(
                        [
                            r["summary"] or "",
                            r["main_idea"] or "",
                            r["digest"] or "",
                            *key_ideas,
                            *takeaways,
                        ]
                    )
                ),
            }
        )

    raw_by_id: dict[str, str] = {}
    if dirty:
        dirty_ids = [d["id"] for d in dirty]
        # Fetch raw_text only for changed/new materials
        for i in range(0, len(dirty_ids), 200):
            batch = dirty_ids[i : i + 200]
            placeholders = ", ".join(f":id_{j}" for j in range(len(batch)))
            params = {f"id_{j}": val for j, val in enumerate(batch)}
            raw_rows = (
                await executor.execute(
                    text(f"SELECT id, raw_text FROM materials WHERE id IN ({placeholders})"),
                    params,
                )
            ).all()
            for r_id, r_text in raw_rows:
                raw_by_id[str(r_id)] = r_text or ""

    existing_meta_ids = {
        str(row[0])
        for row in (await executor.execute(text("SELECT material_id FROM materials_fts_meta"))).all()
    }
    stale_ids = list(existing_meta_ids - done_ids)

    for mid in stale_ids:
        await executor.execute(text("DELETE FROM materials_fts WHERE material_id = :id"), {"id": mid})
        await executor.execute(
            text("DELETE FROM materials_fts_meta WHERE material_id = :id"), {"id": mid}
        )

    for item in dirty:
        await executor.execute(
            text("DELETE FROM materials_fts WHERE material_id = :id"), {"id": item["id"]}
        )
        await executor.execute(
            text(
                """
                INSERT INTO materials_fts (material_id, title, taxonomy, summary, body)
                VALUES (:id, :title, :taxonomy, :summary, :body)
                """
            ),
            {
                "id": item["id"],
                "title": item["title"],
                "taxonomy": item["taxonomy"],
                "summary": item["summary"],
                "body": build_fts_text(raw_by_id.get(item["id"], "")),
            },
        )
        await executor.execute(
            text(
                """
                INSERT INTO materials_fts_meta (material_id, content_sig)
                VALUES (:id, :sig)
                ON CONFLICT(material_id) DO UPDATE SET content_sig = excluded.content_sig
                """
            ),
            {"id": item["id"], "sig": item["sig"]},
        )

    return {"indexed": len(dirty), "removed": len(stale_ids)}


async def fts5_search_ids(
    session: AsyncSession,
    fts_query: str,
    *,
    limit: int,
    user_id: str | None = None,
    scope_user: bool = False,
) -> list[tuple[str, float]]:
    """Query SQLite FTS5 using BM25 ranking across all indexed materials."""
    if not fts_query.strip():
        return []

    owner_sql = ""
    params: dict[str, Any] = {"fts_query": fts_query, "limit": limit}
    if scope_user:
        if user_id:
            owner_sql = " AND m.user_id = :uid"
            params["uid"] = user_id
        else:
            owner_sql = " AND m.user_id IS NULL"

    sql = text(
        f"""
        SELECT f.material_id,
               -bm25(materials_fts, {_BM25_WEIGHTS}) AS bm25_score
        FROM materials_fts f
        JOIN materials m ON m.id = f.material_id
        WHERE materials_fts MATCH :fts_query
          AND m.processing_status = 'done'
          {owner_sql}
        ORDER BY bm25_score DESC, coalesce(m.usefulness_score, 0) DESC
        LIMIT :limit
        """
    )
    rows = (await session.execute(sql, params)).all()
    return [(str(r[0]), float(r[1] or 0.0)) for r in rows]
