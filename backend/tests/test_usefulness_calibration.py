"""AGE-62: usefulness_score must not collapse to ~1 when the LLM echoes schema placeholders."""

from __future__ import annotations

from app.ai import CARD_JSON_SCHEMA_HINT, PREVIEW_CARD_JSON_SCHEMA_HINT
from app.ai.schemas import KnowledgeCard, UsefulnessSignals


def _card(**overrides) -> KnowledgeCard:
    base = dict(
        title="Как оформить Windows 11 через Windhawk",
        summary="Пошаговый гайд: Windhawk, Taskbar Styler (DockLike), Start Menu Styler, Wallpaper Engine.",
        main_idea="Кастомизация Windows 11 без мощного ПК через моды Windhawk.",
        digest="Установи Windhawk\nВключи Windows 11 Taskbar Styler → DockLike\nДобавь Start Menu Styler → TranslucentStartMenu\nПоставь Wallpaper Engine",
        key_ideas=["Моды Windhawk меняют UI без тяжёлых тем"],
        practical_takeaways=[
            "Установи Windhawk с windhawk.net",
            "Включи мод Windows 11 Taskbar Styler и тему DockLike",
            "Добавь Windows 11 Start Menu Styler с темой TranslucentStartMenu",
        ],
        tools=["Windhawk", "Wallpaper Engine"],
        technologies=[],
        links=[],
        category="Дизайн",
        tags=["windows", "windhawk"],
        usefulness_signals=UsefulnessSignals(
            actionability=1, novelty=1, specificity=1, reuse_likelihood=1, personal_fit=1
        ),
        usefulness_score=5,
        usefulness_reason="profile fit + weakest signal",
    )
    base.update(overrides)
    return KnowledgeCard(**base)


def test_schema_echo_all_ones_does_not_collapse_playbook_to_one():
    card = _card()
    assert card.usefulness_score >= 6
    assert card.usefulness_score <= 8  # github/установи claim without links → ≤7, else mid-high
    assert card.usefulness_signals.personal_fit == 3
    assert card.usefulness_signals.actionability >= 3
    assert "profile fit + weakest signal" not in (card.usefulness_reason or "").lower()


def test_schema_echo_detected_by_all_ones_even_with_custom_reason():
    card = _card(usefulness_reason="кастомная причина при нулевых сигналах")
    assert card.usefulness_score >= 6
    assert card.usefulness_signals.personal_fit == 3


def test_intentional_low_fit_still_caps_when_signals_real():
    card = _card(
        usefulness_signals=UsefulnessSignals(
            actionability=4, novelty=3, specificity=4, reuse_likelihood=4, personal_fit=1
        ),
        usefulness_reason="anti-focus: не про текущие цели",
        usefulness_score=9,
    )
    # Real personal_fit=1 must still hard-cap (not treated as schema echo)
    assert card.usefulness_score <= 3
    assert card.usefulness_signals.personal_fit == 1


def test_mid_signals_neutral_fit_lands_default_solid():
    card = _card(
        usefulness_signals=UsefulnessSignals(
            actionability=3, novelty=3, specificity=3, reuse_likelihood=3, personal_fit=3
        ),
        usefulness_reason="базовый обзор с конкретными инструментами",
        usefulness_score=9,
    )
    assert 5 <= card.usefulness_score <= 7


def test_schema_examples_use_mid_signals_not_ones():
    for hint in (CARD_JSON_SCHEMA_HINT, PREVIEW_CARD_JSON_SCHEMA_HINT):
        assert '"actionability":3' in hint
        assert '"personal_fit":3' in hint
        assert '"actionability":1' not in hint
        assert "profile fit + weakest signal" not in hint
        assert "NEVER copy schema example" in hint
