"""Per-user daily quotas and LLM user context tracking."""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from typing import Iterator

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.config import Settings, get_settings
from app.models import ApiKey, User, UserDailyUsage
from app.services.auth import AuthContext

# Tracks which user's LLM call is executing (API handler or background worker).
_active_llm_user_id: ContextVar[str | None] = ContextVar("active_llm_user_id", default=None)


class QuotaExceededError(Exception):
    """Raised when a non-owner user exceeds daily material, upload, or shared-LLM quota."""

    def __init__(self, message: str, *, code: str = "daily_quota_exceeded") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def get_active_llm_user_id() -> str | None:
    return _active_llm_user_id.get()


@contextmanager
def llm_user_scope(user_id: str | None) -> Iterator[None]:
    token = _active_llm_user_id.set(user_id)
    try:
        yield
    finally:
        _active_llm_user_id.reset(token)


def today_utc_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def is_privileged(auth: AuthContext | None) -> bool:
    if not isinstance(auth, AuthContext):
        return True
    return bool(auth.is_admin or auth.is_owner)


async def is_owner_user(session: AsyncSession, user_id: str | None) -> bool:
    if not user_id:
        return True
    row = (
        await session.execute(select(User.is_owner).where(User.id == user_id))
    ).first()
    return bool(row and row[0])


async def user_has_own_key(session: AsyncSession, user_id: str, provider: str | None = None) -> bool:
    stmt = select(ApiKey.id).where(ApiKey.user_id == user_id, ApiKey.enabled.is_(True))
    if provider:
        stmt = stmt.where(ApiKey.provider == provider)
    row = (await session.execute(stmt.limit(1))).first()
    return row is not None


async def _get_or_create_usage(session: AsyncSession, user_id: str, day: str) -> UserDailyUsage:
    row = await session.get(UserDailyUsage, (user_id, day))
    if row is None:
        row = UserDailyUsage(
            user_id=user_id,
            day=day,
            materials_count=0,
            llm_calls_count=0,
            upload_bytes=0,
        )
        session.add(row)
        await session.flush()
    return row


def max_upload_bytes_for_auth(auth: AuthContext, settings: Settings | None = None) -> int:
    cfg = settings or get_settings()
    if is_privileged(auth):
        mb = max(1, int(getattr(cfg, "max_upload_mb", 200) or 200))
    else:
        owner_mb = max(1, int(getattr(cfg, "max_upload_mb", 200) or 200))
        user_mb = max(1, int(getattr(cfg, "user_max_upload_mb", 25) or 25))
        mb = min(owner_mb, user_mb)
    return mb * 1024 * 1024


async def check_material_quota(
    session: AsyncSession,
    auth: AuthContext,
    *,
    add_materials: int = 1,
    upload_bytes: int = 0,
    consume: bool = True,
    settings: Settings | None = None,
) -> None:
    """Enforce per-user daily material count and upload byte limits for non-owner users."""
    if is_privileged(auth) or not auth.user_id:
        return
    if await is_owner_user(session, auth.user_id):
        return

    cfg = settings or get_settings()
    daily_mat_limit = max(1, int(getattr(cfg, "user_daily_materials_limit", 20) or 20))
    daily_upload_limit_mb = max(1, int(getattr(cfg, "user_daily_upload_mb", 100) or 100))
    daily_upload_limit_bytes = daily_upload_limit_mb * 1024 * 1024

    row = await _get_or_create_usage(session, auth.user_id, today_utc_str())
    if add_materials > 0 and (int(row.materials_count or 0) + add_materials) > daily_mat_limit:
        raise QuotaExceededError(
            f"Достигнут дневной лимит материалов ({daily_mat_limit}/день). "
            "Попробуйте завтра или обратитесь к владельцу.",
            code="daily_materials_quota_exceeded",
        )
    if upload_bytes > 0 and (int(row.upload_bytes or 0) + upload_bytes) > daily_upload_limit_bytes:
        raise QuotaExceededError(
            f"Достигнут дневной лимит загрузок ({daily_upload_limit_mb} МБ/день). Попробуйте завтра.",
            code="daily_upload_quota_exceeded",
        )

    if consume and (add_materials > 0 or upload_bytes > 0):
        row.materials_count = int(row.materials_count or 0) + max(0, add_materials)
        row.upload_bytes = int(row.upload_bytes or 0) + max(0, upload_bytes)
        await session.flush()


async def _persist_usage_increment(session: AsyncSession, user_id: str, day: str) -> None:
    bind = session.get_bind()
    is_sqlite = getattr(getattr(bind, "dialect", None), "name", "") == "sqlite"
    url_str = str(getattr(bind, "url", "") or "")
    is_memory_sqlite = is_sqlite and (":memory:" in url_str or not url_str)
    has_pending_writes = bool(session.new or session.dirty or session.deleted)
    if is_sqlite:
        row = await _get_or_create_usage(session, user_id, day)
        row.llm_calls_count = int(row.llm_calls_count or 0) + 1
        if has_pending_writes or is_memory_sqlite or getattr(session.sync_session, "expire_on_commit", False):
            await session.flush()
        else:
            await session.commit()
        return
    async_bind = bind if isinstance(bind, AsyncEngine) else AsyncEngine(bind)
    async with AsyncSession(async_bind, expire_on_commit=False) as iso:
        row = await _get_or_create_usage(iso, user_id, day)
        row.llm_calls_count = int(row.llm_calls_count or 0) + 1
        await iso.commit()


async def check_or_consume_shared_llm_quota(
    session: AsyncSession,
    user_id: str | None,
    *,
    consume: bool = False,
    settings: Settings | None = None,
) -> None:
    """Enforce daily shared-LLM call quota when a non-owner uses owner/.env keys."""
    if not user_id:
        return
    if await is_owner_user(session, user_id):
        return

    cfg = settings or get_settings()
    limit = max(1, int(getattr(cfg, "user_daily_llm_calls_limit", 60) or 60))
    day = today_utc_str()
    row = await session.get(UserDailyUsage, (user_id, day))
    current = int(row.llm_calls_count or 0) if row is not None else 0
    if current >= limit:
        raise QuotaExceededError(
            f"Достигнут дневной лимит ИИ-запросов на общих ключах ({limit}/день). "
            "Добавьте свой API-ключ в Настройках или попробуйте завтра.",
            code="daily_llm_quota_exceeded",
        )
    if consume:
        await _persist_usage_increment(session, user_id, day)
