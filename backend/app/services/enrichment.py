"""On-demand digest / explain / evaluate + helpers after primary card."""

from __future__ import annotations

import re

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import _extract_json, compact_text_for_llm, with_llm_fallback
from app.models import Material


def _format_links_compact(links: list | None) -> str:
    items: list[str] = []
    for item in links or []:
        if isinstance(item, dict):
            u = str(item.get("url") or "").strip()
            t = str(item.get("title") or "").strip()
            if u:
                items.append(f"{u} ({t})" if t else u)
        elif isinstance(item, str) and item.strip():
            items.append(item.strip())
    return "; ".join(items[:15])


def _format_moments_compact(moments: list | None) -> str:
    lines: list[str] = []
    for km in (moments or [])[:8]:
        if not isinstance(km, dict):
            continue
        ts = km.get("t_sec")
        ts_str = f"[{int(ts)//60}:{int(ts)%60:02d}] " if isinstance(ts, (int, float)) else ""
        cap = str(km.get("caption") or "").strip()[:140]
        quote = str(km.get("quote") or "").strip()[:120]
        why = str(km.get("why") or "").strip()[:100]
        piece = " — ".join(p for p in (cap, quote, why) if p)
        if piece:
            lines.append(f"{ts_str}{piece}")
    return "\n".join(lines)


def _material_context(m: Material, *, for_teacher: bool = False, mode: str | None = None) -> str:
    """Compact structured card context for enrichment (omits empty fields and verbose repr)."""
    eff_mode = mode or ("teacher" if for_teacher else "default")
    parts: list[str] = [f"Title: {m.title or ''} ({m.source_type})"]
    if m.source_url:
        parts.append(f"URL: {m.source_url}")
    if m.summary:
        parts.append(f"Summary: {m.summary}")
    if m.main_idea:
        parts.append(f"Main idea: {m.main_idea}")
    if m.digest:
        parts.append(f"Digest:\n{m.digest}")
    if m.key_ideas:
        ideas = "; ".join(str(x).strip() for x in m.key_ideas if str(x).strip())
        if ideas:
            parts.append(f"Key ideas: {ideas}")
    if m.practical_takeaways:
        tips = "; ".join(str(x).strip() for x in m.practical_takeaways if str(x).strip())
        if tips:
            parts.append(f"Takeaways: {tips}")
    if m.tools:
        parts.append(f"Tools (allowed): {', '.join(str(t) for t in m.tools if t)}")
    links_str = _format_links_compact(m.links)
    if links_str:
        parts.append(f"Links (allowed): {links_str}")
    if m.usefulness_score is not None:
        reason = f" — {m.usefulness_reason}" if m.usefulness_reason else ""
        parts.append(f"Score: {m.usefulness_score}{reason}")

    if for_teacher or eff_mode == "teacher":
        moments_str = _format_moments_compact(getattr(m, "key_moments", None))
        if moments_str:
            parts.append(f"Moments:\n{moments_str}")
        parts.append("STRICT: cite ONLY tools/URLs/steps above; never invent.")
    else:
        raw_cap = 2200 if eff_mode == "evaluate" else 5500
        ocr_cap = 800 if eff_mode == "evaluate" else 1800
        compacted_raw = compact_text_for_llm(
            m.raw_text or "",
            max_chars=raw_cap,
            max_ocr_chars=ocr_cap,
        )
        if compacted_raw:
            parts.append(f"Source:\n{compacted_raw}")
    return "\n".join(parts)


def _ground_explanation(text: str, material: Material) -> str:
    """Drop explanation lines/paragraphs that invent entities outside card/links/raw_text."""
    from urllib.parse import urlparse

    from app.services.grounding import (
        GroundingContext,
        _token_grounded,
        _tokens,
        entity_grounded,
        extract_entities,
        norm,
    )
    from app.services.resources import digest_lines

    ctx = GroundingContext.from_raw(material.raw_text or "")
    allowed_phrases: set[str] = set()
    allowed_tokens: set[str] = set(ctx.full_tokens)

    def _register_text(value: str | None) -> None:
        raw = (value or "").strip()
        if not raw:
            return
        for ent in extract_entities(raw):
            en = norm(ent)
            if en:
                allowed_phrases.add(en)
                allowed_tokens.update(t for t in _tokens(en) if len(t) >= 3)
        allowed_tokens.update(t for t in _tokens(raw) if len(t) >= 3)

    def _register_url(raw_url: str | None) -> None:
        u = (raw_url or "").strip()
        if not u:
            return
        un = norm(u)
        allowed_phrases.add(un)
        try:
            parsed = urlparse(u)
            host = norm(parsed.hostname or "")
            if host:
                allowed_phrases.add(host)
                bare = host[4:] if host.startswith("www.") else host
                allowed_phrases.add(bare)
                allowed_tokens.add(host)
                allowed_tokens.add(bare)
                for part in re.split(r"[.-]+", bare):
                    if len(part) >= 3:
                        allowed_tokens.add(part)
            for seg in re.split(r"[/._-]+", norm(parsed.path or "")):
                if len(seg) >= 3:
                    allowed_tokens.add(seg)
        except Exception:
            pass

    for t in material.tools or []:
        tn = norm(t or "")
        if tn:
            allowed_phrases.add(tn)
            allowed_tokens.add(tn)
            allowed_tokens.update(tok for tok in _tokens(tn) if len(tok) >= 3)

    _register_url(getattr(material, "source_url", None))
    for item in material.links or []:
        if isinstance(item, dict):
            _register_url(item.get("url"))
            _register_text(item.get("title"))
        elif isinstance(item, str):
            _register_url(item)

    _register_text(getattr(material, "title", None))
    _register_text(getattr(material, "summary", None))
    _register_text(getattr(material, "main_idea", None))
    for line in digest_lines(material.digest or ""):
        _register_text(line)
    for idea in getattr(material, "key_ideas", None) or []:
        _register_text(str(idea))
    for tip in getattr(material, "practical_takeaways", None) or []:
        _register_text(str(tip))

    def _ent_ok(ent: str) -> bool:
        en = norm(ent)
        if len(en) < 4:
            return True
        if en in allowed_phrases or en in allowed_tokens:
            return True
        if entity_grounded(ent, ctx, blob="full"):
            return True
        toks = [t for t in _tokens(en) if len(t) >= 3 and not t.isdigit()]
        if toks and all(_token_grounded(t, allowed_tokens) for t in toks):
            return True
        return False

    def _segment_ok(seg: str) -> bool:
        from app.services.processing import is_cta_sentence

        if is_cta_sentence(seg):
            return False
        return all(_ent_ok(ent) for ent in extract_entities(seg))

    _LIST_OR_TABLE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|\|)")
    _HEADING_OR_RULE = re.compile(r"^\s*(?:#{1,6}\s+|---+|\*\*\*+|___+)\s*$")

    kept: list[str] = []
    for block in re.split(r"\n{2,}", (text or "").strip()):
        stripped = block.strip()
        if not stripped:
            continue
        lines = stripped.splitlines()
        if len(lines) == 1 and (_HEADING_OR_RULE.match(stripped) or stripped.startswith("#")):
            kept.append(stripped)
            continue
        if len(lines) > 1 and any(_LIST_OR_TABLE.match(ln) for ln in lines):
            kept_lines: list[str] = []
            for ln in lines:
                s = ln.strip()
                if not s:
                    continue
                if re.fullmatch(r"\|[\s:|-]+\|", s) or s.startswith("#"):
                    kept_lines.append(ln)
                    continue
                if _segment_ok(ln):
                    kept_lines.append(ln)
            # Drop orphan table header+separator if all data rows were dropped
            non_sep = [ln for ln in kept_lines if not re.fullmatch(r"\|[\s:|-]+\|", ln.strip())]
            if len(non_sep) == 1 and non_sep[0].strip().startswith("|"):
                kept_lines = []
            if kept_lines:
                kept.append("\n".join(kept_lines))
            continue
        if _segment_ok(stripped):
            kept.append(stripped)
        elif len(lines) > 1:
            kept_lines = [ln for ln in lines if ln.strip() and _segment_ok(ln)]
            if kept_lines:
                kept.append("\n".join(kept_lines))

    return "\n\n".join(kept) if kept else (text or "").strip()


async def rebuild_digest(session: AsyncSession, material: Material) -> Material:
    from app.services.quotas import llm_user_scope

    system = (
        "Create an ultra-short plain-text digest (source language, usually Russian): "
        "3-6 concrete bullets, ≤800 chars, no intro, no CTA/subscribe fluff."
    )
    user = _material_context(material, mode="digest")

    async def _run(client):
        return await client.complete_text(system, user)

    with llm_user_scope(getattr(material, "user_id", None)):
        text = await with_llm_fallback(session, _run)
    if "digest" not in set(material.locked_fields or []):
        from app.services.processing import is_cta_sentence
        from app.services.resources import ground_digest_lines

        cleaned_lines = [ln for ln in (text or "").strip().splitlines() if not is_cta_sentence(ln)]
        material.digest = ground_digest_lines(
            "\n".join(cleaned_lines), tools=list(material.tools or []), raw_text=material.raw_text
        )
    await session.commit()
    await session.refresh(material)
    return material


async def build_explanation(session: AsyncSession, material: Material) -> Material:
    from app.services.quotas import llm_user_scope

    system = (
        "Clear teacher (Russian if source is Russian). Markdown only (## headings, lists, **bold**, fenced code). "
        "Sections: ## Суть, ## Шаги, ## Зачем, ## Как применить, ## Ограничения, ## Источники. "
        "Cite ONLY URLs from Links and tools/steps present above; no JSON wrapper."
    )
    user = _material_context(material, for_teacher=True)

    async def _run(client):
        return await client.complete_text(system, user)

    with llm_user_scope(getattr(material, "user_id", None)):
        text = await with_llm_fallback(session, _run)
    material.detailed_explanation = _ground_explanation((text or "").strip(), material)
    await session.commit()
    await session.refresh(material)
    return material


async def build_evaluation(session: AsyncSession, material: Material) -> Material:
    from app.services.quotas import llm_user_scope

    system = (
        "Objective evaluation (Russian if source is Russian). Return ONLY valid JSON (no markdown): "
        '{"pros":["..."],"cons":["..."],"risks":["..."],"best_for":"...","verdict":"...","score_agreement":1-10}'
    )
    user = _material_context(material, mode="evaluate")

    async def _run(client):
        raw = await client.complete_text(system, user)
        return _extract_json(raw)

    with llm_user_scope(getattr(material, "user_id", None)):
        data = await with_llm_fallback(session, _run)
    material.objective_evaluation = data
    await session.commit()
    await session.refresh(material)
    return material
