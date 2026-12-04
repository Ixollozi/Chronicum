"""Image description via vision models (Gemini preferred, Groq vision optional)."""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import re
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)


def _extract_json_obj(text: str) -> dict[str, Any]:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            return data
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        data = json.loads(match.group(0))
        if isinstance(data, dict):
            return data
    return {}


_PLACEHOLDER_KEYS = frozenset({"replace_me", "changeme", "xxx", "none", "null"})


def _valid_key(raw: str | None) -> str:
    k = (raw or "").strip()
    if not k or k.lower() in _PLACEHOLDER_KEYS:
        return ""
    return k


async def _resolve_provider_keys(provider: str, settings: Settings, session=None) -> list[str]:
    """Collect candidate API keys from .env settings and DB key_pool (deduplicated)."""
    keys: list[str] = []
    seen: set[str] = set()
    env_key = _valid_key(
        settings.google_ai_api_key if provider == "google" else settings.groq_api_key
    )
    if env_key:
        keys.append(env_key)
        seen.add(env_key)
    if session is not None:
        try:
            from app.services.key_pool import acquire_keys

            pooled = await acquire_keys(session, provider)
            for pk in pooled:
                k = _valid_key(getattr(pk, "api_key", ""))
                if k and k not in seen:
                    keys.append(k)
                    seen.add(k)
        except Exception as e:
            log.debug("vision_key_pool_lookup_failed", provider=provider, error=str(e)[:160])
    return keys


async def _run_vision_prompt(
    path: str,
    prompt: str,
    *,
    settings: Settings | None = None,
    session=None,
    max_tokens: int = 900,
    log_tag: str = "vision",
) -> str:
    settings = settings or get_settings()
    p = Path(path)
    if not p.exists():
        return ""

    for gkey in await _resolve_provider_keys("google", settings, session=session):
        try:
            out = await _gemini_prompted(path, settings, prompt, max_tokens=max_tokens, api_key=gkey)
            if out:
                return out
        except Exception as e:
            log.warning(f"gemini_{log_tag}_failed", error=str(e)[:300])

    for qkey in await _resolve_provider_keys("groq", settings, session=session):
        try:
            out = await _groq_prompted(path, settings, prompt, max_tokens=max_tokens, api_key=qkey)
            if out:
                return out
        except Exception as e:
            log.warning(f"groq_{log_tag}_failed", error=str(e)[:300])
            # Model deprecated/not found (404) affects every key on this provider — stop retrying
            if "404" in str(e) or "model_not_found" in str(e).lower():
                break

    return ""


async def describe_image(path: str, settings: Settings | None = None, *, session=None) -> str:
    return await _run_vision_prompt(
        path,
        "Concisely describe this image for a knowledge base: visible text, UI labels, diagrams, main idea. "
        "Use visible text language, else Russian.",
        settings=settings,
        session=session,
        max_tokens=700,
        log_tag="vision",
    )


async def analyze_moment_frame(
    path: str,
    *,
    t_sec: float,
    spoken_context: str = "",
    settings: Settings | None = None,
    session=None,
) -> dict[str, Any]:
    """Structured screenshot analysis for key moments."""
    settings = settings or get_settings()
    prompt = (
        f"Кадр видео ({t_sec:.1f}s). Речь рядом: {(spoken_context or '—')[:600]}\n"
        'Верни ТОЛЬКО JSON (русский): {"caption":"что на экране (UI/схема/шаги/текст)",'
        '"why":"зачем полезен","when_to_apply":"когда применять","visible_text":"текст с экрана","quality":1-5,"junk":false}\n'
        "junk=true ТОЛЬКО для голого логотипа/заставки/CTA/размытия без UI. "
        "Титры шагов (#1/#4), списки брендов/сайтов, UI и формулы — junk=false."
    )

    raw = await _run_vision_prompt(
        path,
        prompt,
        settings=settings,
        session=session,
        max_tokens=900,
        log_tag="moment_vision",
    )

    data = _extract_json_obj(raw) if raw else {}
    caption = str(data.get("caption") or "").strip()
    why = str(data.get("why") or "").strip()
    when = str(data.get("when_to_apply") or "").strip()
    visible = str(data.get("visible_text") or "").strip()
    try:
        quality = int(data.get("quality") or 0)
    except (TypeError, ValueError):
        quality = 0
    junk = bool(data.get("junk"))
    junk_hints = ("логотип автора", "заставк", "intro cta", "outro", "thumbnail", "обложк", "эндкард", "end card")
    keep_hints = ("#", "шаг", "envato", "pexels", "storyblocks", "premiere", "davinci", "список", "для сток")
    blob = f"{caption} {why} {visible}".lower()
    if any(h in blob for h in keep_hints):
        junk = False
    elif any(h in blob for h in junk_hints) and quality <= 3:
        junk = True
    if not caption and raw and not data:
        caption = raw.strip()[:400]
    if visible and caption and visible.lower() not in caption.lower():
        caption = f"{caption} «{visible[:120]}»".strip()
    return {
        "caption": caption[:400],
        "why": why[:400],
        "when_to_apply": when[:300],
        "visible_text": visible[:500],
        "quality": quality,
        "junk": junk,
    }


async def extract_visible_urls(
    path: str, settings: Settings | None = None, *, session=None
) -> list[str]:
    """Read exact URLs (browser bars, on-screen links) from a frame.

    Returns only URLs literally visible — empty list when none/unavailable.
    """
    prompt = (
        "Extract ALL clearly visible URLs/domains (address bar, tabs, on-screen text) verbatim, "
        "including owner/repo paths. Never guess unreadable parts. "
        'Return ONLY JSON: {"urls":["..."]}.'
    )
    raw = await _run_vision_prompt(
        path,
        prompt,
        settings=settings,
        session=session,
        max_tokens=900,
        log_tag="url_vision",
    )
    data = _extract_json_obj(raw) if raw else {}
    out: list[str] = []
    for u in data.get("urls") or []:
        s = str(u or "").strip()
        if s and re.search(r"[a-z0-9-]+\.[a-z]{2,}(/\S*)?$", s, re.I) and " " not in s:
            if s not in out:
                out.append(s)
    return out[:5]


async def transcribe_image_text(
    path: str, settings: Settings | None = None, *, session=None
) -> str:
    """Full visible-text transcription of a slide/screenshot via vision model."""
    prompt = (
        "Transcribe ALL visible text verbatim line-by-line (original language), "
        "including headings, tools, numbers, and exact URLs. Plain text only, no commentary."
    )
    return await _run_vision_prompt(
        path,
        prompt,
        settings=settings,
        session=session,
        max_tokens=900,
        log_tag="transcribe",
    )


async def _gemini_describe(path: str, settings: Settings) -> str:
    return await _gemini_prompted(
        path,
        settings,
        "Concisely describe this image for a knowledge base: visible text, UI labels, diagrams, main idea. "
        "Use visible text language, else Russian.",
        max_tokens=700,
    )


async def _gemini_prompted(
    path: str,
    settings: Settings,
    prompt: str,
    *,
    max_tokens: int = 900,
    api_key: str | None = None,
) -> str:
    import google.generativeai as genai

    key = (api_key or settings.google_ai_api_key or "").strip()

    def _run() -> str:
        genai.configure(api_key=key)
        model = genai.GenerativeModel(settings.google_ai_model)
        data = Path(path).read_bytes()
        mime = mimetypes.guess_type(path)[0] or "image/jpeg"
        resp = model.generate_content(
            [
                prompt,
                {"mime_type": mime, "data": data},
            ],
            generation_config={"max_output_tokens": max_tokens},
        )
        return (getattr(resp, "text", None) or "").strip()

    return await asyncio.to_thread(_run)


async def _groq_describe(path: str, settings: Settings) -> str:
    return await _groq_prompted(
        path,
        settings,
        "Concisely describe this image for a knowledge base: visible text, UI labels, diagrams, main idea. "
        "Use visible text language, else Russian.",
        max_tokens=700,
    )


async def _groq_prompted(
    path: str,
    settings: Settings,
    prompt: str,
    *,
    max_tokens: int = 900,
    api_key: str | None = None,
) -> str:
    from groq import AsyncGroq

    mime = mimetypes.guess_type(path)[0] or "image/jpeg"
    b64 = base64.b64encode(Path(path).read_bytes()).decode("ascii")
    client = AsyncGroq(api_key=(api_key or settings.groq_api_key or "").strip())
    model = getattr(settings, "groq_vision_model", None) or "meta-llama/llama-4-maverick-17b-128e-instruct"
    resp = await client.chat.completions.create(
        model=model,
        temperature=0.2,
        max_tokens=max_tokens,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{mime};base64,{b64}"},
                    },
                ],
            }
        ],
    )
    return (resp.choices[0].message.content or "").strip()
