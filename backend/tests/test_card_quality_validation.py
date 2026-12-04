"""Unit tests for Problem 3 card quality validation: tags, tools, summary CTA & grounding."""

from __future__ import annotations

from types import SimpleNamespace

from app.ai import (
    CARD_JSON_SCHEMA_HINT,
    PREVIEW_CARD_JSON_SCHEMA_HINT,
    estimate_tokens,
    select_tags_for_prompt,
)
from app.services.enrichment import _ground_explanation
from app.services.processing import (
    clean_and_verify_summary,
    is_cta_sentence,
    validate_card_tags,
    validate_card_tools,
)


# ---------------------------------------------------------------------------
# 1) Tags: dictionary cues / raw_text grounding & zero unrelated tag copying
# ---------------------------------------------------------------------------


def test_tags_block_unrelated_approved_bait_on_godot_card():
    """Modeled on 1a97a58c: Godot/Blender game dev video must NOT inherit Claude/reels/reference/design/motion."""
    approved = ["AI монтаж", "Claude", "reels", "design", "motion", "reference"]
    raw_text = (
        "[0:01] Сегодня сделаем 3D игру Wild Waste на движке Godot и Blender.\n"
        "[10:02] И вот такой у нас получился интерфейс управления инвентарем.\n"
        "[23:05] На экране представлен таймлайн, как этот проект развивался.\n"
        "[25:36] Экран загрузки с логотипом Godot."
    )
    # Prompt selection injects zero unrelated bait tags
    assert select_tags_for_prompt(approved, raw_text) == []

    # Post-LLM validator rejects all 6 unrelated tags while keeping genuinely grounded ones
    tag_map = {t.lower(): t for t in approved}
    validated = validate_card_tags(
        approved + ["Godot", "Blender", "gamedev"],
        raw_text=raw_text,
        source_type="youtube",
        title="Создание 3D игры на Godot и Blender",
        tools=["Godot", "Blender"],
        tag_map=tag_map,
    )
    assert "Claude" not in validated
    assert "reference" not in validated
    assert "reels" not in validated
    assert "AI монтаж" not in validated
    assert "design" not in validated
    assert "motion" not in validated
    assert "Godot" in validated
    assert "Blender" in validated


def test_tags_keep_genuinely_matching_tags_and_drop_meta_filler():
    """Modeled on 1d1639ca: motion/Claude/design/AI монтаж match content; reels & reference are dropped."""
    approved = ["AI монтаж", "Claude", "reels", "design", "motion", "reference"]
    raw_text = (
        "Автор: Codearia\n"
        "Библиотека промптов для моушн-графики и 3D-анимаций кодом в Claude и Cursor "
        "вместо классического видеоредактора After Effects. Дизайн сцен на Three.js."
    )
    prompt_tags = select_tags_for_prompt(approved, raw_text)
    assert "reference" not in prompt_tags
    assert "reels" not in prompt_tags
    assert set(prompt_tags) == {"AI монтаж", "Claude", "design", "motion"}

    tag_map = {t.lower(): t for t in approved}
    validated = validate_card_tags(
        approved,
        raw_text=raw_text,
        source_type="article",
        title="Библиотека промптов для моушн-графики в Claude",
        tools=["Claude", "Cursor", "Three.js"],
        tag_map=tag_map,
    )
    assert "reference" not in validated
    assert "reels" not in validated
    assert set(validated) == {"AI монтаж", "Claude", "design", "motion"}


def test_reels_tag_not_added_merely_for_instagram_source_type():
    raw_text = "AgentReach — бесплатный Python инструмент на GitHub для парсинга LinkedIn без API."
    validated = validate_card_tags(
        ["reels", "reference", "Claude", "Python", "GitHub"],
        raw_text=raw_text,
        source_type="instagram",
        tools=["GitHub", "Python"],
    )
    assert "reels" not in validated
    assert "reference" not in validated
    assert "Claude" not in validated
    assert set(validated) == {"Python", "GitHub"}


# ---------------------------------------------------------------------------
# 2) Tools: raw_text exact/fuzzy >= 0.85, no person names, no ASR/OCR garbage
# ---------------------------------------------------------------------------


def test_tools_reject_people_names_roles_and_keep_real_software():
    """Modeled on c4786ed4: Sarah Chen / Growth Marcus Webb / Founder Diego Ruiz / Marketing Lead dropped."""
    raw_text = (
        "AgentReach на GitHub ставится на Python 3.10 и запускается в Cursor.\n"
        "На экране: Sarah Chen — Marketing Lead, Growth Marcus Webb, Founder Diego Ruiz.\n"
        "Меня зовут Иван Петров, подпишись на Тгк Алексей Смирнов."
    )
    tools = [
        "GitHub",
        "Cursor",
        "Python 3.10",
        "Sarah Chen",
        "Growth Marcus Webb",
        "Founder Diego Ruiz",
        "Marketing Lead",
        "Иван Петров",
        "Алексей Смирнов",
    ]
    cleaned = validate_card_tools(tools, raw_text=raw_text)
    assert cleaned == ["GitHub", "Cursor", "Python 3.10"]


def test_tools_reject_asr_ocr_garbage_and_ui_disclosures():
    """Modeled on 1a97a58c: G5T6 Astra, Sed CL, Eleven Laps, Synx AI, AI Generation Disclosure dropped."""
    raw_text = (
        "[0:10] Используем Godot, Blender и Codex для сборки сцен.\n"
        "[1:15] Озвучка через Eleven Laps и синтаксис в Syntax AI, модель Fable 5.1 и G5T6 Astra.\n"
        "[2:00] Уведомления шлём через Telegram Bot, еще мелькал Synx AI и Sed CL.\n"
        "[On-screen OCR]\n"
        "[OCR 0:05] AI Generation Disclosure\n"
        "[OCR 0:12] F5 F6 F7 F8\n"
    )
    tools = [
        "Codex",
        "G5T6 Astra",
        "Syntax AI",
        "Sed CL",
        "Eleven Laps",
        "Fable 5.1",
        "Telegram Bot",
        "Synx AI",
        "AI Generation Disclosure",
        "F5 F6 F7 F8",
        "Godot",
        "Blender",
    ]
    cleaned = validate_card_tools(tools, raw_text=raw_text)
    assert cleaned == ["Codex", "Syntax AI", "Fable 5.1", "Telegram Bot", "Godot", "Blender"]


def test_tools_fuzzy_threshold_085_and_no_cross_line_stitching():
    """Accept exact or fuzzy >= 0.85 within same segment; reject < 0.85 and cross-line UI chrome (1d1639ca)."""
    raw_text = (
        "Анимированные компоненты для React\n"
        "Codearia Frontend\n"
        "Доступно с подпиской Codearia Pro, работает в VS Code и Three.js.\n"
        "Также упоминается ElevenLabs и Agent Reach.\n"
    )
    tools = [
        "Codearia Pro",             # exact
        "VS Code",                  # exact
        "Three.js",                 # exact
        "ElevenLab",                # fuzzy 9/10 -> ratio 0.947 >= 0.85
        "AgentReach",               # fused exact match with "Agent Reach"
        "React Codearia Frontend",  # cross-line stitch -> must be rejected
        "Midjourney",               # completely absent -> rejected
        "ElevenXXX",                # fuzzy < 0.85 -> rejected
    ]
    cleaned = validate_card_tools(tools, raw_text=raw_text)
    assert cleaned == ["Codearia Pro", "VS Code", "Three.js", "ElevenLab", "AgentReach"]


# ---------------------------------------------------------------------------
# 3) Summary: CTA removal & zero-LLM lightweight fact-check against raw_text
# ---------------------------------------------------------------------------


def test_summary_strips_comment_and_link_ctas_on_real_bad_cards():
    # c4786ed4
    raw_c4 = (
        "AgentReach — открытый проект с более 60 000 звёзд на GitHub, скрейпит LinkedIn, "
        "YouTube, Instagram без API. Устанавливается одной командой и запускается в Cursor или терминале. "
        "Напиши слово AGENT в комментариях чтобы получить ссылку."
    )
    summ_c4 = (
        "AgentReach — открытый проект с более 60 000 звёзд на GitHub, позволяющий скрейпить LinkedIn, "
        "YouTube, Instagram и другие платформы без оплаты API. "
        "Достаточно установить его одной командой и запустить в Cursor или терминале, после чего открывается доступ к полному интернету. "
        "Попробуй сейчас, написав запрос в комментариях, и получи прямую ссылку на репозиторий."
    )
    cleaned_c4 = clean_and_verify_summary(summ_c4, raw_text=raw_c4, tools=["GitHub", "Cursor"])
    assert "комментариях" not in cleaned_c4.lower()
    assert "попробуй" not in cleaned_c4.lower()
    assert "60 000" in cleaned_c4
    assert "AgentReach" in cleaned_c4

    # f6de7767
    raw_f6 = (
        "HR сначала проверяет резюме через ATS-систему. "
        "CVGen — сервис на ИИ, который создаёт, обновляет и оптимизирует резюме и сопроводительные письма."
    )
    summ_f6 = (
        "HR сначала проверяет резюме через ATS-систему, поэтому без совместимости ваше письмо может не увидеть рекрутер. "
        "CVGen — сервис, который с помощью ИИ создаёт, обновляет и оптимизирует резюме под требования вакансий, а также генерирует сопроводительные письма. "
        "Попробуйте бесплатно по ссылке и получите готовое ATS-совместимое резюме без водяных знаков."
    )
    cleaned_f6 = clean_and_verify_summary(summ_f6, raw_text=raw_f6)
    assert "попробуйте бесплатно" not in cleaned_f6.lower()
    assert "по ссылке" not in cleaned_f6.lower()
    assert "CVGen" in cleaned_f6

    # 1d1639ca
    raw_1d = (
        "Codearia запустила библиотеку промптов для моушн-графики и 3D-сцен через ИИ без After Effects. "
        "В каталоге собраны сотни роликов с примерами и промптами."
    )
    summ_1d = (
        "Codearia запустила библиотеку промптов для создания моушн-графики и 3D-сцен через ИИ без классических видеоредакторов вроде After Effects. "
        "В каталоге собраны сотни роликов с примерами и исходными промптами для генерации графики кодом. "
        "Используйте каталог для быстрого поиска референсов и переноса готовых анимационных паттернов в свои задачи."
    )
    cleaned_1d = clean_and_verify_summary(summ_1d, raw_text=raw_1d, tools=["After Effects"])
    assert "используйте каталог" not in cleaned_1d.lower()
    assert "Codearia" in cleaned_1d


def test_summary_lightweight_fact_check_drops_hallucinated_numbers_and_entities():
    raw_text = (
        "SQLite FTS5 ускоряет полнотекстовый поиск в локальном приложении Chronicum. "
        "Индекс обновляется триггерами при сохранении карточки."
    )
    summary = (
        "SQLite FTS5 ускоряет полнотекстовый поиск в локальном приложении Chronicum за счёт триггеров. "
        "В тесте на 250000 записей Elasticsearch и Kibana дали прирост скорости на 94.5%. "
        "Напиши слово ПОИСК в комментариях чтобы забрать конфиг."
    )
    cleaned = clean_and_verify_summary(summary, raw_text=raw_text, tools=["SQLite FTS5"])
    assert "SQLite FTS5" in cleaned
    assert "250000" not in cleaned
    assert "Elasticsearch" not in cleaned
    assert "комментариях" not in cleaned.lower()


def test_summary_falls_back_to_grounded_main_idea_when_summary_is_pure_cta():
    raw_text = "Cursor MCP позволяет подключить локальную базу знаний напрямую к редактору."
    cleaned = clean_and_verify_summary(
        "Подпишитесь на канал и напишите в комментариях кодовое слово MCP, чтобы получить ссылку!",
        raw_text=raw_text,
        main_idea="Cursor MCP подключает локальную базу знаний к редактору.",
        tools=["Cursor"],
    )
    assert "подпишитесь" not in cleaned.lower()
    assert "Cursor MCP" in cleaned


def test_enrichment_strips_cta_from_explanation_and_digest():
    assert is_cta_sentence("Напиши слово ГАЙД в комментариях и забирай ссылку.")
    assert is_cta_sentence("Попробуйте бесплатно по ссылке в профиле!")
    assert not is_cta_sentence("Godot и Blender используются для сборки 3D-сцены.")

    raw_text = "Godot 4 поддерживает экспорт моделей из Blender в формате glTF."
    m = SimpleNamespace(
        raw_text=raw_text,
        summary="Godot 4 импортирует glTF из Blender. Подпишись на канал и напиши в комментариях!",
        main_idea="Экспорт моделей из Blender в Godot 4 через glTF.",
        digest="Godot 4 поддерживает экспорт моделей из Blender в формате glTF.",
        key_ideas=["Экспорт через glTF сохраняет материалы", "Напиши слово ФАЙЛ в комментариях"],
        practical_takeaways=["Открыть Blender и экспортировать сцену в glTF", "Попробуйте бесплатно по ссылке"],
        tools=["Godot", "Blender"],
        technologies=[],
        links=[],
        source_url="",
    )
    expl = (
        "Godot 4 поддерживает экспорт моделей из Blender в формате glTF.\n"
        "Напиши в комментариях слово GODOT чтобы забрать шаблон!"
    )
    grounded = _ground_explanation(expl, m)
    assert "Godot 4" in grounded
    assert "комментариях" not in grounded.lower()


def test_age22_prompt_token_budget_preserved():
    """Ensure Problem 3 prompt additions stayed within AGE-22 compact token budget."""
    assert len(CARD_JSON_SCHEMA_HINT) <= 2300
    assert estimate_tokens(CARD_JSON_SCHEMA_HINT) <= 680
    assert len(PREVIEW_CARD_JSON_SCHEMA_HINT) <= 1050
