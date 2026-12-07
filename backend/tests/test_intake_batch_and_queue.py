"""Tests for Task 2: multi-item batch splitting + paced FIFO intake queue with backpressure."""

from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api import routes as api_routes
from app.config import Settings
from app.db import Base, get_session
from app.main import app as fastapi_app
from app.models import EntryKind, Material, ProcessingStatus
from app.services import composer as composer_mod
from app.services import queue as queue_mod
from app.services.intake_splitter import (
    extract_clean_urls,
    has_one_card_intent,
    split_intake_items,
)

_JOB_SEARCH_CHANNELS_LIST = (
    "Поиск работы\n"
    "\n"
    "Каналы:\n"
    "https://t.me/easy_python_job\n"
    "https://t.me/remote_python_jobs\n"
    "https://t.me/pythonrabota\n"
    "https://t.me/job_python\n"
    "https://t.me/p_rabota\n"
    "https://t.me/uzdev_jobs\n"
    "https://t.me/relocatesme\n"
    "https://t.me/uzpythonjobs\n"
    "https://t.me/pythonpythonjobs\n"
    "https://t.me/python_djangojobs\n"
    "https://t.me/young_intern\n"
    "https://t.me/pythonl\n"
    "https://t.me/ITworksUz\n"
    "@holder_job_devs\n"
    "\n"
    "Группы:\n"
    "https://t.me/jobs_it\n"
    "https://t.me/python_django_work\n"
    "https://t.me/python_jobs\n"
    "@django_jobs\n"
    "\n"
    "Джоб-борды (удалёнка): arc.dev, remoteok.com, weworkremotely.com, remote.co, "
    "jobspresso.co, himalayas.app, nodesk.co\n"
    "Фриланс: toptal.com, upwork.com, guru.com, freelancer.com\n"
    "Стартапы: wellfound.com, workatastartup.com, ycombinator.com/jobs\n"
    "Агрегаторы: linkedin.com, glassdoor.com, indeed.com, simplyhired.com\n"
    "Python/Backend: pythonjobshq.com, djangojobs.net, fastapijobs.com\n"
    "Совет: для первого захода — arc.dev + wellfound + LinkedIn Remote.\n"
)


async def _make_session_factory(tmp_path: Path, name: str = "batch_test.db"):
    db_path = tmp_path / name
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


# ---------------------------------------------------------------------------
# 1. Deterministic batch splitter tests
# ---------------------------------------------------------------------------


def test_split_multi_urls_with_labels_comments_and_dedup():
    raw = (
        "Вот ссылки на разбор:\n"
        "Видео про монтаж:\n"
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=share\n"
        "1. https://instagram.com/reel/AbCdEf123/?igsh=xyz — крутой рилс\n"
        "2. https://instagram.com/p/AbCdEf123/ (дубликат того же шорткода)\n"
        "Статья про SQLite: https://habr.com/ru/articles/123456/.\n"
    )
    units = split_intake_items(raw, mode="auto")
    assert len(units) == 3
    assert [u.kind for u in units] == ["url", "url", "url"]
    assert units[0].text == "https://www.youtube.com/watch?v=dQw4w9WgXcQ&feature=share"
    assert units[1].text == "https://instagram.com/reel/AbCdEf123/?igsh=xyz"
    assert units[2].text == "https://habr.com/ru/articles/123456/"


def test_split_mixed_urls_and_independent_tasks_and_rules():
    raw = (
        "- https://youtu.be/11111111111 — посмотреть доклад про агентов\n"
        "- Задача: обновить прайс на лендинге и отправить КП клиенту\n"
        "- Правило: всегда проверять лимиты Groq перед прогоном батча\n"
        "- https://habr.com/ru/articles/777777/\n"
    )
    units = split_intake_items(raw, mode="auto")
    assert len(units) == 4
    assert units[0].kind == "url"
    assert units[0].text == "https://youtu.be/11111111111"
    assert units[1].kind == "note"
    assert units[1].entry_kind == EntryKind.TASK.value
    assert "обновить прайс" in units[1].text
    assert units[2].kind == "note"
    assert units[2].entry_kind == EntryKind.RULE.value
    assert "лимиты Groq" in units[2].text
    assert units[3].kind == "url"
    assert units[3].text == "https://habr.com/ru/articles/777777/"


def test_split_numbered_and_bulleted_lists_with_generic_header():
    raw = (
        "Задачи на завтра:\n"
        "1. Купить домен для нового проекта\n"
        "   и настроить DNS записи\n"
        "2. Созвониться с дизайнером в 14:00\n"
        "3. Выложить кейс в портфолио\n"
    )
    units = split_intake_items(raw, mode="auto")
    assert len(units) == 3
    assert all(u.kind == "note" for u in units)
    assert "Купить домен" in units[0].text and "DNS" in units[0].text
    assert "дизайнером" in units[1].text
    assert "портфолио" in units[2].text


def test_split_explicit_dividers_and_prefixes():
    by_divider = (
        "Первая идея про Telegram-бота для клиники.\n"
        "---\n"
        "Вторая мысль: добавить экспорт карточек в Obsidian.\n"
        "===\n"
        "https://example.com/article-one"
    )
    units = split_intake_items(by_divider, mode="auto")
    assert len(units) == 3
    assert [u.kind for u in units] == ["note", "note", "url"]

    by_prefix = (
        "Задача: настроить бэкап SQLite\n"
        "Идея: сделать дайджест раз в неделю\n"
        "Правило: не коммитить .env и ключи\n"
    )
    p_units = split_intake_items(by_prefix, mode="auto")
    assert len(p_units) == 3
    assert [u.entry_kind for u in p_units] == [
        EntryKind.TASK.value,
        EntryKind.KNOWLEDGE.value,
        EntryKind.RULE.value,
    ]


def test_split_plain_lines_in_task_mode():
    raw = (
        "Проверить индексацию сайта\n"
        "Починить автодеплой на VPS\n"
        "Подготовить демо для заказчика\n"
    )
    units = split_intake_items(raw, mode="task")
    assert len(units) == 3
    assert all(u.kind == "note" and u.entry_kind == EntryKind.TASK.value for u in units)


def test_narrative_post_with_reference_urls_stays_one_card():
    """TG/article prose with a couple of links must NOT explode into paragraph junk cards."""
    raw = (
        "📸 Разработчик сделал бесплатную замену коробке за $799, которая умеет искать по записям с камер\n\n"
        "https://github.com/seeARMS/keystone\n\n"
        "Поиск появляется прямо в UniFi Protect. Для него не нужна отдельная видеокарта или подписка "
        "на нейросеть. Если хочется ещё и получать описания событий вроде «белая машина свернула во двор», "
        "можно отдельно подключить модель через Ollama или облачный API. Keystone умеет индексировать и старые события,\n\n"
        "Главное ограничение: нужен UniFi Protect 7.3 или новее. Если у тебя просто Wi-Fi-камера со своим "
        "приложением, Keystone сам по себе поиск туда не добавит. На сайте можно посмотреть, как выглядят "
        "результаты поиска и панель на тестовых данных.\n\n"
        "https://keystone.armstr.ng/\n\n"
        "Штука нишевая, но если у вас где-то на работе/дома есть камеры, может пригодиться."
    )
    units = split_intake_items(raw, mode="auto")
    assert len(units) == 1
    assert units[0].kind == "note"
    assert "https://github.com/seeARMS/keystone" in units[0].text
    assert "https://keystone.armstr.ng/" in units[0].text
    assert "UniFi Protect" in units[0].text


def test_preserves_cohesive_note_code_blocks_and_howto_guides():
    # Multi-paragraph cohesive essay stays 1 card
    essay = (
        "Сегодня разобрал воронку продаж за последний месяц.\n\n"
        "Главный вывод: конверсия падает на втором касании из-за долгого ответа менеджера.\n\n"
        "Нужно перестроить регламент SLA до 15 минут."
    )
    assert len(split_intake_items(essay, mode="auto")) == 1

    # Code fence with URLs & dividers stays intact as 1 card
    with_code = (
        "Шпаргалка по nginx:\n"
        "```nginx\n"
        "# https://example.com/inside-code\n"
        "---\n"
        "- item 1\n"
        "- item 2\n"
        "```"
    )
    code_units = split_intake_items(with_code, mode="auto")
    assert len(code_units) == 1
    assert code_units[0].kind == "note"
    assert extract_clean_urls(with_code) == []

    # Instructional how-to guide with dependent steps stays 1 card
    howto = (
        "Как развернуть FastAPI на VPS:\n"
        "1. Установить Python 3.12\n"
        "2. Создать виртуальное окружение\n"
        "3. Запустить gunicorn\n"
    )
    assert len(split_intake_items(howto, mode="auto")) == 1

    # Single prose paragraph with inline URL stays 1 note card
    inline_note = (
        "Сегодня созвонились с клиентом и подробно разобрали архитектуру, бюджет, сроки, "
        "интеграцию с CRM и требования безопасности. Спецификацию держим тут "
        "https://example.com/spec и вернёмся к правкам в четверг после финального ревью команды."
    )
    inline_units = split_intake_items(inline_note, mode="auto")
    assert len(inline_units) == 1
    assert inline_units[0].kind == "note"


def test_url_with_query_mark_not_misclassified_as_search():
    assert composer_mod.classify_intent("https://www.youtube.com/watch?v=abc12345678") == "url"
    assert (
        composer_mod.classify_intent(
            "- Проверить как работает RAG?\n- Настроить резервное копирование"
        )
        == "batch"
    )
    assert composer_mod.classify_intent("Как работает RAG?") == "search"


def test_job_search_channel_list_splits_without_one_card_intent():
    """Multi t.me / board paste (Поиск работы) still becomes many URL cards by default."""
    units = split_intake_items(_JOB_SEARCH_CHANNELS_LIST, mode="auto")
    url_units = [u for u in units if u.kind == "url"]
    assert len(url_units) >= 15
    assert not has_one_card_intent(_JOB_SEARCH_CHANNELS_LIST)
    assert composer_mod.classify_intent(_JOB_SEARCH_CHANNELS_LIST) == "batch"


def test_one_card_intent_keeps_job_search_list_as_single_note():
    """Explicit RU/EN one-card request → one note unit, no URL-line split."""
    ru = "Сделай одной карточкой\n\n" + _JOB_SEARCH_CHANNELS_LIST
    assert has_one_card_intent(ru)
    ru_units = split_intake_items(ru, mode="auto")
    assert len(ru_units) == 1
    assert ru_units[0].kind == "note"
    assert "https://t.me/easy_python_job" in ru_units[0].text
    assert "remoteok.com" in ru_units[0].text
    assert "одной карточкой" not in ru_units[0].text.lower()
    assert composer_mod.classify_intent(ru) == "note"

    en = "keep as one note\n\n" + _JOB_SEARCH_CHANNELS_LIST
    en_units = split_intake_items(en, mode="auto")
    assert len(en_units) == 1
    assert en_units[0].kind == "note"
    assert "t.me/python_jobs" in en_units[0].text

    inline = "Поиск работы — не дробить\nhttps://t.me/a\nhttps://t.me/b\n"
    assert has_one_card_intent(inline)
    inline_units = split_intake_items(inline, mode="knowledge")
    assert len(inline_units) == 1
    assert inline_units[0].kind == "note"
    assert "https://t.me/a" in inline_units[0].text
    assert "https://t.me/b" in inline_units[0].text


# ---------------------------------------------------------------------------
# 2. Intake paths: /api/composer, /api/materials/note, /api/materials/url, Telegram bot
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_api_intake_paths_create_separate_cards_and_use_batch_queue(
    tmp_path: Path, monkeypatch
):
    engine, factory = await _make_session_factory(tmp_path, "api_batch.db")
    fake_settings = Settings(
        storage_path=str(tmp_path / "files"),
        web_api_token="tok-batch",
    )
    monkeypatch.setattr("app.config.get_settings", lambda: fake_settings)
    monkeypatch.setattr("app.api.deps.get_settings", lambda: fake_settings)

    single_calls: list[str] = []
    batch_calls: list[list[tuple[str, str | None]]] = []

    async def fake_single(mid: str, force_full: bool = False):
        single_calls.append(mid)

    async def fake_batch(items: list[tuple[str, str | None]], force_full: bool = False):
        batch_calls.append(list(items))

    monkeypatch.setattr(api_routes, "_enqueue", fake_single)
    monkeypatch.setattr(api_routes, "_enqueue_batch", fake_batch)

    async def _override_session():
        async with factory() as s:
            yield s

    fastapi_app.dependency_overrides[get_session] = _override_session
    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        headers = {"Authorization": "Bearer tok-batch"}
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1) POST /api/composer with mixed URLs + tasks
            r1 = await client.post(
                "/api/composer",
                headers=headers,
                json={
                    "mode": "auto",
                    "text": (
                        "https://youtu.be/aaaaaaaaaaa — доклад\n"
                        "https://habr.com/ru/articles/555555/\n\n"
                        "Задача: обновить онбординг в боте"
                    ),
                },
            )
            assert r1.status_code == 200, r1.text
            d1 = r1.json()
            assert d1["intent"] == "batch"
            assert len(d1["items"]) == 3
            assert len(batch_calls) == 1
            assert len(batch_calls[0]) == 3

            # 2) POST /api/materials/note with bulleted tasks splits into 2 separate cards
            r2 = await client.post(
                "/api/materials/note",
                headers=headers,
                json={
                    "text": "- Первая самостоятельная идея\n- Вторая самостоятельная идея",
                },
            )
            assert r2.status_code == 200, r2.text
            d2 = r2.json()
            assert len(d2["items"]) == 2
            assert len(batch_calls) == 2
            assert len(batch_calls[1]) == 2

            # 3) POST /api/materials/url with multiple URLs splits into 2 separate URL cards
            r3 = await client.post(
                "/api/materials/url",
                headers=headers,
                json={
                    "url": "https://youtu.be/bbbbbbbbbbb\nhttps://example.org/post-2",
                },
            )
            assert r3.status_code == 200, r3.text
            d3 = r3.json()
            assert len(d3["items"]) == 2
            assert len(batch_calls) == 3
            assert len(batch_calls[2]) == 2

        async with factory() as s:
            rows = (await s.execute(select(Material))).scalars().all()
            assert len(rows) == 7
            task_rows = [m for m in rows if m.entry_kind == EntryKind.TASK.value]
            assert len(task_rows) == 1
    finally:
        fastapi_app.dependency_overrides.pop(get_session, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_telegram_on_text_splits_batch_and_preserves_chat_id(
    tmp_path: Path, monkeypatch
):
    bot_main = importlib.import_module("app.bot.main")
    engine, factory = await _make_session_factory(tmp_path, "bot_batch.db")
    fake_settings = Settings(
        telegram_owner_id=42,
        groq_api_key="gsk_test_key",
    )
    monkeypatch.setattr(bot_main, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(bot_main, "SessionLocal", factory)

    batch_dispatched: list[list[tuple[str, str | None]]] = []

    async def fake_enqueue_batch(items, force_full=False):
        batch_dispatched.append(list(items))

    monkeypatch.setattr(bot_main, "enqueue_batch", fake_enqueue_batch)
    monkeypatch.setattr(bot_main, "enqueue", AsyncMock())

    try:
        dp = bot_main.create_dispatcher()
        text_handler = dp.message.handlers[-1].callback
        replies: list[str] = []

        class _FakeMsg:
            text = (
                "1. https://youtu.be/ccccccccccc\n"
                "2. Задача: сделать отчёт по рекламе\n"
                "3. Правило: всегда тестировать вебхук после деплоя"
            )
            from_user = SimpleNamespace(id=42)
            chat = SimpleNamespace(id=999)

            async def answer(self, txt, **_kw):
                replies.append(txt)

        await text_handler(_FakeMsg())

        assert len(batch_dispatched) == 1
        assert len(batch_dispatched[0]) == 3
        assert replies and "Принято 3" in replies[0]

        async with factory() as s:
            rows = (await s.execute(select(Material))).scalars().all()
            assert len(rows) == 3
            assert all(m.telegram_chat_id == 999 for m in rows)
            kinds = sorted(m.entry_kind for m in rows)
            assert kinds == [
                EntryKind.KNOWLEDGE.value,
                EntryKind.RULE.value,
                EntryKind.TASK.value,
            ]
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. Paced FIFO batch queue, backpressure, watchdog safety, shared 429 retry
# ---------------------------------------------------------------------------


def test_parse_rate_limit_wait_seconds():
    assert queue_mod.is_rate_limit_message("Error 429: Rate limit reached, try again in 1m10s")
    assert queue_mod.is_rate_limit_message("RESOURCE_EXHAUSTED: quota exceeded")
    assert not queue_mod.is_rate_limit_message("Connection refused")

    assert queue_mod.parse_rate_limit_wait_seconds("Please try again in 1m10s") == pytest.approx(71.5)
    assert queue_mod.parse_rate_limit_wait_seconds("retry after 12s") == pytest.approx(13.5)
    assert queue_mod.parse_rate_limit_wait_seconds("429 too many requests", retry_index=0, base_wait=30.0) == 30.0
    assert queue_mod.parse_rate_limit_wait_seconds("429 too many requests", retry_index=1, base_wait=30.0) == 60.0


@pytest.mark.asyncio
async def test_paced_batch_queue_enforces_concurrency_fifo_and_watchdog_safety(
    tmp_path: Path, monkeypatch
):
    queue_mod._reset_semaphores_for_tests()
    queue_mod._in_flight.clear()
    queue_mod._lite_tasks.clear()

    engine, factory = await _make_session_factory(tmp_path, "queue_pace.db")
    old_ts = datetime.now(timezone.utc) - timedelta(minutes=5)
    async with factory() as s:
        for i in range(4):
            s.add(
                Material(
                    id=f"m-{i}",
                    source_type="web",
                    source_url=f"https://example.com/{i}",
                    processing_status=ProcessingStatus.QUEUED.value,
                    created_at=old_ts,
                    updated_at=old_ts,
                )
            )
        await s.commit()

    fake_settings = Settings(
        chronicum_lite=True,
        job_concurrency=6,
        batch_concurrency=1,
        batch_delay_sec=0.03,
        batch_instagram_delay_sec=0.05,
        batch_stagger_sec=0.0,
        batch_rate_limit_retries=1,
        batch_rate_limit_wait_sec=0.02,
    )
    monkeypatch.setattr(queue_mod, "get_settings", lambda: fake_settings)

    started_order: list[str] = []
    start_times: list[float] = []
    running_now = 0
    max_running = 0
    first_started = asyncio.Event()
    release_first = asyncio.Event()

    async def fake_run_lite_job(material_id: str, force_full: bool = False):
        nonlocal running_now, max_running
        running_now += 1
        max_running = max(max_running, running_now)
        started_order.append(material_id)
        start_times.append(asyncio.get_running_loop().time())
        try:
            if material_id == "m-0":
                first_started.set()
                await release_first.wait()
            else:
                await asyncio.sleep(0.01)
        finally:
            running_now -= 1

    monkeypatch.setattr(queue_mod, "_run_lite_job", fake_run_lite_job)

    try:
        added = await queue_mod.enqueue_batch_materials(
            [(f"m-{i}", "web") for i in range(4)]
        )
        assert added == 4
        await asyncio.wait_for(first_started.wait(), timeout=2.0)

        # While m-0 is running and m-1..m-3 wait in the paced batch queue,
        # the orphan watchdog must NOT re-enqueue them out of turn.
        assert queue_mod.is_batch_queued("m-1")
        affected = await queue_mod.reap_stale_lite_jobs(factory, orphan_after_sec=1.0)
        assert affected == []

        release_first.set()
        # Wait until batch queue drains completely
        for _ in range(100):
            if queue_mod.batch_queue_size() == 0 and not queue_mod.active_lite_jobs():
                break
            await asyncio.sleep(0.02)

        assert started_order == ["m-0", "m-1", "m-2", "m-3"]
        assert max_running == 1
        # Verify pacing delay was respected between items
        assert (start_times[3] - start_times[1]) >= 0.05
    finally:
        await queue_mod.shutdown_lite_queue(timeout=0.5)
        await engine.dispose()


@pytest.mark.asyncio
async def test_paced_batch_queue_retries_rate_limit_with_shared_cooldown(monkeypatch):
    queue_mod._reset_semaphores_for_tests()
    queue_mod._in_flight.clear()
    queue_mod._lite_tasks.clear()

    fake_settings = Settings(
        chronicum_lite=True,
        job_concurrency=4,
        batch_concurrency=2,
        batch_delay_sec=0.0,
        batch_instagram_delay_sec=0.0,
        batch_stagger_sec=0.0,
        batch_rate_limit_retries=2,
        batch_rate_limit_wait_sec=0.04,
        batch_max_consecutive_rate_limits=3,
    )
    monkeypatch.setattr(queue_mod, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(queue_mod, "_reset_material_queued_for_retry", AsyncMock())

    attempts: dict[str, int] = {"rl-1": 0, "rl-2": 0}
    completed: list[str] = []

    async def fake_run_lite_job(material_id: str, force_full: bool = False):
        attempts[material_id] = attempts.get(material_id, 0) + 1
        if material_id == "rl-1" and attempts[material_id] == 1:
            raise RuntimeError("429 Too Many Requests: Rate limit reached")
        completed.append(material_id)

    monkeypatch.setattr(queue_mod, "_run_lite_job", fake_run_lite_job)

    try:
        await queue_mod.enqueue_batch_materials([("rl-1", "web"), ("rl-2", "web")])
        for _ in range(100):
            if queue_mod.batch_queue_size() == 0 and not queue_mod.active_lite_jobs():
                break
            await asyncio.sleep(0.02)

        assert attempts["rl-1"] == 2
        assert attempts["rl-2"] == 1
        assert sorted(completed) == ["rl-1", "rl-2"]
        assert queue_mod._rate_limit_gate.consecutive_rl_failures == 0
        assert queue_mod._rate_limit_gate.circuit_open is False
    finally:
        await queue_mod.shutdown_lite_queue(timeout=0.5)


@pytest.mark.asyncio
async def test_paced_batch_queue_circuit_breaker_trips_on_consecutive_429(monkeypatch):
    queue_mod._reset_semaphores_for_tests()
    queue_mod._in_flight.clear()
    queue_mod._lite_tasks.clear()

    fake_settings = Settings(
        chronicum_lite=True,
        job_concurrency=4,
        batch_concurrency=1,
        batch_delay_sec=0.0,
        batch_instagram_delay_sec=0.0,
        batch_stagger_sec=0.0,
        batch_rate_limit_retries=0,
        batch_rate_limit_wait_sec=0.0,
        batch_max_consecutive_rate_limits=2,
    )
    monkeypatch.setattr(queue_mod, "get_settings", lambda: fake_settings)

    async def always_429(material_id: str, force_full: bool = False):
        raise RuntimeError("429 rate limit exceeded")

    monkeypatch.setattr(queue_mod, "_run_lite_job", always_429)

    try:
        await queue_mod.enqueue_batch_materials([("cb-1", "web"), ("cb-2", "web")])
        for _ in range(100):
            if queue_mod.batch_queue_size() == 0 and not queue_mod.active_lite_jobs():
                break
            await asyncio.sleep(0.02)

        assert queue_mod._rate_limit_gate.consecutive_rl_failures == 2
        assert queue_mod._rate_limit_gate.circuit_open is True
    finally:
        await queue_mod.shutdown_lite_queue(timeout=0.5)
