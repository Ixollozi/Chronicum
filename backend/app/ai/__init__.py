from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from typing import Any

from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from app.ai.schemas import KnowledgeCard, LLMResult, TranscribeResult, TranscriptSegment
from app.config import Settings, get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

CARD_JSON_SCHEMA_HINT = """Return ONLY valid JSON (no markdown fences):
{"title":"string","summary":"2-3 factual sentences (what it is/does); NO CTA/promo («напиши в комментариях», «попробуй»), NO step list","main_idea":"1 thesis why worth saving","digest":"3-7 actionable bullets (\\n), ≤800 chars, tools/sites ONLY if in source","key_ideas":["2-4 principles ≠ digest"],"practical_takeaways":["do X via Y with concrete tool"],"tools":["≤8 real apps verbatim from source"],"technologies":["..."],"links":[{"url":"https://...","title":"RU label","source":"llm"}],"code_blocks":[{"title":"RU label","language":"python|javascript|bash|css|sql|text","code":"≤40 lines from source"}],"claims":["3-7 коротких фактов из ЭТОГО текста, каждый ≤15 слов"],"self_conflict":"пусто, или одна фраза, где текст противоречит сам себе","category":"EXACT match or \"\"","tags":["2-5 specific topic/tool tags from THIS text"],"usefulness_signals":{"actionability":3,"novelty":3,"specificity":3,"reuse_likelihood":3,"personal_fit":3},"usefulness_score":5,"usefulness_reason":"коротко: самый сильный и самый слабый фактор"}

Rules:
- Anti-dup: main_idea ≠ summary ≠ digest ≠ key_ideas.
- Grounding: ONLY facts, tools, numbers, versions, code from text/OCR/SCREEN RESOURCES. Never invent workflows/numbers.
- Links: verbatim URLs only; never guess github.com/owner/repo; named-only → tools, links=[].
- Tools: real software verbatim (no people «Имя Фамилия», roles, UI labels, ASR/OCR gibberish, content channels Reddit/Wikipedia/Habr/DTF, or negated «вместо X / без X»). Cite ≥2 SCREEN RESOURCES in digest when relevant.
- CTA (comment keyword/DM/subscribe/«попробуй по ссылке») FORBIDDEN in summary, tools, links, digest. code_blocks=[] if no real code/CLI.
- Tags: specific to THIS material; reuse approved ONLY if central to topic; no meta filler (reference/reels unless about Reels).
- Quality (1–5 signals, 1–10 score): NEVER copy schema example numbers — rate THIS material; 1–2 noise, 3–4 vague, 5–6 default solid, 7 strong playbook, 8+ rare (actionability≥4 & reuse≥4); shallow listicle/promo → actionability≤3.
- personal_fit (1–5): 1 anti-focus, 2 weak, 3 neutral/no profile, 4 on-focus, 5 high leverage; on-focus niche ≠ low novelty; immediate horizon + fit≥4 boosts reuse.""".strip()

PREVIEW_CARD_JSON_SCHEMA_HINT = """Return ONLY valid JSON (no markdown fences) for a fast relevance preview:
{"title":"string","summary":"2 factual sentences, no CTA","main_idea":"1 thesis","digest":"2-4 short bullets (\\n)","key_ideas":["1-2 principles"],"practical_takeaways":["1-2 concrete steps or []"],"tools":["≤6 real apps literally in text"],"technologies":["..."],"links":[{"url":"https://...","title":"RU label","source":"llm"}],"code_blocks":[],"category":"EXACT match from categories or \"\"","tags":["2-4 specific tags from THIS text"],"usefulness_signals":{"actionability":3,"novelty":3,"specificity":3,"reuse_likelihood":3,"personal_fit":3},"usefulness_score":5,"usefulness_reason":"коротко: сильный и слабый фактор"}

Rules: ONLY facts/tools/verbatim URLs from source; no invented URLs/workflows/CTAs; no people names or ASR/OCR gibberish; never copy unrelated tags; NEVER copy schema example signal numbers; 5–6 = default solid, 8+ rare; personal_fit=3 if no profile.""".strip()

TASK_JSON_SCHEMA_HINT = """Return ONLY valid JSON (no markdown fences) for a TASK:
{"title":"imperative action (глагол+объект)","summary":"критерий ГОТОВО (1–2 предложения)","main_idea":"один конкретный следующий шаг","digest":"чеклист 3–6 действий (\\n)","key_ideas":["шаги по порядку"],"practical_takeaways":["блокеры/риски/дедлайн если есть"],"tools":["инструменты если нужны"],"technologies":[],"links":[],"code_blocks":[],"category":"EXACT match from categories or \"\"","tags":["2-5 tags"],"usefulness_signals":{"actionability":3,"novelty":3,"specificity":3,"reuse_likelihood":3,"personal_fit":3},"usefulness_score":5,"usefulness_reason":"важность/срочность для профиля"}
Rules: key_ideas = executable steps; leave tools/technologies/links/code_blocks empty unless named; vague input → concrete next step in main_idea + askable blockers in practical_takeaways.""".strip()

RULE_JSON_SCHEMA_HINT = """Return ONLY valid JSON (no markdown fences) for a RULE:
{"title":"короткое имя правила","summary":"когда применять (триггер)","main_idea":"чёткая формулировка правила","digest":"1–3 строки: правило + триггер","key_ideas":["примеры правильного применения"],"practical_takeaways":["антипримеры / чего НЕ делать"],"tools":[],"technologies":[],"links":[],"code_blocks":[],"category":"EXACT match from categories or \"\"","tags":["2-5 tags"],"usefulness_signals":{"actionability":3,"novelty":3,"specificity":3,"reuse_likelihood":3,"personal_fit":3},"usefulness_score":5,"usefulness_reason":"как правило помогает профилю"}
Rules: main_idea = the rule itself; durable guidance over one-off tasks; empty tools/links/code unless named.""".strip()


class RateLimitError(Exception):
    pass


class PayloadTooLargeError(RateLimitError):
    """Prompt exceeds a provider's per-request token / TPM limit (e.g. Groq 413)."""
    pass


class SchemaValidationError(Exception):
    pass


def _classify_groq_error(exc: Exception) -> None:
    """Re-raise Groq 413 / 429 / 401 errors as PayloadTooLargeError or RateLimitError."""
    status = getattr(exc, "status_code", None)
    msg = str(exc).lower()
    if (
        status == 413
        or "413" in msg
        or "request too large" in msg
        or "payload too large" in msg
        or "entity too large" in msg
        or ("tokens per minute" in msg and "requested" in msg)
    ):
        raise PayloadTooLargeError(str(exc)) from exc
    if (
        status in (401, 429)
        or "429" in msg
        or "rate limit" in msg
        or "rate_limit" in msg
        or "quota" in msg
        or "401" in msg
        or "invalid api key" in msg
        or "auth" in msg
    ):
        raise RateLimitError(str(exc)) from exc


def _extract_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            raise SchemaValidationError("No JSON object in model response")
        return json.loads(match.group(0))


import threading

# Process-wide lock serializing legacy google.generativeai.configure(api_key=...) calls
_GEMINI_LOCK = threading.Lock()


class LLMClient(ABC):
    provider: str = ""
    model: str = ""
    key_id: int | str | None = None

    @abstractmethod
    async def complete_json(self, system: str, user: str) -> LLMResult:
        ...

    @abstractmethod
    async def complete_text(self, system: str, user: str) -> str:
        ...

    async def aclose(self) -> None:
        return None


class TranscribeClient(ABC):
    key_id: int | str | None = None

    @abstractmethod
    async def transcribe(self, path: str, language: str | None = None) -> TranscribeResult:
        ...

    async def aclose(self) -> None:
        return None


class GroqLLMClient(LLMClient):
    def __init__(self, settings: Settings, api_key: str, key_id: int | str | None = None):
        from groq import AsyncGroq

        self.settings = settings
        self.key_id = key_id
        self.provider = "groq"
        self.client = AsyncGroq(api_key=api_key, timeout=90.0, max_retries=1)
        self.model = settings.groq_llm_model

    @retry(
        retry=retry_if_exception_type(SchemaValidationError),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        stop=stop_after_attempt(2),
        reraise=True,
    )
    async def complete_json(self, system: str, user: str) -> LLMResult:
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                temperature=0.2,
                max_tokens=2048,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                response_format={"type": "json_object"},
            )
        except Exception as e:
            _classify_groq_error(e)
            raise

        content = resp.choices[0].message.content or ""
        data = _extract_json(content)
        try:
            card = KnowledgeCard.model_validate(data)
        except Exception as e:
            raise SchemaValidationError(str(e)) from e

        usage = resp.usage
        return LLMResult(
            card=card,
            tokens_in=getattr(usage, "prompt_tokens", 0) or 0,
            tokens_out=getattr(usage, "completion_tokens", 0) or 0,
            provider="groq",
            model=self.model,
        )

    async def complete_text(self, system: str, user: str) -> str:
        try:
            resp = await self.client.chat.completions.create(
                model=self.model,
                temperature=0.3,
                max_tokens=2048,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
            )
        except Exception as e:
            _classify_groq_error(e)
            raise
        return (resp.choices[0].message.content or "").strip()


    async def aclose(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            res = close()
            if hasattr(res, "__await__"):
                await res


class GoogleLLMClient(LLMClient):
    def __init__(self, settings: Settings, api_key: str, key_id: int | str | None = None):
        if not api_key:
            raise RuntimeError("GOOGLE_AI_API_KEY required")
        self.settings = settings
        self.key_id = key_id
        self.provider = "google"
        self.api_key = api_key
        self.model_name = settings.google_ai_model

    def _generate_sync(self, prompt: str, generation_config: dict[str, Any]):
        import google.generativeai as genai

        with _GEMINI_LOCK:
            genai.configure(api_key=self.api_key)
            model = genai.GenerativeModel(self.model_name)
            return model.generate_content(prompt, generation_config=generation_config)

    @staticmethod
    def _extract_usage(resp: Any) -> tuple[int, int]:
        meta = getattr(resp, "usage_metadata", None)
        if meta is None:
            return 0, 0

        def _get_int(name: str) -> int:
            val = meta.get(name) if isinstance(meta, dict) else getattr(meta, name, 0)
            try:
                return max(0, int(val or 0))
            except (TypeError, ValueError):
                return 0

        tokens_in = _get_int("prompt_token_count")
        tokens_out = _get_int("candidates_token_count")
        if tokens_out == 0:
            total = _get_int("total_token_count")
            if total > tokens_in:
                tokens_out = total - tokens_in
        return tokens_in, tokens_out

    @retry(
        retry=retry_if_exception_type(SchemaValidationError),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        stop=stop_after_attempt(2),
        reraise=True,
    )
    async def complete_json(self, system: str, user: str) -> LLMResult:
        import asyncio

        prompt = f"{system}\n\n{user}"
        try:
            resp = await asyncio.wait_for(
                asyncio.to_thread(
                    self._generate_sync,
                    prompt,
                    {"temperature": 0.2, "max_output_tokens": 2048, "response_mime_type": "application/json"},
                ),
                timeout=90.0,
            )
        except Exception as e:
            msg = str(e).lower()
            if "429" in msg or "rate" in msg or "quota" in msg or "api key" in msg:
                raise RateLimitError(str(e)) from e
            raise

        content = getattr(resp, "text", None) or ""
        data = _extract_json(content)
        try:
            card = KnowledgeCard.model_validate(data)
        except Exception as e:
            raise SchemaValidationError(str(e)) from e

        tokens_in, tokens_out = self._extract_usage(resp)
        return LLMResult(
            card=card,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            provider="google",
            model=self.model_name,
        )

    async def complete_text(self, system: str, user: str) -> str:
        import asyncio

        prompt = f"{system}\n\n{user}"
        try:
            resp = await asyncio.wait_for(
                asyncio.to_thread(
                    self._generate_sync,
                    prompt,
                    {"temperature": 0.3, "max_output_tokens": 2048},
                ),
                timeout=90.0,
            )
        except Exception as e:
            msg = str(e).lower()
            if "429" in msg or "rate" in msg or "quota" in msg or "api key" in msg:
                raise RateLimitError(str(e)) from e
            raise
        return (getattr(resp, "text", None) or "").strip()


class GroqTranscribeClient(TranscribeClient):
    def __init__(self, settings: Settings, api_key: str, key_id: int | str | None = None):
        from groq import AsyncGroq

        self.settings = settings
        self.key_id = key_id
        self.client = AsyncGroq(api_key=api_key, timeout=180.0, max_retries=1)
        self.model = settings.groq_whisper_model

    async def aclose(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            res = close()
            if hasattr(res, "__await__"):
                await res

    @staticmethod
    def _build_prompt(lang: str) -> str:
        if lang == "ru":
            return (
                "Транскрипция разговорной русской речи. "
                "Пиши дословно, сохраняй мат, сленг и междометия. "
                "Не цензурируй и не заменяй слова звёздочками или эвфемизмами. "
                "Названия продуктов оставляй как есть: CapCut, overlay, keyframe, opacity."
            )
        if lang == "en":
            return (
                "Transcribe spoken English faithfully. Keep UI/product terms as CapCut, "
                "overlay, keyframe, opacity, layer, timeline, blend."
            )
        return (
            "Transcribe faithfully in the spoken language. Keep product/UI names: "
            "CapCut, overlay, keyframe, opacity, layer, timeline. "
            "Do not translate technical UI terms into unrelated words."
        )

    @staticmethod
    def _classify_api_error(exc: Exception) -> str:
        """Classify transcription API errors to avoid spurious retries or silent 413 failures."""
        status = getattr(exc, "status_code", None)
        msg = str(exc).lower()
        if (
            status in (401, 429)
            or "401" in msg
            or "invalid api key" in msg
            or "429" in msg
            or "rate limit" in msg
        ):
            return "rate_limit"
        if (
            status == 413
            or "413" in msg
            or "too large" in msg
            or "entity too large" in msg
            or "maximum content size" in msg
        ):
            return "payload_too_large"
        if status in (500, 502, 503, 504) or any(
            tok in msg
            for tok in ("timeout", "timed out", "connection", "502", "503", "504", "500")
        ):
            return "transient"
        return "param"

    @staticmethod
    def _format_timed_segments(segments: list[TranscriptSegment]) -> str:
        timed_lines = []
        for seg in segments:
            m, sec = divmod(int(max(0.0, seg.start)), 60)
            timed_lines.append(f"[{m}:{sec:02d}] {seg.text}")
        return "\n".join(timed_lines)

    async def _call_transcriptions_api(self, kwargs: dict[str, Any]):
        import asyncio

        from app.services.ai_limits import parse_retry_after_seconds, set_key_cooldown, with_whisper_slot

        current = dict(kwargs)
        transient_attempts = 0
        max_transient = max(1, int(getattr(self.settings, "max_api_retries", 3) or 3))
        while True:
            try:
                return await with_whisper_slot(self.client.audio.transcriptions.create(**current))
            except Exception as e:
                kind = self._classify_api_error(e)
                if kind == "rate_limit":
                    if self.key_id is not None:
                        set_key_cooldown(self.key_id, seconds=parse_retry_after_seconds(str(e)))
                    raise RateLimitError(str(e)) from e
                if kind == "payload_too_large":
                    raise
                if kind == "transient":
                    transient_attempts += 1
                    if transient_attempts < max_transient:
                        await asyncio.sleep(min(2.0 * transient_attempts, 5.0))
                        continue
                    raise
                # Older API / models may reject timestamp_granularities or prompt
                if "timestamp_granularities" in current:
                    current.pop("timestamp_granularities", None)
                    continue
                if "prompt" in current:
                    current.pop("prompt", None)
                    continue
                raise

    def _parse_response(self, resp: Any) -> TranscribeResult:
        text = getattr(resp, "text", "") or ""
        duration = float(getattr(resp, "duration", 0) or 0)
        segments: list[TranscriptSegment] = []
        raw_segs = getattr(resp, "segments", None) or []
        for s in raw_segs:
            if isinstance(s, dict):
                start = float(s.get("start") or 0)
                end = float(s.get("end") or start)
                seg_text = str(s.get("text") or "").strip()
            else:
                start = float(getattr(s, "start", 0) or 0)
                end = float(getattr(s, "end", start) or start)
                seg_text = str(getattr(s, "text", "") or "").strip()
            if seg_text:
                segments.append(TranscriptSegment(start=start, end=end, text=seg_text))

        if segments:
            text = self._format_timed_segments(segments)

        detected = getattr(resp, "language", None)
        if detected is not None:
            detected = str(detected).strip().lower() or None

        return TranscribeResult(
            text=text,
            audio_seconds=duration,
            provider="groq",
            model=self.model,
            language=detected,
            segments=segments,
        )

    async def _transcribe_single(
        self,
        path: str,
        *,
        lang: str,
        prompt: str,
    ) -> TranscribeResult:
        import asyncio
        from pathlib import Path

        p = Path(path)
        data = await asyncio.to_thread(p.read_bytes)
        kwargs: dict[str, Any] = {
            "file": (p.name, data),
            "model": self.model,
            "response_format": "verbose_json",
            "timestamp_granularities": ["segment"],
            "temperature": 0,
            "prompt": prompt,
        }
        if lang != "auto":
            kwargs["language"] = lang

        resp = await self._call_transcriptions_api(kwargs)
        return self._parse_response(resp)

    async def _transcribe_chunked(
        self,
        path: str,
        *,
        lang: str,
        prompt: str,
        max_bytes: int,
        chunk_seconds: int,
    ) -> TranscribeResult:
        import tempfile
        from pathlib import Path

        from app.services.media import probe_duration_seconds, split_audio_chunks

        # 64 kbps mono ≈ 8000 bytes/s; leave 20% headroom below max_bytes
        max_sec_for_bytes = max(5, int((max_bytes * 0.8) / 8000))
        effective_chunk_seconds = min(chunk_seconds, max_sec_for_bytes)

        log.info(
            "whisper_chunked_start",
            path=path,
            chunk_seconds=effective_chunk_seconds,
            max_bytes=max_bytes,
        )

        with tempfile.TemporaryDirectory(prefix="chronicum_asr_") as tmp_dir:
            chunks = await split_audio_chunks(
                path,
                tmp_dir,
                chunk_seconds=effective_chunk_seconds,
            )
            all_segments: list[TranscriptSegment] = []
            plain_parts: list[str] = []
            total_audio_seconds = 0.0
            detected_language: str | None = None
            has_text_language = False
            offset = 0.0

            for idx, chunk_path in enumerate(chunks):
                chunk_size = Path(chunk_path).stat().st_size
                if chunk_size > max_bytes:
                    raise RuntimeError(
                        f"Audio chunk {idx + 1}/{len(chunks)} is {chunk_size} bytes "
                        f"(exceeds limit {max_bytes} bytes)"
                    )
                probed_dur = await probe_duration_seconds(chunk_path)
                res = await self._transcribe_single(chunk_path, lang=lang, prompt=prompt)

                chunk_dur = probed_dur or res.audio_seconds or (
                    float(effective_chunk_seconds) if idx < len(chunks) - 1 else 0.0
                )
                total_audio_seconds += res.audio_seconds or probed_dur

                if res.language and (
                    not detected_language or (not has_text_language and res.text.strip())
                ):
                    detected_language = res.language
                    if res.text.strip():
                        has_text_language = True

                if res.segments:
                    for seg in res.segments:
                        all_segments.append(
                            TranscriptSegment(
                                start=round(seg.start + offset, 3),
                                end=round(seg.end + offset, 3),
                                text=seg.text,
                            )
                        )
                elif res.text.strip():
                    plain_parts.append(res.text.strip())
                    all_segments.append(
                        TranscriptSegment(
                            start=round(offset, 3),
                            end=round(offset + chunk_dur, 3),
                            text=res.text.strip(),
                        )
                    )

                offset += chunk_dur

            text = self._format_timed_segments(all_segments) if all_segments else "\n".join(plain_parts)

            log.info(
                "whisper_chunked_done",
                path=path,
                chunks=len(chunks),
                audio_seconds=round(total_audio_seconds, 2),
                segments=len(all_segments),
            )
            return TranscribeResult(
                text=text,
                audio_seconds=total_audio_seconds,
                provider="groq",
                model=self.model,
                language=detected_language,
                segments=all_segments,
            )

    async def transcribe(self, path: str, language: str | None = None) -> TranscribeResult:
        from pathlib import Path

        from app.services.media import probe_duration_seconds

        p = Path(path)
        if not p.is_file():
            raise FileNotFoundError(f"Audio file not found: {path}")

        # None → settings.whisper_language; "auto" → let Whisper detect (fixes EN tutorials forced to RU)
        cfg_lang = (getattr(self.settings, "whisper_language", None) or "auto").strip().lower()
        lang = (language if language is not None else cfg_lang).strip().lower() or "auto"
        prompt = self._build_prompt(lang)

        max_mb = float(getattr(self.settings, "whisper_max_file_mb", 20.0) or 20.0)
        max_bytes = max(1024, int(max_mb * 1024 * 1024))
        chunk_seconds = max(5, int(getattr(self.settings, "whisper_chunk_seconds", 600) or 600))

        file_size = p.stat().st_size
        duration = 0.0 if file_size > max_bytes else await probe_duration_seconds(str(p))
        needs_chunking = file_size > max_bytes or (duration > 0 and duration > chunk_seconds)

        if not needs_chunking:
            try:
                return await self._transcribe_single(str(p), lang=lang, prompt=prompt)
            except Exception as e:
                if self._classify_api_error(e) != "payload_too_large":
                    raise
                log.warning(
                    "whisper_413_fallback_to_chunks",
                    path=str(p),
                    size_bytes=file_size,
                )

        return await self._transcribe_chunked(
            str(p),
            lang=lang,
            prompt=prompt,
            max_bytes=max_bytes,
            chunk_seconds=chunk_seconds,
        )


def _client_for(provider: str, api_key: str, settings: Settings, key_id: int | str | None) -> LLMClient:
    if provider == "google":
        return GoogleLLMClient(settings, api_key, key_id=key_id)
    return GroqLLMClient(settings, api_key, key_id=key_id)


async def get_llm_client_pooled(session) -> LLMClient:
    """Groq keys first, then Gemini — rotate through pool on RateLimitError externally."""
    from app.services.key_pool import acquire_keys

    settings = get_settings()
    preferred = settings.ai_provider if settings.ai_provider in {"groq", "google"} else "groq"
    order = [preferred] + [p for p in ("groq", "google") if p != preferred]

    last_err: Exception | None = None
    for provider in order:
        keys = await acquire_keys(session, provider)
        for pk in keys:
            try:
                return _client_for(provider, pk.api_key, settings, pk.id)
            except Exception as e:
                last_err = e
                continue
    raise RuntimeError(last_err or "No API keys in pool — add Groq/Gemini in Settings")


LLM_RATE_LIMIT_WAIT_ROUNDS = 2
LLM_MAX_RETRY_WAIT_SEC = 45.0
GROQ_SAFE_INPUT_TOKENS = 5000
SINGLE_SHOT_MAX_CHARS = 120000
PREVIEW_MAX_CHARS = 5500
CHUNK_TARGET_CHARS = 8500
PROMPT_MAX_TAGS = 24
_PAGE_MARKER_SPLIT_RE = re.compile(r"(?m)(?=^---\s*Страница\s+\d+)")
_OCR_SECTION_RE = re.compile(r"(?m)^(?:\[On-screen OCR timed\]|\[On-screen text OCR[^\]]*\]|\[Текст на экране[^\]]*\])\s*$")
_OCR_TIMED_LINE_RE = re.compile(r"^\[OCR\s+(\d{1,3}:\d{2})(?:\.\d+)?\]\s*(.*)$")
_URL_OR_CODE_RE = re.compile(
    r"https?://|\b[\w-]+\.(?:com|io|ai|dev|org|net|app|ru|uz|co|gg)\b|@[a-z0-9_]{3,}|"
    r"\b(?:pip|npm|npx|uv|git|docker|python|curl)\s+[-\w]",
    re.I,
)
_WORD_TOK_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{2,}")
_WORD_TOK3_RE = re.compile(r"[a-zA-Zа-яА-ЯёЁ0-9]{3,}")
_DECOR_LINE_RE = re.compile(r"^[=\-*_~•·]{5,}\s*$")
_URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")


_PROMPT_SKIP_META_TAGS = frozenset(
    {"reference", "полезное", "разное", "другое", "видео", "video"}
)
_PROMPT_TAG_SYNONYMS: dict[str, tuple[str, ...]] = {
    "claude": ("claude", "клод", "anthropic"),
    "claude code": ("claude code", "клод код"),
    "ai монтаж": ("монтаж", "capcut", "капкат", "premiere", "after effects", "remotion", "davinci", "видеоредакт"),
    "design": ("design", "дизайн", "figma", "фигм", "типограф", "шрифт", "вёрстк", "верстк", "ui/ux", "tailwind", "svg", "брендинг"),
    "дизайн": ("design", "дизайн", "figma", "фигм", "типограф", "шрифт", "вёрстк", "верстк", "ui/ux", "tailwind", "svg", "брендинг"),
    "motion": ("motion", "моушн", "after effects", "remotion", "gsap", "lottie", "rive", "jitter", "кинетическ", "шейдер"),
    "reels": ("reels", "рилс"),
    "capcut": ("capcut", "капкат"),
    "canva": ("canva", "канва"),
}


def select_tags_for_prompt(
    tags: list[str],
    text: str,
    *,
    max_tags: int = PROMPT_MAX_TAGS,
) -> list[str]:
    """Select ONLY approved tags relevant to text (never backfill unrelated tags as prompt bait)."""
    clean = [t.strip() for t in (tags or []) if t and t.strip()]
    if not clean:
        return []
    low = (text or "").lower().replace("ё", "е")
    if not low.strip():
        return []
    text_tokens = set(_WORD_TOK_RE.findall(low))
    scored: list[tuple[int, int, str]] = []
    for idx, tag in enumerate(clean):
        tl = tag.lower().replace("ё", "е")
        if tl in _PROMPT_SKIP_META_TAGS:
            continue
        score = 0
        cues = _PROMPT_TAG_SYNONYMS.get(tl)
        if cues:
            for cue in cues:
                if cue in low:
                    score += 3
        else:
            t_parts = [p for p in re.split(r"[\s_\-/]+", tl) if len(p) >= 2]
            if tl in low:
                score += 4
            if t_parts:
                hits = sum(1 for p in t_parts if p in text_tokens)
                score += hits * 2
        if score > 0:
            scored.append((score, idx, tag))
    matched = [t for _, _, t in sorted(scored, key=lambda x: (-x[0], x[1]))]
    return matched[:max_tags]


def _compact_ocr_section(
    ocr_text: str,
    speech_words: set[str],
    *,
    max_ocr_chars: int = 3600,
    max_line_chars: int = 450,
) -> str:
    """Deduplicate noisy timed OCR frames and drop lines already spoken verbatim."""
    lines = ocr_text.splitlines()
    if not lines:
        return ""
    header = "[On-screen OCR]"
    entries: list[tuple[bool, str, str, set[str]]] = []  # (priority, ts, body, toks)
    seen_norms: set[str] = set()
    kept_toks: list[set[str]] = []

    for raw_ln in lines:
        s = raw_ln.strip()
        if not s or _OCR_SECTION_RE.match(s):
            continue
        m = _OCR_TIMED_LINE_RE.match(s)
        if m:
            ts, body = m.group(1), " ".join(m.group(2).split())
        else:
            ts, body = "", " ".join(s.split())
        if not body:
            continue

        has_signal = bool(_URL_OR_CODE_RE.search(body))
        toks = set(_WORD_TOK_RE.findall(body.lower()))
        if not has_signal and (len(body) < 12 or len(toks) < 2):
            continue

        # Trim runaway OCR lines while keeping any URLs present on that line
        if len(body) > max_line_chars:
            urls = _URL_RE.findall(body[max_line_chars:])
            body = body[:max_line_chars].rstrip() + "…"
            if urls:
                body += " " + " ".join(dict.fromkeys(urls[:3]))

        norm = body.lower()
        if norm in seen_norms:
            continue

        # Drop OCR lines that merely repeat burned-in subtitles already in speech
        if not has_signal and speech_words:
            w3 = set(_WORD_TOK3_RE.findall(norm))
            if len(w3) >= 3 and len(w3 & speech_words) / len(w3) >= 0.75:
                continue

        # Near-duplicate against previously kept OCR lines
        is_near = False
        if toks:
            for prev in kept_toks:
                inter = len(toks & prev)
                if not inter:
                    continue
                if inter / len(toks | prev) >= 0.68 or inter / len(toks) >= 0.82:
                    is_near = True
                    break
        if is_near:
            continue

        seen_norms.add(norm)
        kept_toks.append(toks)
        entries.append((has_signal, ts, body, toks))

    if not entries:
        return ""

    def _fmt(item: tuple[bool, str, str, set[str]]) -> str:
        _, ts, body, _ = item
        return f"[{ts}] {body}" if ts else body

    rendered_all = [_fmt(e) for e in entries]
    joined = header + "\n" + "\n".join(rendered_all)
    if len(joined) <= max_ocr_chars:
        return joined

    # Budget exceeded: keep all URL/code/brand priority lines first, then evenly sample the rest
    chosen_idx: list[int] = [i for i, e in enumerate(entries) if e[0]]
    used = len(header) + sum(len(rendered_all[i]) + 1 for i in chosen_idx)
    remaining = [i for i, e in enumerate(entries) if not e[0]]
    if remaining and used < max_ocr_chars:
        # Sample evenly across timeline
        step = max(1, len(remaining) // max(1, (max_ocr_chars - used) // 90))
        for i in remaining[::step]:
            line_len = len(rendered_all[i]) + 1
            if used + line_len > max_ocr_chars:
                break
            chosen_idx.append(i)
            used += line_len
    chosen_idx = sorted(set(chosen_idx))
    if not chosen_idx:
        # Even first priority line exceeded cap — take clipped prefix
        return (header + "\n" + rendered_all[0])[:max_ocr_chars]
    return header + "\n" + "\n".join(rendered_all[i] for i in chosen_idx)


def compact_text_for_llm(
    text: str,
    *,
    max_chars: int | None = SINGLE_SHOT_MAX_CHARS,
    max_ocr_chars: int = 3600,
) -> str:
    """
    Pre-LLM input compaction without mutating stored raw_text.
    Removes redundant whitespace, repeated boilerplate lines, and noisy/duplicate OCR frames
    while preserving code blocks, exact URLs, tools, and head+tail coverage.
    """
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not s:
        return ""

    ocr_match = _OCR_SECTION_RE.search(s)
    if ocr_match:
        body_part = s[: ocr_match.start()].strip()
        ocr_part = s[ocr_match.start() :].strip()
    else:
        body_part = s
        ocr_part = ""

    # Compact non-OCR body while preserving fenced code blocks verbatim
    out_lines: list[str] = []
    in_code = False
    seen_long_lines: set[str] = set()
    prev_line_norm = ""
    blank_run = 0

    for ln in body_part.splitlines():
        stripped = ln.strip()
        if stripped.startswith("```"):
            in_code = not in_code
            blank_run = 0
            out_lines.append(ln.rstrip())
            continue
        if in_code:
            out_lines.append(ln.rstrip())
            continue
        if not stripped:
            blank_run += 1
            if blank_run <= 1 and out_lines:
                out_lines.append("")
            continue
        blank_run = 0
        if _DECOR_LINE_RE.match(stripped) and not _PAGE_MARKER_SPLIT_RE.match(stripped):
            continue
        clean_ln = re.sub(r"[ \t]{2,}", " ", stripped)
        norm = clean_ln.lower()
        # Drop exact consecutive duplicates and repeated short boilerplate lines (headers/footers/banners)
        if norm == prev_line_norm:
            continue
        if 24 <= len(clean_ln) <= 180 and not _URL_RE.search(clean_ln) and norm in seen_long_lines:
            continue
        if 24 <= len(clean_ln) <= 180:
            seen_long_lines.add(norm)
        prev_line_norm = norm
        out_lines.append(clean_ln)

    compacted_body = "\n".join(out_lines).strip()

    if ocr_part:
        speech_words = set(_WORD_TOK3_RE.findall(compacted_body.lower()))
        compacted_ocr = _compact_ocr_section(ocr_part, speech_words, max_ocr_chars=max_ocr_chars)
        combined = f"{compacted_body}\n\n{compacted_ocr}".strip() if compacted_body else compacted_ocr
    else:
        combined = compacted_body

    if max_chars is not None and len(combined) > max_chars:
        head_len = int(max_chars * 0.75)
        tail_len = max(0, max_chars - head_len - 16)
        head = combined[:head_len].rstrip()
        tail = combined[-tail_len:].lstrip() if tail_len > 0 else ""
        middle = combined[head_len : len(combined) - tail_len if tail_len > 0 else len(combined)]
        # Keep any unique URLs from the omitted middle so grounding/links stay intact
        kept_urls = set(_URL_RE.findall(head)) | set(_URL_RE.findall(tail))
        mid_urls = [u for u in dict.fromkeys(_URL_RE.findall(middle)) if u not in kept_urls][:8]
        mid_note = "\n[...]\n" + ("URLs: " + " ".join(mid_urls) + "\n" if mid_urls else "")
        combined = (head + mid_note + tail).strip()

    return combined


def estimate_tokens(text: str) -> int:
    """Conservative token estimate accounting for denser Cyrillic tokenization."""
    if not text:
        return 0
    cyr = sum(1 for c in text if "\u0400" <= c <= "\u04FF")
    non_cyr = len(text) - cyr
    return int(cyr / 2.0 + non_cyr / 3.5) + 1


def split_document_chunks(text: str, *, max_chars: int = CHUNK_TARGET_CHARS) -> list[str]:
    """Split a long document along page boundaries, then paragraphs/lines, keeping each chunk <= max_chars."""
    s = (text or "").strip()
    if not s:
        return []
    if len(s) <= max_chars:
        return [s]

    # Prefer PDF page boundaries when present
    raw_sections = [sec.strip() for sec in _PAGE_MARKER_SPLIT_RE.split(s) if sec.strip()]
    if len(raw_sections) <= 1:
        raw_sections = [sec.strip() for sec in re.split(r"\n{2,}", s) if sec.strip()]

    units: list[str] = []
    for sec in raw_sections:
        if len(sec) <= max_chars:
            units.append(sec)
            continue
        # Sub-split oversized page/section by paragraph, then line, then hard slice
        paras = [p.strip() for p in re.split(r"\n{2,}", sec) if p.strip()]
        if len(paras) > 1:
            for p in paras:
                if len(p) <= max_chars:
                    units.append(p)
                else:
                    for i in range(0, len(p), max_chars):
                        units.append(p[i : i + max_chars])
        else:
            lines = [ln for ln in sec.splitlines() if ln.strip()]
            buf = ""
            for ln in lines:
                if len(ln) > max_chars:
                    if buf:
                        units.append(buf)
                        buf = ""
                    for i in range(0, len(ln), max_chars):
                        units.append(ln[i : i + max_chars])
                elif not buf:
                    buf = ln
                elif len(buf) + 1 + len(ln) <= max_chars:
                    buf = f"{buf}\n{ln}"
                else:
                    units.append(buf)
                    buf = ln
            if buf:
                units.append(buf)

    chunks: list[str] = []
    cur = ""
    for u in units:
        if not cur:
            cur = u
        elif len(cur) + 2 + len(u) <= max_chars:
            cur = f"{cur}\n\n{u}"
        else:
            chunks.append(cur)
            cur = u
    if cur:
        chunks.append(cur)
    return chunks


async def with_llm_fallback(session, fn, *, prefer_providers: list[str] | None = None):
    """
    Call async fn(client); rotate across keys/providers on RateLimitError.
    If every key hits a short transient TPM/RPM 429, wait out the shortest
    retry-after window (up to LLM_RATE_LIMIT_WAIT_ROUNDS) before giving up.
    On PayloadTooLargeError (e.g. Groq 413), immediately move to the next provider
    without cooling down the healthy key.
    """
    import asyncio

    from app.services.ai_limits import (
        is_transient_rate_limit_error,
        key_cooldown_remaining,
        parse_retry_after_seconds,
        with_llm_slot,
    )
    from app.services.key_pool import acquire_keys, call_with_supported_kwargs, mark_key_result
    from app.services.quotas import (
        QuotaExceededError,
        check_or_consume_shared_llm_quota,
        get_active_llm_user_id,
        user_has_own_key,
    )

    settings = get_settings()
    if prefer_providers:
        order: list[str] = []
        for p in prefer_providers:
            if p in {"groq", "google"} and p not in order:
                order.append(p)
        for p in ("groq", "google"):
            if p not in order:
                order.append(p)
    else:
        preferred = settings.ai_provider if settings.ai_provider in {"groq", "google"} else "groq"
        order = [preferred] + [p for p in ("groq", "google") if p != preferred]
    errors: list[str] = []
    active_uid = get_active_llm_user_id()
    charged_shared_quota = False

    for wait_round in range(LLM_RATE_LIMIT_WAIT_ROUNDS + 1):
        shortest_wait: float | None = None
        saw_transient = False
        attempted_any = False
        saw_payload_too_large = False

        for provider in order:
            keys = await call_with_supported_kwargs(acquire_keys, session, provider, check_quota=False)
            if keys and active_uid and not charged_shared_quota:
                has_own = await user_has_own_key(session, active_uid, provider)
                if not has_own:
                    await check_or_consume_shared_llm_quota(session, active_uid, consume=True)
                    charged_shared_quota = True
            for pk in keys:
                cd_left = key_cooldown_remaining(pk.id)
                if cd_left > 0 and wait_round < LLM_RATE_LIMIT_WAIT_ROUNDS:
                    # Key is already cooling down from a recent 429 — don't hammer it prematurely
                    saw_transient = True
                    shortest_wait = cd_left if shortest_wait is None else min(shortest_wait, cd_left)
                    continue

                attempted_any = True
                client = _client_for(provider, pk.api_key, settings, pk.id)
                try:
                    result = await with_llm_slot(fn(client))
                    await mark_key_result(session, pk.id, ok=True)
                    return result
                except QuotaExceededError:
                    raise
                except PayloadTooLargeError as e:
                    saw_payload_too_large = True
                    errors.append(f"{provider}:{pk.id}: {e}")
                    # Prompt exceeds this provider's model TPM/context limit — fail over to next provider immediately
                    break
                except RateLimitError as e:
                    err_str = str(e)
                    errors.append(f"{provider}:{pk.id}: {err_str}")
                    await mark_key_result(session, pk.id, ok=False, error=err_str[:300])
                    if is_transient_rate_limit_error(err_str):
                        saw_transient = True
                        wait_hint = parse_retry_after_seconds(err_str)
                        shortest_wait = (
                            wait_hint if shortest_wait is None else min(shortest_wait, wait_hint)
                        )
                    continue
                finally:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

        if (
            wait_round < LLM_RATE_LIMIT_WAIT_ROUNDS
            and saw_transient
            and shortest_wait is not None
            and shortest_wait <= LLM_MAX_RETRY_WAIT_SEC
        ):
            sleep_for = max(0.5, min(shortest_wait, LLM_MAX_RETRY_WAIT_SEC))
            log.info(
                "llm_rate_limit_wait",
                round=wait_round + 1,
                wait_seconds=round(sleep_for, 2),
                attempted_any=attempted_any,
            )
            await asyncio.sleep(sleep_for)
            continue

        break

    if saw_payload_too_large and not saw_transient:
        raise PayloadTooLargeError("All API providers rejected prompt size: " + "; ".join(errors[:5]))
    raise RuntimeError("All API keys exhausted: " + "; ".join(errors[:5]))


async def with_transcribe_fallback(session, fn, *, settings: Settings | None = None):
    """Call async fn(transcribe_client) rotating across all pooled Groq keys (DB + .env)."""
    from app.services.key_pool import acquire_keys, call_with_supported_kwargs, mark_key_result
    from app.services.quotas import (
        QuotaExceededError,
        check_or_consume_shared_llm_quota,
        get_active_llm_user_id,
        user_has_own_key,
    )

    cfg = settings or get_settings()
    if cfg.transcribe_provider != "groq":
        raise RuntimeError(f"Unsupported TRANSCRIBE_PROVIDER={cfg.transcribe_provider}")
    keys = await call_with_supported_kwargs(acquire_keys, session, "groq", check_quota=False)
    if not keys:
        raise RuntimeError("No Groq keys for transcription — add in Settings or .env")

    active_uid = get_active_llm_user_id()
    if active_uid and not await user_has_own_key(session, active_uid, "groq"):
        await check_or_consume_shared_llm_quota(session, active_uid, consume=True)

    errors: list[str] = []
    for pk in keys:
        client = GroqTranscribeClient(cfg, pk.api_key, key_id=pk.id)
        try:
            result = await fn(client)
            await mark_key_result(session, pk.id, ok=True)
            return result
        except QuotaExceededError:
            raise
        except RateLimitError as e:
            errors.append(f"groq:{pk.id}: {e}")
            await mark_key_result(session, pk.id, ok=False, error=str(e)[:300])
            continue
        finally:
            try:
                await client.aclose()
            except Exception:
                pass
    raise RuntimeError("All Groq transcription keys exhausted: " + "; ".join(errors[:5]))


class PooledTranscribeClient(TranscribeClient):
    """TranscribeClient delegating each call through key-pool rotation and proper cleanup."""

    def __init__(self, settings: Settings, session=None) -> None:
        self.settings = settings
        self.session = session

    async def transcribe(self, path: str, language: str | None = None) -> TranscribeResult:
        if self.session is not None:
            return await with_transcribe_fallback(
                self.session,
                lambda c: c.transcribe(path, language=language),
                settings=self.settings,
            )
        from app.db import SessionLocal

        async with SessionLocal() as session:
            return await with_transcribe_fallback(
                session,
                lambda c: c.transcribe(path, language=language),
                settings=self.settings,
            )


async def get_transcribe_client_pooled(session) -> GroqTranscribeClient:
    from app.services.key_pool import acquire_keys

    settings = get_settings()
    keys = await acquire_keys(session, "groq")
    if not keys:
        raise RuntimeError("No Groq keys for transcription — add in Settings")
    pk = keys[0]
    return GroqTranscribeClient(settings, pk.api_key, key_id=pk.id)


def get_llm_client(settings: Settings | None = None) -> LLMClient:
    """Sync helper for code paths without session — uses .env only."""
    settings = settings or get_settings()
    if settings.ai_provider == "google" and settings.google_ai_api_key:
        return GoogleLLMClient(settings, settings.google_ai_api_key, key_id="env:google")
    if settings.groq_api_key and settings.groq_api_key.lower() not in _PLACEHOLDERS:
        return GroqLLMClient(settings, settings.groq_api_key, key_id="env:groq")
    if settings.google_ai_api_key:
        return GoogleLLMClient(settings, settings.google_ai_api_key, key_id="env:google")
    raise RuntimeError("No AI API key configured")


_PLACEHOLDERS = {"", "replace_me", "changeme", "xxx"}


def get_transcribe_client(settings: Settings | None = None) -> TranscribeClient:
    settings = settings or get_settings()
    if settings.transcribe_provider != "groq":
        raise RuntimeError(f"Unsupported TRANSCRIBE_PROVIDER={settings.transcribe_provider}")
    key = settings.groq_api_key
    if not key or key.lower() in _PLACEHOLDERS:
        raise RuntimeError("GROQ_API_KEY required for Whisper")
    return GroqTranscribeClient(settings, key, key_id="env:groq")


async def _has_provider_keys(session, provider: str, settings: Settings) -> bool:
    if session is not None:
        try:
            from app.services.key_pool import acquire_keys, call_with_supported_kwargs

            return bool(await call_with_supported_kwargs(acquire_keys, session, provider, check_quota=False))
        except Exception:
            return False
    if provider == "google":
        return bool((settings.google_ai_api_key or "").strip())
    return bool((settings.groq_api_key or "").strip().lower() not in _PLACEHOLDERS)


async def _condense_large_document(
    raw_text: str,
    *,
    session,
    settings: Settings,
    prefer_providers: list[str] | None = None,
    chunk_chars: int = CHUNK_TARGET_CHARS,
    max_chunks: int = 12,
) -> str:
    """Map-reduce compression for large documents so every section/tool/URL fits LLM token budgets."""
    chunks = split_document_chunks(raw_text, max_chars=chunk_chars)
    if len(chunks) <= 1:
        return raw_text[:chunk_chars]

    # If a massive document exceeds max_chunks, evenly sample indices covering start, middle, and end
    if len(chunks) > max_chunks:
        step = (len(chunks) - 1) / float(max_chunks - 1)
        picked = sorted({int(round(i * step)) for i in range(max_chunks)})
        chunks = [chunks[i] for i in picked]

    chunk_system = (
        "Compress one document section for a personal knowledge base (same language as source). "
        "Return compact bullets (≤650 chars): topic, key facts/steps, every concrete tool/product name, "
        "and verbatim http(s) URLs. Do NOT invent anything."
    )

    notes: list[str] = []
    for idx, ch in enumerate(chunks, 1):
        prompt = f"[{idx}/{len(chunks)}]\n{ch}"
        try:
            if session is not None:
                async def _run_chunk(client: LLMClient, p: str = prompt) -> str:
                    return await client.complete_text(chunk_system, p)

                summary = await with_llm_fallback(session, _run_chunk, prefer_providers=prefer_providers)
            else:
                from app.services.ai_limits import with_llm_slot

                client = get_llm_client(settings)
                summary = await with_llm_slot(client.complete_text(chunk_system, prompt))
            if summary:
                notes.append(f"[Фрагмент {idx}/{len(chunks)}]\n{summary.strip()}")
        except Exception as exc:
            from app.services.quotas import QuotaExceededError

            if isinstance(exc, QuotaExceededError):
                raise
            log.warning("doc_chunk_condense_failed", chunk=idx, total=len(chunks), error=str(exc)[:200])
            # Fallback to compact excerpt of this chunk so we never silently drop it
            notes.append(f"[Фрагмент {idx}/{len(chunks)}]\n{ch[:700].strip()}")

    # Preserve document metadata header + all unique URLs verbatim for grounding
    header_lines = [ln for ln in raw_text.splitlines()[:8] if ln.strip() and not ln.startswith("---")]
    urls = list(dict.fromkeys(re.findall(r"https?://[^\s<>\"')\]]+", raw_text)))
    parts: list[str] = []
    if header_lines:
        parts.append("\n".join(header_lines[:6]))
    parts.append("\n\n".join(notes))
    if urls:
        parts.append("Ссылки из документа:\n" + "\n".join(urls[:40]))
    return "\n\n".join(p for p in parts if p).strip()


async def analyze_material(
    raw_text: str,
    *,
    categories: list[str],
    tags: list[str],
    preview: bool = False,
    settings: Settings | None = None,
    session=None,
    personal_profile: dict | None = None,
    screen_resources: str = "",
    entry_kind: str = "knowledge",
    speech_weak: bool = False,
    speech_offtopic: bool = False,
) -> LLMResult:
    settings = settings or get_settings()
    kind = (entry_kind or "knowledge").strip().lower()
    if kind == "task":
        schema_hint = TASK_JSON_SCHEMA_HINT
        role = "Chronicum task extractor."
    elif kind == "rule":
        schema_hint = RULE_JSON_SCHEMA_HINT
        role = "Chronicum rule extractor."
    else:
        schema_hint = PREVIEW_CARD_JSON_SCHEMA_HINT if preview else CARD_JSON_SCHEMA_HINT
        role = "Chronicum knowledge extractor."

    profile = personal_profile
    if profile is None and session is not None:
        from app.services.key_pool import call_with_supported_kwargs, get_app_settings
        from app.services.quotas import get_active_llm_user_id

        app_cfg = await call_with_supported_kwargs(
            get_app_settings, session, user_id=get_active_llm_user_id()
        )
        profile = app_cfg.get("personal_profile")

    from app.services.key_pool import format_profile_for_prompt

    profile_block = format_profile_for_prompt(profile)
    # Compact pre-LLM text first (never mutates stored raw_text)
    doc_compacted = compact_text_for_llm(
        raw_text,
        max_chars=PREVIEW_MAX_CHARS if preview else None,
        max_ocr_chars=1500 if preview else 3600,
    )
    selected_tags = select_tags_for_prompt(tags, doc_compacted, max_tags=PROMPT_MAX_TAGS)

    sys_parts = [
        f"{role} Respond in Russian when source is Russian.",
        schema_hint,
        profile_block,
    ]
    if categories:
        sys_parts.append(f"Categories (CLOSED — exact match or \"\"): {', '.join(categories)}")
    else:
        sys_parts.append('Categories: none (use "")')
    if selected_tags:
        sys_parts.append(
            f"Matching approved tags (reuse ONLY if central to topic; also create specific topic/tool tags): {', '.join(selected_tags)}"
        )
    else:
        sys_parts.append("Tags: create 2-5 specific topic/tool tags grounded in THIS text.")
    system = "\n".join(sys_parts)

    if speech_weak:
        system += (
            "\nSPEECH_WEAK: transcript missing/unreliable — use caption+OCR/SCREEN RESOURCES only; "
            "no invented dialogue/steps; digest ≤3 bullets; actionability≤3."
        )
    elif speech_offtopic:
        system += (
            "\nSPEECH_OFFTOPIC: audio unrelated (music/ad) — ignore lyrics; "
            "use caption+OCR/SCREEN RESOURCES only; no invented workflows; digest ≤3 bullets; actionability≤3."
        )
    res_block = (screen_resources or "").strip()

    def _build_user(doc_text: str) -> str:
        return f"{res_block}\n\n{doc_text}" if res_block else doc_text

    async def _call_json(user_prompt: str, *, prefer_providers: list[str] | None = None) -> LLMResult:
        if session is not None:
            async def _run(client: LLMClient) -> LLMResult:
                return await client.complete_json(system, user_prompt)

            return await with_llm_fallback(session, _run, prefer_providers=prefer_providers)
        from app.services.ai_limits import with_llm_slot

        client = get_llm_client(settings)
        return await with_llm_slot(client.complete_json(system, user_prompt))

    has_google = await _has_provider_keys(session, "google", settings)
    doc_for_analysis = doc_compacted or raw_text

    if len(doc_for_analysis) > SINGLE_SHOT_MAX_CHARS:
        log.info("analyze_large_doc_map_reduce", chars=len(doc_for_analysis), has_google=has_google)
        doc_for_analysis = await _condense_large_document(
            doc_for_analysis,
            session=session,
            settings=settings,
            prefer_providers=["google", "groq"] if has_google else None,
            chunk_chars=24000 if has_google else CHUNK_TARGET_CHARS,
        )

    user = _build_user(doc_for_analysis[:SINGLE_SHOT_MAX_CHARS])
    est_tokens = estimate_tokens(system + "\n\n" + user)

    if est_tokens > GROQ_SAFE_INPUT_TOKENS:
        if has_google:
            try:
                result = await _call_json(user, prefer_providers=["google", "groq"])
            except (PayloadTooLargeError, RuntimeError) as exc:
                low = str(exc).lower()
                if not isinstance(exc, PayloadTooLargeError) and not any(
                    tok in low for tok in ("413", "request too large", "payload too large", "prompt size")
                ):
                    raise
                log.info("analyze_payload_too_large_chunk_fallback", chars=len(doc_for_analysis))
                condensed = await _condense_large_document(
                    doc_for_analysis,
                    session=session,
                    settings=settings,
                    chunk_chars=CHUNK_TARGET_CHARS,
                )
                result = await _call_json(_build_user(condensed[:SINGLE_SHOT_MAX_CHARS]))
        else:
            log.info("analyze_budget_chunk_reduce", est_tokens=est_tokens, chars=len(doc_for_analysis))
            condensed = await _condense_large_document(
                doc_for_analysis,
                session=session,
                settings=settings,
                chunk_chars=CHUNK_TARGET_CHARS,
            )
            result = await _call_json(_build_user(condensed[:SINGLE_SHOT_MAX_CHARS]))
    else:
        try:
            result = await _call_json(user)
        except PayloadTooLargeError:
            log.info("analyze_unexpected_413_chunk_fallback", chars=len(doc_for_analysis))
            condensed = await _condense_large_document(
                doc_for_analysis,
                session=session,
                settings=settings,
                chunk_chars=CHUNK_TARGET_CHARS,
            )
            result = await _call_json(_build_user(condensed[:SINGLE_SHOT_MAX_CHARS]))

    log.info(
        "ai_analysis_done",
        provider=result.provider,
        model=result.model,
        tokens_in=result.tokens_in,
        tokens_out=result.tokens_out,
        preview=preview,
        entry_kind=kind,
        score=result.card.usefulness_score,
        personal_fit=result.card.usefulness_signals.personal_fit,
    )
    return result
