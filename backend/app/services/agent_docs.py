"""Skills and rules kept in the Chronicum cloud, one copy per user, shared by every device and AI client."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentDoc

KINDS = ("skill", "rule")
MAX_FILES = 200
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---\s*(?:\n|$)", re.S)


class AgentDocError(ValueError):
    def __init__(self, message: str, status_code: int = 400, current: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.current = current


def validate_kind(kind: str) -> str:
    k = (kind or "").strip().lower()
    if k not in KINDS:
        raise AgentDocError("kind must be 'skill' or 'rule'")
    return k


def validate_name(name: str) -> str:
    n = (name or "").strip()
    if n.lower().endswith(".md") and len(n) > 3:
        n = n[:-3]
    if not _NAME_RE.fullmatch(n) or ".." in n:
        raise AgentDocError("name: letters, digits, dot, dash or underscore (1-100 chars)")
    return n


def _clean_file_path(path: str) -> str:
    p = (path or "").replace("\\", "/").strip()
    parts = [x for x in p.split("/") if x not in ("", ".")]
    if (
        not parts
        or p.startswith("/")
        or re.match(r"^[A-Za-z]:", p)
        or any(x == ".." for x in parts)
        or len(p) > 300
    ):
        raise AgentDocError(f"invalid file path: {path[:80]!r}")
    clean = "/".join(parts)
    if clean.upper() == "SKILL.MD":
        raise AgentDocError("SKILL.md goes in 'content', not in 'files'")
    return clean


def validate_payload(content: str, files: dict[str, str] | None, kind: str) -> tuple[str, dict[str, str]]:
    text = content or ""
    if not text.strip():
        raise AgentDocError("content is empty")
    clean_files: dict[str, str] = {}
    if files:
        if kind != "skill":
            raise AgentDocError("only skills can carry extra files")
        if len(files) > MAX_FILES:
            raise AgentDocError(f"too many files (max {MAX_FILES})")
        for raw_path, body in files.items():
            if not isinstance(body, str):
                raise AgentDocError(f"file {raw_path!r} must be text")
            if len(body.encode("utf-8")) > MAX_FILE_BYTES:
                raise AgentDocError(f"file {raw_path!r} is larger than {MAX_FILE_BYTES // 1024} KB")
            clean_files[_clean_file_path(raw_path)] = body
    total = len(text.encode("utf-8")) + sum(len(b.encode("utf-8")) for b in clean_files.values())
    if total > MAX_TOTAL_BYTES:
        raise AgentDocError(f"skill is larger than {MAX_TOTAL_BYTES // (1024 * 1024)} MB")
    return text, clean_files


def content_hash(content: str, files: dict[str, str] | None) -> str:
    canon = json.dumps({"content": content, "files": dict(sorted((files or {}).items()))}, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def describe(content: str) -> str | None:
    """`description:` from YAML frontmatter, else the first heading/line."""
    m = _FRONTMATTER_RE.match(content or "")
    if m:
        lines = m.group(1).splitlines()
        for i, line in enumerate(lines):
            if not line.lower().startswith("description:"):
                continue
            value = line.split(":", 1)[1].strip()
            if value[:1] in (">", "|"):  # YAML block scalar: the text is on the indented lines below
                block: list[str] = []
                for nxt in lines[i + 1:]:
                    if nxt.strip() and not nxt.startswith((" ", "\t")):
                        break
                    block.append(nxt.strip())
                value = (" " if value[0] == ">" else "\n").join(x for x in block if x).strip()
            value = value.strip().strip("\"'")
            if value:
                return value[:500]
        body = content[m.end():]
    else:
        body = content or ""
    for line in body.splitlines():
        s = line.strip().lstrip("#").strip()
        if s:
            return s[:500]
    return None


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


def summary(row: AgentDoc) -> dict[str, Any]:
    return {
        "kind": row.kind,
        "name": row.name,
        "description": describe(row.content) if row.content else row.description,
        "version": row.version,
        "content_hash": row.content_hash,
        "updated_at": _iso(row.updated_at),
        "deleted": row.deleted_at is not None,
        "source": row.source,
    }


def full(row: AgentDoc) -> dict[str, Any]:
    return {**summary(row), "content": row.content, "files": dict(row.files or {})}


async def get_doc(session: AsyncSession, user_id: str, kind: str, name: str) -> AgentDoc | None:
    return (
        await session.execute(
            select(AgentDoc).where(AgentDoc.user_id == user_id, AgentDoc.kind == kind, AgentDoc.name == name)
        )
    ).scalars().first()


async def list_docs(
    session: AsyncSession,
    user_id: str,
    *,
    kind: str | None = None,
    since: datetime | None = None,
) -> list[AgentDoc]:
    stmt = select(AgentDoc).where(AgentDoc.user_id == user_id)
    if kind:
        stmt = stmt.where(AgentDoc.kind == kind)
    if since is None:
        stmt = stmt.where(AgentDoc.deleted_at.is_(None))
    else:
        stmt = stmt.where(AgentDoc.updated_at > since)
    stmt = stmt.order_by(AgentDoc.kind.asc(), AgentDoc.name.asc())
    return list((await session.execute(stmt)).scalars().all())


async def save_doc(
    session: AsyncSession,
    user_id: str,
    *,
    kind: str,
    name: str,
    content: str,
    files: dict[str, str] | None = None,
    base_hash: str | None = None,
    source: str | None = None,
) -> tuple[AgentDoc, bool]:
    """Create or update. `base_hash` (the hash the editor started from) turns on conflict checks.

    Returns (row, changed). A conflicting edit raises 409 with the current cloud copy.
    """
    kind = validate_kind(kind)
    name = validate_name(name)
    text, clean_files = validate_payload(content, files, kind)
    new_hash = content_hash(text, clean_files)
    row = await get_doc(session, user_id, kind, name)
    now = datetime.now(timezone.utc)

    if row is not None and row.deleted_at is None:
        if row.content_hash == new_hash:
            return row, False
        if base_hash and base_hash != row.content_hash:
            raise AgentDocError(
                f"{kind} '{name}' was changed elsewhere since you read it; merge with the current copy",
                status_code=409,
                current=full(row),
            )

    if row is None:
        row = AgentDoc(user_id=user_id, kind=kind, name=name, version=0)
        session.add(row)
    row.content = text
    row.files = clean_files
    row.content_hash = new_hash
    row.description = describe(text)
    row.version = int(row.version or 0) + 1
    row.deleted_at = None
    row.source = (source or "")[:120] or None
    row.updated_at = now
    await session.commit()
    await session.refresh(row)
    return row, True


async def delete_doc(session: AsyncSession, user_id: str, kind: str, name: str, *, source: str | None = None) -> bool:
    row = await get_doc(session, user_id, validate_kind(kind), validate_name(name))
    if row is None or row.deleted_at is not None:
        return False
    now = datetime.now(timezone.utc)
    row.deleted_at = now
    row.updated_at = now
    row.version = int(row.version or 0) + 1
    row.source = (source or "")[:120] or None
    await session.commit()
    return True


def rules_bundle(rows: list[AgentDoc]) -> str:
    parts = [f"<!-- rule: {r.name} -->\n{r.content.strip()}" for r in rows if r.kind == "rule" and r.deleted_at is None]
    return "\n\n".join(parts)
