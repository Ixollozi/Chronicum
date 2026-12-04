"""Weak-card filtering for answer_question().

A card is "weak" when `Material.trust_level == "weak"` (set by `services/trust.py`:
unverified / contradictory / low-confidence analysis). Such cards must not silently become
evidence for an answer, but dropping the *best* match of a query is just as bad: a short post
or an OCR carousel is often weak by construction yet exactly what the user asked for.

So up to `MAX_UNVERIFIED_HITS` weak cards that are highly relevant are kept and flagged
`unverified`; the answer prompt and footer then say so explicitly.
"""

from __future__ import annotations

from typing import Any

ANSWER_HIT_LIMIT = 8
# Over-fetch so dropping weak cards still leaves up to ANSWER_HIT_LIMIT good ones.
ANSWER_FETCH_LIMIT = 16

MAX_UNVERIFIED_HITS = 2
# Embedding agreement strong enough to trust relevance despite a weak trust level.
UNVERIFIED_MIN_SIM = 0.7
# Lexical rescue: the card must be among the best lexical matches and confirm most query terms.
UNVERIFIED_LEX_TOP = 3
UNVERIFIED_MIN_COVERAGE = 0.75
# Below this analysis confidence the card is too unreliable to quote even as "unverified".
UNVERIFIED_MIN_CONFIDENCE = 0.2
# A purely lexical rescue also needs a minimally trustworthy analysis.
UNVERIFIED_LEX_MIN_CONFIDENCE = 0.3


def is_weak(material: Any) -> bool:
    return str(getattr(material, "trust_level", "") or "").strip().lower() == "weak"


def _is_highly_relevant(hit: Any) -> bool:
    material = getattr(hit, "material", hit)
    conf = getattr(material, "analysis_confidence", None)
    conf = 0.0 if conf is None else float(conf)
    if conf < UNVERIFIED_MIN_CONFIDENCE:
        return False
    if float(getattr(hit, "sim", 0.0) or 0.0) >= UNVERIFIED_MIN_SIM:
        return True
    lex_pos = getattr(hit, "lex_pos", None)
    return bool(
        lex_pos is not None
        and lex_pos <= UNVERIFIED_LEX_TOP
        and float(getattr(hit, "coverage", 0.0) or 0.0) >= UNVERIFIED_MIN_COVERAGE
        and conf >= UNVERIFIED_LEX_MIN_CONFIDENCE
    )


def filter_weak_hits(hits: list[Any], *, limit: int = ANSWER_HIT_LIMIT) -> tuple[list[Any], list[Any]]:
    """Split hits into (kept, dropped_weak). Order is preserved; `kept` is cut to `limit`.

    Weak hits that are highly relevant (see module doc) stay in `kept` with `unverified=True`.
    """
    rescued: set[int] = set()
    for idx, hit in enumerate(hits):
        if len(rescued) >= MAX_UNVERIFIED_HITS:
            break
        if is_weak(getattr(hit, "material", hit)) and _is_highly_relevant(hit):
            rescued.add(idx)

    kept: list[Any] = []
    dropped: list[Any] = []
    for idx, hit in enumerate(hits):
        if not is_weak(getattr(hit, "material", hit)):
            kept.append(hit)
        elif idx in rescued:
            try:
                hit.unverified = True
            except AttributeError:
                pass
            kept.append(hit)
        else:
            dropped.append(hit)
    kept = kept[: max(0, limit)]
    return kept, dropped


def is_unverified_hit(hit: Any) -> bool:
    return bool(getattr(hit, "unverified", False))


def format_unverified_note(hits: list[Any]) -> str:
    """Footer for answers that lean on weak-but-relevant cards ('' when there are none)."""
    items = [
        f"[{i}] {getattr(h, 'material', h).title}"
        for i, h in enumerate(hits, 1)
        if is_unverified_hit(h)
    ]
    if not items:
        return ""
    return (
        "Не проверено: " + "; ".join(items) + ". Карточки помечены как слабые "
        "(источники не подтверждены или анализ ненадёжен), поэтому сверь детали с оригиналом."
    )


def format_only_weak_message(dropped: list[Any], *, max_items: int = 5) -> str:
    lines = [
        "Нашёл только слабые карточки (источники не подтверждены или анализ ненадёжен), "
        "поэтому не строю по ним ответ.",
        "Проверь и обнови их, затем повтори вопрос:",
    ]
    for hit in dropped[:max_items]:
        m = getattr(hit, "material", hit)
        lines.append(f"- {m.title} — id={m.id}")
    if len(dropped) > max_items:
        lines.append(f"…и ещё {len(dropped) - max_items}.")
    return "\n".join(lines)
