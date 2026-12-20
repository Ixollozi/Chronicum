from __future__ import annotations

from typing import Any

SUMMARY_MAX = 280
TAG_CAP = 200
SEARCH_SOURCE_CAP = 5

SUMMARY_FIELDS = (
    "id",
    "title",
    "source_type",
    "entry_kind",
    "source_url",
    "summary",
    "main_idea",
    "category",
    "tags",
    "usefulness_score",
    "processing_status",
    "processing_stage",
    "trust_level",
    "analysis_confidence",
    "fact_check",
    "fact_check_note",
    "created_at",
)

CARD_EXTRA_FIELDS = (
    "digest",
    "key_ideas",
    "practical_takeaways",
    "tools",
    "technologies",
    "links",
    "code_blocks",
    "usefulness_reason",
    "detailed_explanation",
    "objective_evaluation",
    "ai_opinion",
    "error_message",
    "duration_seconds",
    "has_audio",
    "key_moments",
)

TEACH_FIELDS = (
    "id",
    "title",
    "trust_level",
    "analysis_confidence",
    "fact_check",
    "fact_check_note",
    "summary",
    "main_idea",
    "digest",
    "detailed_explanation",
    "tools",
    "links",
    "key_moments",
    "code_blocks",
    "source_url",
    "created_at",
)

FULL_DROP = ("usage_tokens_in", "usage_tokens_out", "usage_audio_seconds")


def clip(value: Any, limit: int = SUMMARY_MAX) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def list_card(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "title": item.get("title"),
        "score": item.get("usefulness_score"),
        "status": item.get("processing_status"),
        "category": item.get("category"),
        "tags": item.get("tags") or [],
        "source_type": item.get("source_type"),
        "entry_kind": item.get("entry_kind") or "knowledge",
        "created_at": item.get("created_at"),
        "summary": clip(item.get("summary") or item.get("main_idea")),
        "trust_level": item.get("trust_level"),
        "fact_check": item.get("fact_check"),
        "fact_check_note": item.get("fact_check_note"),
    }


def search_payload(data: dict[str, Any]) -> dict[str, Any]:
    # Server returns only cards that pass the relevance threshold; still cap what the agent sees.
    raw = data.get("sources") or []
    sources = [list_card(s) for s in raw[:SEARCH_SOURCE_CAP]]
    return {
        "answer": data.get("answer") or "",
        "sources": sources,
        "sources_total": len(raw),
    }


MCP_SAFE = "mcp_safe"

# Fields that carry the teaching content. They are withheld unless trust_level is mcp_safe.
TEACH_GATED_FIELDS = ("digest", "detailed_explanation", "tools", "links", "key_moments", "code_blocks")


def trust_allows_teach(detail: dict[str, Any]) -> bool:
    return (detail.get("trust_level") or "") == MCP_SAFE


def _trust_warning(detail: dict[str, Any]) -> str:
    level = detail.get("trust_level") or "unknown"
    return (
        f"trust_level={level}: this material is not verified for teaching. "
        "Warn the user, do not present it as checked, and do not invent missing links or tools."
    )


def project_material(detail: dict[str, Any], level: str) -> dict[str, Any]:
    level = (level or "card").lower().strip()
    if level not in {"summary", "card", "teach", "full"}:
        raise ValueError("level must be summary, card, teach, or full")

    if level == "teach":
        out = {k: detail.get(k) for k in TEACH_FIELDS}
        out["summary"] = clip(out.get("summary"), 600)
        out["main_idea"] = clip(out.get("main_idea"), 600)
        if not trust_allows_teach(detail):
            # Enforced here, not only in the instructions: the model never gets the teaching body.
            for key in TEACH_GATED_FIELDS:
                out.pop(key, None)
            out["teach_blocked"] = True
            out["warning"] = _trust_warning(detail)
        return out

    out: dict[str, Any] = {k: detail.get(k) for k in SUMMARY_FIELDS}
    out["summary"] = clip(out.get("summary"), 600 if level != "summary" else SUMMARY_MAX)
    out["main_idea"] = clip(out.get("main_idea"), 600 if level != "summary" else SUMMARY_MAX)
    if not trust_allows_teach(detail):
        out["trust_warning"] = _trust_warning(detail)

    if level == "summary":
        return out

    for key in CARD_EXTRA_FIELDS:
        if key in detail:
            out[key] = detail.get(key)

    if level == "full":
        for key, value in detail.items():
            if key in FULL_DROP or key in out:
                continue
            out[key] = value
        out["raw_text"] = detail.get("raw_text")
    return out


TAXONOMY_DEFAULT_LIMIT = 80


def filter_tags(tags: list[Any], *, status: str | None = None, q: str | None = None) -> list[Any]:
    """Filter by status (None = all) and case-insensitive name substring; approved tags sort first."""
    out = []
    needle = (q or "").strip().lower()
    for t in tags:
        if not isinstance(t, dict):
            continue
        if status and str(t.get("status") or "").lower() != status:
            continue
        if needle and needle not in str(t.get("name") or "").lower():
            continue
        out.append(t)
    out.sort(key=lambda t: (str(t.get("status") or "").lower() != "approved", str(t.get("name") or "").lower()))
    return out


def taxonomy_payload(
    categories: list[Any],
    tags: list[Any],
    *,
    status: str | None = None,
    q: str | None = None,
    limit: int = TAXONOMY_DEFAULT_LIMIT,
) -> dict[str, Any]:
    matched = filter_tags(tags, status=status, q=q)
    cap = max(1, min(int(limit or TAXONOMY_DEFAULT_LIMIT), TAG_CAP))
    return {
        "categories": categories,
        "tags": matched[:cap],
        "tags_total": len(matched),
        "tags_truncated": len(matched) > cap,
        "filter": {"status": status or "all", "q": q or ""},
    }
