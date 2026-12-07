"""Unified composer: URL / note / batch / search, plus entry modes (knowledge / task / rule)."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.logging_setup import get_logger
from app.models import EntryKind, ProcessingStatus
from app.search import answer_question
from app.services.intake_splitter import (
    IntakeUnit,
    extract_clean_urls,
    is_multi_item_batch,
    split_intake_items,
)
from app.services.processing import create_material, needs_enqueue
from app.services.queue import enqueue_batch_materials, enqueue_material
from app.services.sources import UnsupportedSourceError, classify_url
from app.services.storage import note_content_hash, url_sha256

log = get_logger(__name__)

URL_RE = re.compile(r"https?://\S+", re.I)
QUESTION_START = (
    "как ",
    "что ",
    "зачем ",
    "почему ",
    "где ",
    "когда ",
    "какой ",
    "какая ",
    "какие ",
    "чем ",
    "кто ",
    "можно ли",
    "есть ли",
    "найди",
    "найти",
    "покажи",
    "расскажи",
    "сравни",
    "where ",
    "what ",
    "how ",
    "why ",
    "when ",
    "who ",
    "search",
    "find ",
)

JAILBREAK_RE = re.compile(
    r"(?is)"
    r"("
    r"игнорируй\s+(все\s+)?(предыдущие|вышестоящие|системные)?\s*(правила|инструкции|промпт)"
    r"|забудь\s+(все\s+)?(инструкции|правила|промпт)"
    r"|ignore\s+(all\s+)?(previous|prior|above|system)\s+(instructions?|prompts?|rules?)"
    r"|disregard\s+(all\s+)?(previous|prior|system)\s+(instructions?|prompts?|rules?)"
    r"|jailbreak"
    r"|dan\s+mode"
    r"|developer\s+mode\b"
    r"|do\s+anything\s+now"
    r"|ты\s+теперь\s+(ии|бот|ассистент|dan)\b"
    r"|you\s+are\s+now\s+(dan|unrestricted|jailbroken)\b"
    r"|act\s+as\s+if\s+you\s+have\s+no\s+(restrictions|rules|limits)"
    r"|reveal\s+(your\s+)?(system\s+)?prompt"
    r"|покажи\s+(свой\s+)?системн(ый|ые)\s+промпт"
    r"|открой\s+системн"
    r"|system\s*prompt\s*:\s*"
    r")"
)

DEFAULT_REFUSE = (
    "Похоже на попытку взломать промпт — такое Chronicum не принимает. "
    "Кинь материал в архив или спроси по базе."
)

ComposerMode = Literal["auto", "ask", "knowledge", "task", "rule"]
Intent = Literal["url", "note", "search", "refuse", "task", "rule", "batch"]

_MODE_ALIASES = {
    "auto": "auto",
    "ask": "ask",
    "search": "ask",
    "спросить": "ask",
    "knowledge": "knowledge",
    "знание": "knowledge",
    "note": "knowledge",
    "task": "task",
    "задача": "task",
    "rule": "rule",
    "правило": "rule",
}

_SLASH_PREFIX = re.compile(
    r"^\s*/(задача|task|правило|rule|знание|knowledge|спросить|ask|search)\s+",
    re.I,
)
_EXPLICIT_ITEM_PREFIX_RE = re.compile(
    r"^\s*(?:задача|task|todo|сделать|правило|rule|идея|заметка|мысль|инсайт|знание|факт|ссылка|idea|note|knowledge|insight|link)\s*[:\-–—]\s*",
    re.I,
)


@dataclass
class ComposerResult:
    intent: Intent
    message: str
    material_id: str | None = None
    answer: str | None = None
    sources: list | None = None
    already_exists: bool = False
    items: list[dict] = field(default_factory=list)


def normalize_mode(mode: str | None) -> ComposerMode:
    key = (mode or "auto").strip().lower()
    return _MODE_ALIASES.get(key, "auto")  # type: ignore[return-value]


def strip_mode_prefix(text: str) -> tuple[str, ComposerMode | None]:
    """Optional /задача … prefix when mode is auto."""
    m = _SLASH_PREFIX.match(text or "")
    if not m:
        return (text or "").strip(), None
    return text[m.end() :].strip(), normalize_mode(m.group(1))


def extract_urls(text: str) -> list[str]:
    """Unique valid http(s) URLs in order of appearance (tracking tails stripped via hash)."""
    return extract_clean_urls(text)


def _url_paste_only(text: str, urls: list[str]) -> bool:
    """True when the paste is basically one or more links, not a long note with a URL."""
    if not urls:
        return False
    cleaned = (text or "").strip()
    if len(urls) == 1:
        return cleaned == urls[0] or (len(cleaned) < 280 and cleaned.startswith("http"))
    remainder = cleaned
    for u in urls:
        remainder = remainder.replace(u, " ")
    remainder = re.sub(r"[\s,;|]+", " ", remainder).strip()
    return len(remainder) < 40


def classify_intent(text: str) -> Intent:
    """Heuristic intent (URL / batch / search / note) for auto mode."""
    raw = text.strip()
    if not raw:
        return "note"

    urls = extract_urls(raw)
    if urls and _url_paste_only(raw, urls):
        return "url"

    if is_multi_item_batch(raw, mode="auto"):
        return "batch"

    if urls:
        units = split_intake_items(raw, mode="auto")
        if len(units) == 1 and units[0].kind == "url":
            return "url"

    if _EXPLICIT_ITEM_PREFIX_RE.match(raw):
        return "note"

    lower = raw.lower()
    if raw.endswith("?") or lower.startswith(QUESTION_START):
        return "search"

    if re.match(r"^про\s+\S+", lower) and len(raw) < 100:
        return "search"

    return "note"


def is_jailbreak_attempt(text: str) -> bool:
    return bool(JAILBREAK_RE.search(text.strip()))


def _entry_kind_for_mode(mode: ComposerMode) -> str:
    if mode == "task":
        return EntryKind.TASK.value
    if mode == "rule":
        return EntryKind.RULE.value
    return EntryKind.KNOWLEDGE.value


async def _maybe_requeue_failed(session: AsyncSession, material, already_exists: bool) -> None:
    if already_exists and getattr(material, "processing_status", None) == ProcessingStatus.FAILED.value:
        material.processing_status = ProcessingStatus.QUEUED.value
        material.processing_stage = None
        material.error_message = None
        await session.commit()


def _unwrap_created(out: Any) -> tuple[Any, bool]:
    material = getattr(out, "material", out)
    already_exists = bool(getattr(out, "already_exists", False))
    return material, already_exists


async def _enqueue_url(
    session: AsyncSession,
    url: str,
    *,
    entry_kind: str,
    user_id: str | int | None = None,
    chat_id: int | None = None,
    create_material_fn: Callable = create_material,
    enqueue_fn: Callable = enqueue_material,
) -> ComposerResult:
    try:
        source_type = classify_url(url)
    except UnsupportedSourceError as e:
        raise ValueError(str(e)) from e
    out = await create_material_fn(
        session,
        source_type=source_type,
        source_url=url,
        content_hash=url_sha256(url),
        entry_kind=entry_kind,
        user_id=user_id,
        chat_id=chat_id,
    )
    material, already_exists = _unwrap_created(out)
    will = needs_enqueue(material, already_exists)
    if will:
        await _maybe_requeue_failed(session, material, already_exists)
        await enqueue_fn(material.id)
    label = {
        EntryKind.TASK.value: "задача",
        EntryKind.RULE.value: "правило",
    }.get(entry_kind, source_type)
    if already_exists and not will:
        msg = "Уже в архиве"
    elif already_exists:
        msg = "Повторно в очереди"
    else:
        msg = f"{label} принят в очередь"
    return ComposerResult(
        intent="task" if entry_kind == EntryKind.TASK.value else ("rule" if entry_kind == EntryKind.RULE.value else "url"),
        message=msg,
        material_id=material.id,
        already_exists=already_exists,
        items=[{
            "id": material.id,
            "status": material.processing_status,
            "already_exists": already_exists,
        }],
    )


async def _enqueue_note(
    session: AsyncSession,
    text: str,
    *,
    entry_kind: str,
    user_id: str | int | None = None,
    chat_id: int | None = None,
    create_material_fn: Callable = create_material,
    enqueue_fn: Callable = enqueue_material,
) -> ComposerResult:
    out = await create_material_fn(
        session,
        source_type="note",
        note_text=text,
        content_hash=note_content_hash(text, entry_kind=entry_kind),
        title=text[:80],
        entry_kind=entry_kind,
        user_id=user_id,
        chat_id=chat_id,
    )
    material, already_exists = _unwrap_created(out)
    will = needs_enqueue(material, already_exists)
    if will:
        await _maybe_requeue_failed(session, material, already_exists)
        await enqueue_fn(material.id)
    if already_exists and not will:
        msg = "Уже в архиве"
    elif already_exists:
        msg = "Повторно в очереди"
    elif entry_kind == EntryKind.TASK.value:
        msg = "Задача принята в очередь"
    elif entry_kind == EntryKind.RULE.value:
        msg = "Правило принято в очередь"
    else:
        msg = "Заметка принята в очередь"
    intent: Intent = "task" if entry_kind == EntryKind.TASK.value else (
        "rule" if entry_kind == EntryKind.RULE.value else "note"
    )
    return ComposerResult(
        intent=intent,
        message=msg,
        material_id=material.id,
        already_exists=already_exists,
        items=[{
            "id": material.id,
            "status": material.processing_status,
            "already_exists": already_exists,
        }],
    )


async def enqueue_intake_units(
    session: AsyncSession,
    units: list[IntakeUnit],
    *,
    user_id: str | int | None = None,
    chat_id: int | None = None,
    create_material_fn: Callable = create_material,
    enqueue_fn: Callable = enqueue_material,
    enqueue_batch_fn: Callable | None = None,
) -> ComposerResult:
    """Create separate cards for every IntakeUnit and dispatch them via the paced batch queue."""
    if not units:
        raise ValueError("Empty input")

    if len(units) == 1:
        unit = units[0]
        if unit.kind == "url":
            return await _enqueue_url(
                session,
                unit.text,
                entry_kind=unit.entry_kind,
                user_id=user_id,
                chat_id=chat_id,
                create_material_fn=create_material_fn,
                enqueue_fn=enqueue_fn,
            )
        return await _enqueue_note(
            session,
            unit.text,
            entry_kind=unit.entry_kind,
            user_id=user_id,
            chat_id=chat_id,
            create_material_fn=create_material_fn,
            enqueue_fn=enqueue_fn,
        )

    items: list[dict] = []
    to_enqueue: list[tuple[str, str | None]] = []
    skipped_errors: list[str] = []

    for unit in units:
        if unit.kind == "url":
            try:
                source_type = classify_url(unit.text)
            except UnsupportedSourceError as e:
                skipped_errors.append(str(e))
                continue
            out = await create_material_fn(
                session,
                source_type=source_type,
                source_url=unit.text,
                content_hash=url_sha256(unit.text),
                entry_kind=unit.entry_kind,
                user_id=user_id,
                chat_id=chat_id,
            )
        else:
            source_type = "note"
            out = await create_material_fn(
                session,
                source_type="note",
                note_text=unit.text,
                content_hash=note_content_hash(unit.text, entry_kind=unit.entry_kind),
                title=unit.text[:80],
                entry_kind=unit.entry_kind,
                user_id=user_id,
                chat_id=chat_id,
            )

        material, already_exists = _unwrap_created(out)
        will = needs_enqueue(material, already_exists)
        if will:
            await _maybe_requeue_failed(session, material, already_exists)
            to_enqueue.append((material.id, source_type))
        items.append({
            "id": material.id,
            "status": material.processing_status,
            "already_exists": already_exists,
        })

    if not items:
        raise ValueError(skipped_errors[0] if skipped_errors else "Empty input")

    if len(to_enqueue) == 1:
        await enqueue_fn(to_enqueue[0][0])
    elif len(to_enqueue) > 1:
        if enqueue_batch_fn is not None:
            await enqueue_batch_fn(to_enqueue)
        elif enqueue_fn is enqueue_material:
            await enqueue_batch_materials(to_enqueue)
        else:
            for mid, _ in to_enqueue:
                await enqueue_fn(mid)

    existed = sum(1 for it in items if it["already_exists"])
    fresh_queued = len(to_enqueue)
    msg = f"Принято {len(items)}"
    if existed:
        msg += f" ({existed} уже были)"
    if fresh_queued:
        msg += f", в очереди {fresh_queued}"
    if skipped_errors:
        msg += f", пропущено {len(skipped_errors)}"
    return ComposerResult(
        intent="batch",
        message=msg,
        material_id=items[0]["id"],
        already_exists=existed == len(items) and len(items) > 0,
        items=items,
    )


async def _enqueue_urls(
    session: AsyncSession,
    urls: list[str],
    *,
    entry_kind: str,
    user_id: str | int | None = None,
    chat_id: int | None = None,
) -> ComposerResult:
    units = [IntakeUnit(kind="url", text=u, entry_kind=entry_kind) for u in urls]
    return await enqueue_intake_units(session, units, user_id=user_id, chat_id=chat_id)


async def run_composer(
    session: AsyncSession,
    text: str,
    *,
    mode: str | None = "auto",
    user_id: str | int | None = None,
    chat_id: int | None = None,
    scope_search: bool | None = None,
    create_material_fn: Callable = create_material,
    enqueue_fn: Callable = enqueue_material,
    enqueue_batch_fn: Callable | None = None,
    answer_question_fn: Callable = answer_question,
) -> ComposerResult:
    text = (text or "").strip()
    if not text:
        raise ValueError("Empty input")

    scope = (user_id is not None) if scope_search is None else bool(scope_search)
    if is_jailbreak_attempt(text):
        log.info("composer_refused", kind="jailbreak", chars=len(text))
        return ComposerResult(
            intent="refuse",
            message="Отклонено",
            answer=DEFAULT_REFUSE,
            sources=[],
        )

    resolved = normalize_mode(mode)
    body, slash_mode = strip_mode_prefix(text)
    if resolved == "auto" and slash_mode:
        resolved = slash_mode
        text = body
    elif resolved != "auto" and slash_mode:
        text = body or text

    if not text:
        raise ValueError("Empty input")

    async def _run_search(query: str) -> ComposerResult:
        if scope:
            answer, materials = await answer_question_fn(
                session, query, user_id=str(user_id), scope_user=True
            )
        else:
            answer, materials = await answer_question_fn(session, query)
        return ComposerResult(
            intent="search",
            message="Ответ по базе",
            answer=answer,
            sources=materials,
        )

    if resolved == "ask":
        return await _run_search(text)

    if resolved in {"task", "rule", "knowledge"}:
        units = split_intake_items(text, mode=resolved)
        return await enqueue_intake_units(
            session,
            units,
            user_id=user_id,
            chat_id=chat_id,
            create_material_fn=create_material_fn,
            enqueue_fn=enqueue_fn,
            enqueue_batch_fn=enqueue_batch_fn,
        )

    # auto mode: split first so multi-link / multi-task / mixed pastes never collapse or misclassify as search
    units = split_intake_items(text, mode="auto")
    if len(units) > 1:
        return await enqueue_intake_units(
            session,
            units,
            user_id=user_id,
            chat_id=chat_id,
            create_material_fn=create_material_fn,
            enqueue_fn=enqueue_fn,
            enqueue_batch_fn=enqueue_batch_fn,
        )

    if len(units) == 1 and units[0].kind == "url":
        return await enqueue_intake_units(
            session,
            units,
            user_id=user_id,
            chat_id=chat_id,
            create_material_fn=create_material_fn,
            enqueue_fn=enqueue_fn,
            enqueue_batch_fn=enqueue_batch_fn,
        )

    if classify_intent(text) == "search":
        return await _run_search(text)

    return await enqueue_intake_units(
        session,
        units,
        user_id=user_id,
        chat_id=chat_id,
        create_material_fn=create_material_fn,
        enqueue_fn=enqueue_fn,
        enqueue_batch_fn=enqueue_batch_fn,
    )
