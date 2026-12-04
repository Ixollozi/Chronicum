"""Unit tests for AGE-22 token optimization helpers and invariants."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.ai import (
    CARD_JSON_SCHEMA_HINT,
    LLMClient,
    LLMResult,
    PREVIEW_CARD_JSON_SCHEMA_HINT,
    PREVIEW_MAX_CHARS,
    PROMPT_MAX_TAGS,
    analyze_material,
    compact_text_for_llm,
    select_tags_for_prompt,
)
from app.ai.schemas import KnowledgeCard, UsefulnessSignals
from app.config import Settings
from app.services.enrichment import _material_context
from app.services.key_pool import (
    _PROFILE_PROMPT_MAX_CHARS,
    format_profile_for_prompt,
    normalize_personal_profile,
)
from app.services.localize import LOCALIZE_CHUNK_MAX_CHARS, _chunk_lines
from app.services.processing import should_auto_explain


def test_compact_text_preserves_code_and_page_markers_while_cleaning_boilerplate():
    raw = (
        "--- Страница 1 / 2 ---\n"
        "Подпишитесь на наш телеграм канал прямо сейчас!\n"
        "=========\n\n\n\n"
        "Полезный   абзац   с лишними    пробелами.\n"
        "Полезный   абзац   с лишними    пробелами.\n"
        "```python\n"
        "def   keep_indent():\n"
        "    return   42\n"
        "```\n"
        "--- Страница 2 / 2 ---\n"
        "Подпишитесь на наш телеграм канал прямо сейчас!\n"
        "Вторая важная мысль про https://example.com/docs\n"
        "Ссылка снова https://example.com/docs для проверки сохранности\n"
    )
    out = compact_text_for_llm(raw)
    assert "--- Страница 1 / 2 ---" in out
    assert "--- Страница 2 / 2 ---" in out
    assert "=========" not in out
    assert "def   keep_indent():\n    return   42" in out
    assert out.count("Подпишитесь на наш телеграм канал прямо сейчас!") == 1
    assert out.count("Полезный абзац с лишними пробелами.") == 1
    assert "https://example.com/docs" in out


def test_compact_text_does_not_drop_long_paragraphs_across_pages():
    long_para = "Подробное описание практических шагов и сценариев проверки данных. " * 6
    assert len(long_para) > 180
    raw = f"--- Страница 1 / 2 ---\n{long_para}\n\n--- Страница 2 / 2 ---\n{long_para}"
    out = compact_text_for_llm(raw)
    assert out.count("Подробное описание практических шагов") == 12


def test_compact_text_compacts_ocr_noise_dups_and_speech_overlap_preserving_urls():
    raw = (
        "[0:01] Сегодня разберем настройку Cursor MCP сервера и базу знаний.\n"
        "[0:08] В терминале ставим пакет через uv и запускаем проверку.\n\n"
        "[On-screen OCR timed]\n"
        "[OCR 0:01.0] Hi\n"
        "[OCR 0:02.0] Сегодня разберем настройку Cursor MCP сервера и базу знаний\n"
        "[OCR 0:05.5] Архитектура проекта: FastAPI backend + Next.js frontend\n"
        "[OCR 0:06.1] Архитектура проекта FastAPI backend Next.js frontend\n"
        "[OCR 0:09.2] https://github.com/modelcontextprotocol/servers\n"
        "[OCR 0:11.0] pip install chronicum-mcp --upgrade\n"
    )
    out = compact_text_for_llm(raw, max_ocr_chars=600)
    assert "[On-screen OCR]" in out
    assert "[0:01] Hi" not in out
    # Spoken-duplicate subtitle dropped
    assert "[0:02]" not in out
    # Near-duplicate OCR frame collapsed to one
    assert "[0:05] Архитектура проекта: FastAPI backend + Next.js frontend" in out
    assert "[0:06]" not in out
    # URL and CLI command preserved
    assert "https://github.com/modelcontextprotocol/servers" in out
    assert "pip install chronicum-mcp --upgrade" in out


def test_compact_text_head_tail_truncation_keeps_middle_urls():
    head_block = "Введение: настройка пайплайна.\n" * 40
    mid_block = "Средина с важной ссылкой https://docs.example.dev/guide/v2 и деталями.\n" + ("текст " * 300)
    tail_block = "\nВыводы и итоговый чеклист запуска."
    raw = head_block + mid_block + tail_block

    out = compact_text_for_llm(raw, max_chars=800)
    assert len(out) <= 950
    assert "Введение: настройка пайплайна." in out
    assert "Выводы и итоговый чеклист запуска." in out
    assert "https://docs.example.dev/guide/v2" in out


def test_select_tags_for_prompt_prioritizes_relevant_tags_and_caps_count():
    tags = [f"tag-{i}" for i in range(50)] + ["cursor", "sqlite-fts5", "mcp", "reference"]
    text = "Using Cursor with MCP and sqlite fts5 search index in Python."
    picked = select_tags_for_prompt(tags, text, max_tags=PROMPT_MAX_TAGS)
    # Never backfills unrelated tags (tag-0..tag-49) or meta filler ("reference")
    assert set(picked) == {"cursor", "sqlite-fts5", "mcp"}
    assert "reference" not in picked

    # Caps cleanly at max_tags when many tags truly match the text
    many_matching = [f"topic{i}" for i in range(40)]
    rich_text = " ".join(many_matching)
    capped = select_tags_for_prompt(many_matching, rich_text, max_tags=PROMPT_MAX_TAGS)
    assert len(capped) == PROMPT_MAX_TAGS

    # Completely unrelated approved tags yield empty prompt hint list
    assert select_tags_for_prompt(["Claude", "reels", "reference"], "Godot 3D game tutorial") == []


def test_profile_normalization_and_compact_prompt_rendering():
    empty_rendered = format_profile_for_prompt({})
    assert "personal_fit=3" in empty_rendered
    assert len(empty_rendered) < 120

    bloated = normalize_personal_profile(
        {
            "role": "  Founder   of   Agency  ",
            "goals": ["  Grow B2B  ", "grow b2b", "Ship faster"] + [f"Goal {i}" for i in range(20)],
            "focuses": ["AI", "ai", "Python"],
            "anti_focuses": ["", "Crypto", "CRYPTO"],
            "horizon": "90d",
            "current_priorities": "  Focus   on   conversion  " * 60,
        }
    )
    assert bloated["role"] == "Founder of Agency"
    assert bloated["goals"][:2] == ["Grow B2B", "Ship faster"]
    assert len(bloated["goals"]) == 12
    assert bloated["focuses"] == ["AI", "Python"]
    assert bloated["anti_focuses"] == ["Crypto"]

    rendered = format_profile_for_prompt(bloated)
    assert len(rendered) <= _PROFILE_PROMPT_MAX_CHARS
    assert "Role: Founder of Agency" in rendered
    assert "Goals:" in rendered


def test_should_auto_explain_only_runs_for_detailed_depth():
    assert should_auto_explain("compact", "mcp_safe") is False
    assert should_auto_explain("standard", "mcp_safe") is False
    assert should_auto_explain("compact", "draft") is False
    assert should_auto_explain("detailed", "mcp_safe") is True
    assert should_auto_explain("detailed", "draft") is True


def test_material_context_formats_cleanly_and_enforces_mode_budgets():
    big_raw = "\n".join(
        f"Шаг {i}: настройка асинхронной очереди FastAPI, воркера и мониторинга задержек."
        for i in range(250)
    )
    m = SimpleNamespace(
        title="FastAPI Queue Guide",
        source_type="article",
        source_url="https://example.com/fastapi",
        summary="Краткая сводка",
        main_idea="Главная мысль",
        digest="- Пункт 1",
        key_ideas=["Идея A"],
        practical_takeaways=[],
        tools=["FastAPI"],
        technologies=[],
        links=[{"url": "https://fastapi.tiangolo.com", "title": "FastAPI Docs"}],
        key_moments=[{"t_sec": 75, "caption": "Воркер", "quote": "запуск очереди", "why": "важно"}],
        usefulness_score=7,
        usefulness_reason="Высокая практичность",
        raw_text=big_raw,
    )

    teacher_ctx = _material_context(m, for_teacher=True)
    eval_ctx = _material_context(m, mode="evaluate")
    digest_ctx = _material_context(m, mode="digest")

    # Clean formatting without Python dict repr and empty fields omitted
    assert "https://fastapi.tiangolo.com (FastAPI Docs)" in teacher_ctx
    assert "[1:15] Воркер — запуск очереди — важно" in teacher_ctx
    assert "Takeaways:" not in teacher_ctx
    assert "Raw source:" not in teacher_ctx

    # Budgets scale by task: teacher < evaluate < digest << raw
    assert len(teacher_ctx) < len(eval_ctx) < len(digest_ctx) < len(big_raw)


def test_localize_chunk_lines_uses_larger_chunk_budget():
    assert LOCALIZE_CHUNK_MAX_CHARS >= 9000
    lines = [
        f"[{i // 60}:{i % 60:02d}] Step {i}: configure Cursor MCP server with SQLite FTS5 indexing."
        for i in range(1, 180)
    ]
    chunks = _chunk_lines(lines)
    # Previously (4500 chars) this produced 5 chunks; now 2-3 chunks with identical total lines
    assert len(chunks) <= 3
    assert sum(len(c) for c in chunks) == len(lines)


@pytest.mark.asyncio
async def test_analyze_material_preview_uses_compact_schema_and_caps_input(monkeypatch):
    seen: list[tuple[str, str]] = []

    async def _fake_acquire(_session, provider: str):
        return [SimpleNamespace(id=1, api_key="test")] if provider == "google" else []

    async def _noop_mark(*_a, **_kw):
        return None

    class _CaptureClient(LLMClient):
        provider = "google"
        model = "gemini-flash-lite-latest"

        async def complete_json(self, system: str, user: str) -> LLMResult:
            seen.append((system, user))
            return LLMResult(
                card=KnowledgeCard(
                    title="Preview",
                    summary="S",
                    main_idea="M",
                    digest="- D",
                    usefulness_signals=UsefulnessSignals(
                        specificity=3, novelty=3, actionability=3, reuse_likelihood=3
                    ),
                    usefulness_score=6,
                    usefulness_reason="ok",
                ),
                provider="google",
                model=self.model,
            )

        async def complete_text(self, system: str, user: str) -> str:
            return ""

    monkeypatch.setattr("app.services.key_pool.acquire_keys", _fake_acquire)
    monkeypatch.setattr("app.services.key_pool.mark_key_result", _noop_mark)
    monkeypatch.setattr("app.ai._client_for", lambda *_a: _CaptureClient())

    huge_preview_text = "\n".join(
        f"[{i // 60}:{i % 60:02d}] Уникальная фраза {i} про настройку агента и кеширование промптов."
        for i in range(250)
    )
    assert len(huge_preview_text) > PREVIEW_MAX_CHARS * 2

    await analyze_material(
        huge_preview_text,
        categories=["Разработка"],
        tags=["ai", "cursor"],
        settings=Settings(ai_provider="google", google_ai_api_key="test", groq_api_key=""),
        session=object(),
        personal_profile={"role": "Founder", "goals": ["Ship"]},
        preview=True,
    )
    assert len(seen) == 1
    sys_prompt, usr_prompt = seen[0]
    assert PREVIEW_CARD_JSON_SCHEMA_HINT in sys_prompt
    assert len(sys_prompt) < len(CARD_JSON_SCHEMA_HINT) + 400
    assert len(usr_prompt) <= PREVIEW_MAX_CHARS + 300


def test_card_schema_preserves_critical_quality_invariants():
    # Ensure compact schema retains every grounding/anti-hallucination/rubric directive
    for marker in (
        "grounding",
        "never invent",
        "personal_fit",
        "usefulness_signals",
        "code_blocks",
        "cta",
        "verbatim",
    ):
        assert marker in CARD_JSON_SCHEMA_HINT.lower()
