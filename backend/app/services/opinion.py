"""Gemini Google Search grounding — AI opinion on a material."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.logging_setup import get_logger
from app.models import Material
from app.services.key_pool import acquire_keys, mark_key_result
from app.services.quotas import llm_user_scope

log = get_logger(__name__)


async def build_opinion(session: AsyncSession, material: Material) -> Material:
    mat_uid = getattr(material, "user_id", None)
    with llm_user_scope(mat_uid):
        keys = await acquire_keys(
            session, "google", user_id=mat_uid, charge_quota=True
        )
        if not keys:
            raise ValueError("Добавь Gemini (Google) ключ в Настройках — мнение требует Google Search grounding")

    settings = get_settings()
    ctx_lines = [f"Заголовок: {material.title} ({material.source_type})"]
    if material.source_url:
        ctx_lines.append(f"URL: {material.source_url}")
    if material.main_idea:
        ctx_lines.append(f"Идея: {material.main_idea}")
    body_summary = (material.digest or material.summary or "").strip()
    if body_summary:
        ctx_lines.append(f"Выжимка:\n{body_summary[:800]}")
    if material.usefulness_score is not None:
        ctx_lines.append(f"Оценка: {material.usefulness_score}/10 — {(material.usefulness_reason or '')[:200]}")
    if material.key_ideas:
        ideas = "; ".join(str(x).strip() for x in material.key_ideas[:5] if str(x).strip())
        if ideas:
            ctx_lines.append(f"Тезисы: {ideas[:400]}")

    prompt = (
        "Независимый аналитик. Сверь факты через поиск и дай сжатое мнение (Markdown, русский, ## заголовки):\n"
        "1) Вердикт 2) Подтверждено извне 3) Ограничения/риски 4) Кому полезно 5) Итог + ссылки на источники.\n\n"
        + "\n".join(ctx_lines)
    )

    last_err: Exception | None = None
    text = ""
    sources: list[str] = []

    for pk in keys:
        try:
            text, sources = await asyncio.to_thread(_gemini_grounded, pk.api_key, settings.google_ai_model, prompt)
            await mark_key_result(session, pk.id, ok=True)
            break
        except Exception as e:
            last_err = e
            await mark_key_result(session, pk.id, ok=False, error=str(e)[:300])
            log.warning("opinion_key_failed", key_id=pk.id, error=str(e)[:200])
            continue
    else:
        raise RuntimeError(f"Gemini opinion failed: {last_err}")

    material.ai_opinion = text
    material.ai_opinion_sources = sources
    material.ai_opinion_at = datetime.now(timezone.utc)
    await session.commit()
    await session.refresh(material)
    return material


def _gemini_grounded(api_key: str, model_name: str, prompt: str) -> tuple[str, list[str]]:
    import google.generativeai as genai

    from app.ai import _GEMINI_LOCK

    with _GEMINI_LOCK:
        genai.configure(api_key=api_key)

        # Gemini 2.x Google Search tool; fall back if unsupported
        tools: list | None
        try:
            tools = [{"google_search": {}}]
            model = genai.GenerativeModel(model_name=model_name, tools=tools)
        except Exception:
            try:
                tools = [{"google_search_retrieval": {}}]
                model = genai.GenerativeModel(model_name=model_name, tools=tools)
            except Exception:
                model = genai.GenerativeModel(model_name=model_name)

        resp = model.generate_content(prompt, generation_config={"max_output_tokens": 1400})
    text = (getattr(resp, "text", None) or "").strip()
    sources: list[str] = []

    try:
        # grounding metadata if present
        cands = getattr(resp, "candidates", None) or []
        for c in cands:
            meta = getattr(c, "grounding_metadata", None) or getattr(c, "groundingMetadata", None)
            if not meta:
                continue
            chunks = getattr(meta, "grounding_chunks", None) or getattr(meta, "groundingChunks", None) or []
            for ch in chunks:
                web = getattr(ch, "web", None)
                if web:
                    uri = getattr(web, "uri", None) or getattr(web, "url", None)
                    title = getattr(web, "title", None) or ""
                    if uri:
                        sources.append(f"{title} {uri}".strip())
            supports = getattr(meta, "search_entry_point", None)
            if supports and hasattr(supports, "rendered_content"):
                pass
    except Exception as e:
        log.warning("grounding_parse_failed", error=str(e)[:200])

    if not text:
        raise RuntimeError("Empty Gemini response")
    return text, sources
