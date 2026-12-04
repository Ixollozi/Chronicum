from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import re
import time
from typing import Sequence
from weakref import WeakKeyDictionary

from app.config import get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

_VIDEO_TYPES = frozenset({"youtube", "instagram", "tiktok", "video"})
_in_flight: dict[str, asyncio.Task] = {}
_lite_tasks: set[asyncio.Task] = set()
_watchdog_task: asyncio.Task | None = None

LITE_TEXT_JOB_TIMEOUT_SEC = 300.0
LITE_VIDEO_JOB_TIMEOUT_SEC = 900.0
LITE_WATCHDOG_INTERVAL_SEC = 60.0
LITE_ORPHAN_AFTER_SEC = 30.0
LITE_STALE_PROCESSING_SEC = 960.0

DEFAULT_RATE_LIMIT_WAIT_SEC = 45.0
MAX_PARSED_COOLDOWN_SEC = 600.0
_BACKPRESSURE_POLL_SEC = 0.05

_RATE_LIMIT_RE = re.compile(
    r"(?:"
    r"\b429\b"
    r"|rate[\s_-]*limit"
    r"|too\s+many\s+requests"
    r"|tokens?\s+per\s+(?:minute|day)"
    r"|requests?\s+per\s+(?:minute|day)"
    r"|resource[_\s-]*exhausted"
    r"|quota\s+exceeded"
    r"|all\s+api\s+keys?\s+(?:exhausted|in\s+cooldown)"
    r"|лимит\w*\s+(?:запрос|токен|api)"
    r"|квот\w*\s+исчерп"
    r")",
    re.I,
)
_RETRY_DURATION_RE = re.compile(
    r"(?:try\s+again\s+in\s+|retry[\s_-]*(?:after|delay|in)\s*[:=]?\s*|повтори\w*\s+через\s*)"
    r"(?:(\d+)\s*h\s*)?(?:(\d+)\s*m(?:in|ин)?\s*)?(\d+(?:\.\d+)?)\s*(ms|мс|s|sec|сек|m|min|мин)?",
    re.I,
)

_job_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
    WeakKeyDictionary()
)
_video_semaphores: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
    WeakKeyDictionary()
)

VIDEO_SLOTS_KEY = "chronicum:video_slots"

_last_job_errors: dict[str, str] = {}
_suppress_fail_notify: set[str] = set()


def is_rate_limit_message(exc_or_msg: object) -> bool:
    """Detect HTTP 429 or Groq/Gemini/provider rate-limit error messages."""
    text = str(exc_or_msg or "")
    return bool(text and _RATE_LIMIT_RE.search(text))


def parse_rate_limit_wait_seconds(
    exc_or_msg: object,
    *,
    retry_index: int = 0,
    base_wait: float = DEFAULT_RATE_LIMIT_WAIT_SEC,
    max_wait: float = MAX_PARSED_COOLDOWN_SEC,
) -> float:
    """Extract retry delay from provider error text, or exponentially back off."""
    text = str(exc_or_msg or "")
    m = _RETRY_DURATION_RE.search(text)
    if m:
        hours = float(m.group(1) or 0.0)
        mins = float(m.group(2) or 0.0)
        val = float(m.group(3) or 0.0)
        unit = (m.group(4) or "s").lower()
        if unit in ("ms", "мс"):
            val_sec = val / 1000.0
        elif unit in ("m", "min", "мин") and not m.group(2):
            val_sec = val * 60.0
        else:
            val_sec = val
        total = hours * 3600.0 + mins * 60.0 + val_sec
        if total > 0:
            return min(max_wait, max(0.5, total + 1.5))

    scale = 2 ** max(0, retry_index)
    return min(max_wait, max(0.0, float(base_wait) * scale))


class AsyncRateLimitGate:
    """Cross-slot shared cooldown + circuit breaker for 429 / exhausted API keys."""

    def __init__(
        self,
        *,
        max_consecutive_failures: int = 3,
        monotonic_fn=time.monotonic,
    ) -> None:
        self.max_consecutive_failures = max(1, int(max_consecutive_failures))
        self._monotonic = monotonic_fn
        self._cooldown_until = 0.0
        self.consecutive_rl_failures = 0
        self.circuit_open = False

    def remaining_cooldown(self) -> float:
        return max(0.0, self._cooldown_until - self._monotonic())

    def trigger_cooldown(self, seconds: float, *, reason: str = "") -> float:
        wait = max(0.0, float(seconds))
        now = self._monotonic()
        target = now + wait
        if target > self._cooldown_until:
            self._cooldown_until = target
        effective = max(0.0, self._cooldown_until - now)
        if effective > 0:
            log.warning(
                "lite_batch_rate_limit_cooldown",
                wait_sec=round(effective, 2),
                reason=str(reason)[:160],
            )
        return effective

    async def wait_if_cooling(self) -> None:
        while True:
            rem = self.remaining_cooldown()
            if rem <= 0:
                return
            await asyncio.sleep(rem)

    def record_outcome(self, *, rate_limited_failure: bool) -> bool:
        """Track consecutive rate-limit failures; returns True when circuit breaker trips."""
        if not rate_limited_failure:
            self.consecutive_rl_failures = 0
            self.circuit_open = False
            return False
        self.consecutive_rl_failures += 1
        if self.consecutive_rl_failures >= self.max_consecutive_failures:
            self.circuit_open = True
            return True
        return False

    def reset(self) -> None:
        self._cooldown_until = 0.0
        self.consecutive_rl_failures = 0
        self.circuit_open = False


class _LiteBatchState:
    def __init__(self) -> None:
        self.queue: asyncio.Queue[tuple[str, str | None, bool]] = asyncio.Queue()
        self.pending: set[str] = set()
        self.workers: set[asyncio.Task] = set()


_batch_states: WeakKeyDictionary[asyncio.AbstractEventLoop, _LiteBatchState] = WeakKeyDictionary()
_rate_limit_gate = AsyncRateLimitGate()


def _get_batch_state() -> _LiteBatchState:
    loop = asyncio.get_running_loop()
    state = _batch_states.get(loop)
    if state is None:
        state = _LiteBatchState()
        _batch_states[loop] = state
    return state


def is_batch_queued(material_id: str) -> bool:
    """True when `material_id` is waiting in or being paced by the Lite batch scheduler."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    state = _batch_states.get(loop)
    return bool(state and material_id in state.pending)


def batch_queue_size() -> int:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return 0
    state = _batch_states.get(loop)
    return len(state.pending) if state else 0


def _reset_semaphores_for_tests() -> None:
    """Clear cached semaphores and batch gate state after settings monkeypatch in unit tests."""
    _job_semaphores.clear()
    _video_semaphores.clear()
    _batch_states.clear()
    _last_job_errors.clear()
    _suppress_fail_notify.clear()
    _rate_limit_gate.reset()


def _job_semaphore() -> asyncio.Semaphore:
    n = max(1, int(get_settings().job_concurrency or 1))
    loop = asyncio.get_running_loop()
    cached = _job_semaphores.get(loop)
    if cached is None or cached[0] != n:
        sem = asyncio.Semaphore(n)
        _job_semaphores[loop] = (n, sem)
        return sem
    return cached[1]


def _video_semaphore() -> asyncio.Semaphore:
    n = max(1, int(get_settings().video_concurrency or 1))
    loop = asyncio.get_running_loop()
    cached = _video_semaphores.get(loop)
    if cached is None or cached[0] != n:
        sem = asyncio.Semaphore(n)
        _video_semaphores[loop] = (n, sem)
        return sem
    return cached[1]


# Backwards-compatible alias used by hardening tests
_get_video_semaphore = _video_semaphore


def is_video_source(source_type: str | None) -> bool:
    return (source_type or "") in _VIDEO_TYPES


def active_lite_jobs() -> list[str]:
    return [mid for mid, task in _in_flight.items() if not task.done()]


async def try_acquire_video_slot(redis_client, material_id: str, *, max_slots: int, ttl: int = 3600) -> bool:
    """Atomic Redis slot acquire for ARQ workers (zset + expiry)."""
    now = time.time()
    script = """
    redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
    local c = redis.call('ZCARD', KEYS[1])
    if c >= tonumber(ARGV[2]) then
      return 0
    end
    redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
    return 1
    """
    ok = await redis_client.eval(
        script,
        1,
        VIDEO_SLOTS_KEY,
        str(now),
        str(max(1, max_slots)),
        str(now + ttl),
        material_id,
    )
    return bool(int(ok or 0))


async def release_video_slot(redis_client, material_id: str) -> None:
    await redis_client.zrem(VIDEO_SLOTS_KEY, material_id)


async def _run_lite_job(material_id: str, force_full: bool = False) -> None:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.db import SessionLocal
    from app.models import Material, MaterialTag, ProcessingStatus
    from app.services.processing import process_material

    _last_job_errors.pop(material_id, None)
    try:
        async with _job_semaphore():
            async with SessionLocal() as session:
                material = (
                    await session.execute(select(Material).where(Material.id == material_id))
                ).scalars().first()
                if not material:
                    return

                async def _process():
                    await process_material(session, material_id, force_full=force_full)
                    return (
                        await session.execute(
                            select(Material)
                            .options(
                                selectinload(Material.category),
                                selectinload(Material.tags).selectinload(MaterialTag.tag),
                            )
                            .where(Material.id == material_id)
                        )
                    ).scalars().first()

                is_vid = is_video_source(material.source_type)
                timeout_sec = LITE_VIDEO_JOB_TIMEOUT_SEC if is_vid else LITE_TEXT_JOB_TIMEOUT_SEC

                if is_vid:
                    async with _video_semaphore():
                        material = await asyncio.wait_for(_process(), timeout=timeout_sec)
                else:
                    material = await asyncio.wait_for(_process(), timeout=timeout_sec)

                if material:
                    from app.workers.settings import notify_material_card

                    await notify_material_card(material)
    except asyncio.TimeoutError:
        _last_job_errors[material_id] = "timeout"
        log.error("lite_job_timeout", material_id=material_id)
        try:
            async with SessionLocal() as session:
                material = (
                    await session.execute(select(Material).where(Material.id == material_id))
                ).scalars().first()
                if material and material.processing_status in (
                    ProcessingStatus.PROCESSING.value,
                    ProcessingStatus.QUEUED.value,
                ):
                    material.processing_status = ProcessingStatus.FAILED.value
                    material.processing_stage = None
                    material.error_message = (
                        "Превышен таймаут обработки. Нажмите «Повторить»."
                    )
                    await session.commit()
        except Exception:
            log.exception("lite_job_timeout_mark_failed", material_id=material_id)
    except asyncio.CancelledError:
        log.info("lite_job_cancelled", material_id=material_id)
        try:
            async with SessionLocal() as session:
                material = (
                    await session.execute(select(Material).where(Material.id == material_id))
                ).scalars().first()
                if material and material.processing_status == ProcessingStatus.PROCESSING.value:
                    material.processing_status = ProcessingStatus.QUEUED.value
                    material.processing_stage = None
                    await session.commit()
        except Exception:
            pass
        raise
    except Exception as e:
        err_text = str(e)[:400]
        _last_job_errors[material_id] = err_text
        if is_rate_limit_message(err_text):
            wait_s = parse_rate_limit_wait_seconds(
                err_text,
                base_wait=float(getattr(get_settings(), "batch_rate_limit_wait_sec", DEFAULT_RATE_LIMIT_WAIT_SEC)),
            )
            _rate_limit_gate.trigger_cooldown(wait_s, reason=err_text)
        log.exception("lite_job_failed", material_id=material_id, error=err_text)
        if material_id in _suppress_fail_notify:
            return
        try:
            async with SessionLocal() as session:
                from app.bot.keyboards import material_keyboard_dict
                from app.workers.settings import notify_user

                material = (
                    await session.execute(select(Material).where(Material.id == material_id))
                ).scalars().first()
                if material:
                    await notify_user(
                        material.telegram_chat_id,
                        f"❌ failed `{material_id}`\n{material.error_message or e}",
                        reply_markup=material_keyboard_dict(material_id, failed=True),
                    )
        except Exception:
            pass


async def _reset_material_queued_for_retry(material_id: str) -> None:
    try:
        from sqlalchemy import select

        from app.db import SessionLocal
        from app.models import Material, ProcessingStatus

        async with SessionLocal() as session:
            material = (
                await session.execute(select(Material).where(Material.id == material_id))
            ).scalars().first()
            if material and material.processing_status == ProcessingStatus.FAILED.value:
                material.processing_status = ProcessingStatus.QUEUED.value
                material.processing_stage = None
                material.error_message = None
                await session.commit()
    except Exception:
        log.debug("lite_batch_retry_reset_skipped", material_id=material_id)


def _batch_pacing_delay(source_type: str | None) -> float:
    settings = get_settings()
    if (source_type or "").lower() == "instagram":
        return max(0.0, float(getattr(settings, "batch_instagram_delay_sec", 8.0)))
    return max(0.0, float(getattr(settings, "batch_delay_sec", 3.0)))


async def _run_batch_item_with_retries(
    material_id: str,
    source_type: str | None,
    force_full: bool,
) -> None:
    settings = get_settings()
    max_retries = max(0, int(getattr(settings, "batch_rate_limit_retries", 2)))
    base_wait = max(0.0, float(getattr(settings, "batch_rate_limit_wait_sec", DEFAULT_RATE_LIMIT_WAIT_SEC)))
    max_consec = max(1, int(getattr(settings, "batch_max_consecutive_rate_limits", 3)))
    _rate_limit_gate.max_consecutive_failures = max_consec

    for attempt in range(max_retries + 1):
        is_last = attempt >= max_retries
        if not is_last:
            _suppress_fail_notify.add(material_id)
        else:
            _suppress_fail_notify.discard(material_id)

        _last_job_errors.pop(material_id, None)
        raised_err: str | None = None
        task = asyncio.create_task(_run_lite_job(material_id, force_full))
        _register_lite_task(material_id, task)
        try:
            await task
        except asyncio.CancelledError:
            _suppress_fail_notify.discard(material_id)
            raise
        except Exception as exc:  # noqa: BLE001 — supports monkeypatched _run_lite_job in tests
            raised_err = str(exc)[:400]
        finally:
            _suppress_fail_notify.discard(material_id)

        err_msg = raised_err or _last_job_errors.pop(material_id, None)
        if err_msg and is_rate_limit_message(err_msg):
            wait_s = parse_rate_limit_wait_seconds(
                err_msg,
                retry_index=attempt,
                base_wait=base_wait,
            )
            _rate_limit_gate.trigger_cooldown(wait_s, reason=err_msg)
            if not is_last:
                log.info(
                    "lite_batch_rate_limit_retry",
                    material_id=material_id,
                    attempt=attempt + 1,
                    max_retries=max_retries,
                    wait_sec=round(wait_s, 2),
                )
                await _reset_material_queued_for_retry(material_id)
                await _rate_limit_gate.wait_if_cooling()
                continue

            tripped = _rate_limit_gate.record_outcome(rate_limited_failure=True)
            if tripped:
                breaker_wait = min(MAX_PARSED_COOLDOWN_SEC, max(base_wait * 4.0, 120.0)) if base_wait > 0 else 0.0
                log.warning(
                    "lite_batch_circuit_breaker",
                    material_id=material_id,
                    consecutive_failures=_rate_limit_gate.consecutive_rl_failures,
                    cooldown_sec=round(breaker_wait, 2),
                )
                if breaker_wait > 0:
                    _rate_limit_gate.trigger_cooldown(breaker_wait, reason="consecutive rate limits")
            return

        _rate_limit_gate.record_outcome(rate_limited_failure=False)
        return


async def _batch_worker_loop(state: _LiteBatchState, slot_index: int) -> None:
    settings = get_settings()
    stagger = max(0.0, float(getattr(settings, "batch_stagger_sec", 2.0)))
    if slot_index > 0 and stagger > 0:
        await asyncio.sleep(stagger * slot_index)

    while True:
        try:
            material_id, source_type, force_full = state.queue.get_nowait()
        except asyncio.QueueEmpty:
            return

        try:
            await _rate_limit_gate.wait_if_cooling()

            # Backpressure: respect both batch_concurrency and job_concurrency
            cur_settings = get_settings()
            max_active = max(
                1,
                min(
                    int(getattr(cur_settings, "batch_concurrency", 2) or 1),
                    int(getattr(cur_settings, "job_concurrency", 6) or 1),
                ),
            )
            while len(active_lite_jobs()) >= max_active:
                await asyncio.sleep(_BACKPRESSURE_POLL_SEC)
                await _rate_limit_gate.wait_if_cooling()

            existing = _in_flight.get(material_id)
            if existing is None or existing.done():
                await _run_batch_item_with_retries(material_id, source_type, force_full)
        except asyncio.CancelledError:
            raise
        finally:
            state.pending.discard(material_id)
            state.queue.task_done()

        if not state.queue.empty():
            delay = _batch_pacing_delay(source_type)
            if delay > 0:
                await asyncio.sleep(delay)


def _ensure_batch_workers(state: _LiteBatchState) -> None:
    settings = get_settings()
    concurrency = max(
        1,
        min(
            int(getattr(settings, "batch_concurrency", 2) or 1),
            int(getattr(settings, "job_concurrency", 6) or 1),
        ),
    )
    dead = {t for t in state.workers if t.done()}
    state.workers.difference_update(dead)

    target = min(concurrency, max(1, state.queue.qsize()))
    while len(state.workers) < target:
        slot_index = len(state.workers)
        task = asyncio.create_task(_batch_worker_loop(state, slot_index))
        state.workers.add(task)
        task.add_done_callback(state.workers.discard)


async def reclaim_stale_jobs(session) -> list[str]:
    """Reset stuck `processing` → `queued` after process restart; return all queued ids."""
    from sqlalchemy import select

    from app.models import Material, ProcessingStatus

    stuck = (
        await session.execute(
            select(Material).where(Material.processing_status == ProcessingStatus.PROCESSING.value)
        )
    ).scalars().all()
    for m in stuck:
        m.processing_status = ProcessingStatus.QUEUED.value
        m.processing_stage = None
        m.error_message = None
    if stuck:
        await session.commit()
        log.info("jobs_reclaimed", count=len(stuck), ids=[m.id for m in stuck][:20])

    queued = (
        await session.execute(
            select(Material.id).where(Material.processing_status == ProcessingStatus.QUEUED.value)
        )
    ).scalars().all()
    return list(queued)


async def reclaim_and_enqueue() -> list[str]:
    """Startup: reclaim stuck jobs and enqueue every queued material (lite/full)."""
    from app.db import SessionLocal

    async with SessionLocal() as session:
        ids = await reclaim_stale_jobs(session)
    for mid in ids:
        await enqueue_material(mid)
    if ids:
        log.info("jobs_requeued_after_startup", count=len(ids))
    return ids


def _register_lite_task(material_id: str, task: asyncio.Task) -> None:
    _in_flight[material_id] = task
    _lite_tasks.add(task)

    def _cleanup(done_task: asyncio.Task) -> None:
        _lite_tasks.discard(done_task)
        if _in_flight.get(material_id) is done_task:
            _in_flight.pop(material_id, None)

    task.add_done_callback(_cleanup)


async def enqueue_material(material_id: str, force_full: bool = False) -> None:
    settings = get_settings()
    if settings.is_lite:
        existing = _in_flight.get(material_id)
        if existing is not None and not existing.done():
            log.info("lite_enqueue_deduped", material_id=material_id)
            return
        if is_batch_queued(material_id):
            log.info("lite_enqueue_deduped_batch", material_id=material_id)
            return
        task = asyncio.create_task(_run_lite_job(material_id, force_full))
        _register_lite_task(material_id, task)
        log.info(
            "lite_enqueued",
            material_id=material_id,
            force_full=force_full,
            job_concurrency=getattr(settings, "job_concurrency", 6),
            video_concurrency=getattr(settings, "video_concurrency", 3),
            inflight=len(_lite_tasks),
        )
        return

    from app.workers.settings import get_arq_pool

    pool = await get_arq_pool()
    try:
        await pool.enqueue_job("process_material_job", material_id, force_full)
    finally:
        await pool.aclose()


async def enqueue_batch_materials(
    items: Sequence[str | tuple[str, str | None]],
    *,
    force_full: bool = False,
) -> int:
    """Enqueue multiple materials through the paced FIFO queue with backpressure.

    Each element is either a `material_id` or `(material_id, source_type)`.
    Single items with an idle queue run immediately; batches of >=2 items (or items arriving
    while a batch/cooldown is already active) are paced sequentially/bounded to prevent 429 storms.
    """
    normalized: list[tuple[str, str | None]] = []
    seen: set[str] = set()
    for entry in items:
        if isinstance(entry, tuple):
            mid, st = entry
        else:
            mid, st = entry, None
        if not mid or mid in seen:
            continue
        seen.add(mid)
        normalized.append((mid, st))

    if not normalized:
        return 0

    settings = get_settings()
    if settings.is_lite:
        state = _get_batch_state()
        if (
            len(normalized) == 1
            and not state.pending
            and _rate_limit_gate.remaining_cooldown() <= 0
        ):
            await enqueue_material(normalized[0][0], force_full=force_full)
            return 1

        added = 0
        for mid, source_type in normalized:
            existing = _in_flight.get(mid)
            if (existing is not None and not existing.done()) or mid in state.pending:
                continue
            state.pending.add(mid)
            state.queue.put_nowait((mid, source_type, force_full))
            added += 1

        if added:
            _ensure_batch_workers(state)
            log.info(
                "lite_batch_enqueued",
                added=added,
                pending=len(state.pending),
                batch_concurrency=getattr(settings, "batch_concurrency", 2),
                delay_sec=getattr(settings, "batch_delay_sec", 3.0),
                instagram_delay_sec=getattr(settings, "batch_instagram_delay_sec", 8.0),
            )
        return added

    # ARQ / Redis mode: stagger job start times to smooth bursts
    from app.workers.settings import get_arq_pool

    pool = await get_arq_pool()
    offset_sec = 0.0
    try:
        for idx, (mid, source_type) in enumerate(normalized):
            if idx == 0:
                await pool.enqueue_job("process_material_job", mid, force_full)
            else:
                await pool.enqueue_job(
                    "process_material_job",
                    mid,
                    force_full,
                    _defer_by=timedelta(seconds=offset_sec),
                )
            offset_sec += _batch_pacing_delay(source_type)
    finally:
        await pool.aclose()
    return len(normalized)


async def recover_lite_queue(session_factory=None) -> list[str]:
    """
    Re-enqueue materials left in `queued` or `processing` after a Lite-mode restart.
    Resets interrupted `processing` rows back to `queued` before scheduling.
    """
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Material, ProcessingStage, ProcessingStatus

    factory = session_factory or SessionLocal
    pending: list[tuple[str, bool]] = []
    async with factory() as session:
        rows = (
            await session.execute(
                select(Material)
                .where(
                    Material.processing_status.in_(
                        [ProcessingStatus.QUEUED.value, ProcessingStatus.PROCESSING.value]
                    )
                )
                .order_by(Material.created_at.asc())
            )
        ).scalars().all()
        changed = False
        for m in rows:
            force = m.processing_stage == ProcessingStage.FULL.value
            if m.processing_status == ProcessingStatus.PROCESSING.value:
                m.processing_status = ProcessingStatus.QUEUED.value
                m.processing_stage = None
                m.error_message = None
                changed = True
            pending.append((m.id, force))
        if changed:
            await session.commit()

    recovered: list[str] = []
    for mid, force_full in pending:
        await enqueue_material(mid, force_full=force_full)
        recovered.append(mid)

    if recovered:
        log.info("lite_queue_recovered", count=len(recovered), material_ids=recovered)
    return recovered


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def reap_stale_lite_jobs(
    session_factory=None,
    *,
    orphan_after_sec: float = LITE_ORPHAN_AFTER_SEC,
    stale_after_sec: float = LITE_STALE_PROCESSING_SEC,
) -> list[str]:
    """
    Periodic Lite-mode watchdog:
    - Re-enqueues `processing`/`queued` rows that have no live in-flight task after `orphan_after_sec`
      (skipping items actively waiting inside the paced batch queue).
    - Fails & cancels `processing` rows stuck longer than `stale_after_sec`.
    """
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import Material, ProcessingStage, ProcessingStatus

    factory = session_factory or SessionLocal
    now = datetime.now(timezone.utc)
    to_enqueue: list[tuple[str, bool]] = []
    affected: list[str] = []

    async with factory() as session:
        rows = (
            await session.execute(
                select(Material)
                .where(
                    Material.processing_status.in_(
                        [ProcessingStatus.QUEUED.value, ProcessingStatus.PROCESSING.value]
                    )
                )
                .order_by(Material.created_at.asc())
            )
        ).scalars().all()
        changed = False
        for m in rows:
            ts = _as_utc(m.updated_at or m.created_at)
            age_sec = (now - ts).total_seconds() if ts is not None else stale_after_sec + 1.0
            task = _in_flight.get(m.id)
            running = task is not None and not task.done()
            batch_waiting = is_batch_queued(m.id)

            if m.processing_status == ProcessingStatus.PROCESSING.value:
                if not running and age_sec >= orphan_after_sec:
                    force = m.processing_stage == ProcessingStage.FULL.value
                    m.processing_status = ProcessingStatus.QUEUED.value
                    m.processing_stage = None
                    m.error_message = None
                    changed = True
                    to_enqueue.append((m.id, force))
                    affected.append(m.id)
                    log.warning("lite_orphan_processing_reclaimed", material_id=m.id, age_sec=round(age_sec, 1))
                elif running and age_sec >= stale_after_sec:
                    if task is not None:
                        task.cancel()
                    m.processing_status = ProcessingStatus.FAILED.value
                    m.processing_stage = None
                    m.error_message = "Обработка зависла и была остановлена по таймауту. Нажмите «Повторить»."
                    changed = True
                    affected.append(m.id)
                    log.error("lite_stale_processing_failed", material_id=m.id, age_sec=round(age_sec, 1))
            elif m.processing_status == ProcessingStatus.QUEUED.value:
                if not running and not batch_waiting and age_sec >= orphan_after_sec:
                    force = m.processing_stage == ProcessingStage.FULL.value
                    to_enqueue.append((m.id, force))
                    affected.append(m.id)
                    log.warning("lite_orphan_queued_reenqueued", material_id=m.id, age_sec=round(age_sec, 1))

        if changed:
            await session.commit()

    for mid, force_full in to_enqueue:
        await enqueue_material(mid, force_full=force_full)

    return affected


def start_lite_watchdog(interval_sec: float = LITE_WATCHDOG_INTERVAL_SEC) -> asyncio.Task:
    """Start periodic Lite-mode stale-job watchdog if not already running."""
    global _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        return _watchdog_task

    async def _loop() -> None:
        while True:
            await asyncio.sleep(max(1.0, interval_sec))
            try:
                await reap_stale_lite_jobs()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("lite_watchdog_tick_failed", error=str(e)[:200])

    _watchdog_task = asyncio.create_task(_loop())
    return _watchdog_task


async def shutdown_lite_queue(timeout: float = 5.0) -> None:
    """Stop watchdog, batch workers, and wait briefly for active Lite tasks on shutdown."""
    global _watchdog_task
    if _watchdog_task is not None and not _watchdog_task.done():
        _watchdog_task.cancel()
        await asyncio.gather(_watchdog_task, return_exceptions=True)
    _watchdog_task = None

    try:
        loop = asyncio.get_running_loop()
        state = _batch_states.get(loop)
    except RuntimeError:
        state = None

    if state is not None:
        worker_tasks = [t for t in state.workers if not t.done()]
        for task in worker_tasks:
            task.cancel()
        if worker_tasks:
            await asyncio.gather(*worker_tasks, return_exceptions=True)
        state.workers.clear()
        state.pending.clear()
        while not state.queue.empty():
            try:
                state.queue.get_nowait()
                state.queue.task_done()
            except asyncio.QueueEmpty:
                break

    _rate_limit_gate.reset()
    _suppress_fail_notify.clear()

    tasks = [t for t in _in_flight.values() if not t.done()]
    if not tasks:
        return
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    log.info("lite_queue_shutdown", completed=len(done), cancelled=len(pending))
