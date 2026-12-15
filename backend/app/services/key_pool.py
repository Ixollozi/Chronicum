"""API key pools: SQLite CRM keys + .env fallback, Groq → Gemini order."""

from __future__ import annotations

import inspect
import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.config import get_settings
from app.logging_setup import get_logger
from app.models import ApiKey, AppSetting, User, UserSetting
from app.services.secrets import decrypt_secret, encrypt_secret, key_hint

log = get_logger(__name__)

PROVIDERS = ("groq", "google")
SETTINGS_DEFAULTS = {
    "default_depth": "standard",
    "auto_moments": "false",
    "moments_vision_gate": "false",
    "video_full": "true",
}

PERSONAL_PROFILE_DEFAULT: dict[str, Any] = {
    "role": "",
    "goals": [],
    "focuses": [],
    "anti_focuses": [],
    "horizon": "90d",
    "current_priorities": "",
}

_HORIZONS = {"now", "90d", "long"}


def normalize_personal_profile(raw: Any) -> dict[str, Any]:
    """Merge and sanitize personal profile dict."""
    base = dict(PERSONAL_PROFILE_DEFAULT)
    if not raw:
        return base
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return base
    if not isinstance(raw, dict):
        return base

    def _clean_ws(s: str) -> str:
        return " ".join(s.split())

    def _str_list(v: Any, *, max_items: int = 20, max_item_chars: int = 120) -> list[str]:
        if v is None:
            return []
        if isinstance(v, str):
            raw_items = [p.strip() for p in v.replace("\r", "\n").replace(",", "\n").split("\n")]
        elif isinstance(v, list):
            raw_items = [str(item).strip() for item in v]
        else:
            return []
        out: list[str] = []
        seen: set[str] = set()
        for item in raw_items:
            s = _clean_ws(item)[:max_item_chars]
            if not s:
                continue
            key = s.casefold()
            if key in seen:
                continue
            seen.add(key)
            out.append(s)
            if len(out) >= max_items:
                break
        return out

    role = _clean_ws(str(raw.get("role") or ""))[:200]
    horizon = str(raw.get("horizon") or "90d").strip().lower()
    if horizon not in _HORIZONS:
        horizon = "90d"
    priorities = _clean_ws(str(raw.get("current_priorities") or ""))[:800]

    return {
        "role": role,
        "goals": _str_list(raw.get("goals"), max_items=12, max_item_chars=140),
        "focuses": _str_list(raw.get("focuses"), max_items=20, max_item_chars=80),
        "anti_focuses": _str_list(raw.get("anti_focuses"), max_items=15, max_item_chars=80),
        "horizon": horizon,
        "current_priorities": priorities,
    }


def profile_is_empty(profile: dict[str, Any] | None) -> bool:
    p = normalize_personal_profile(profile)
    return not (
        p["role"]
        or p["goals"]
        or p["focuses"]
        or p["anti_focuses"]
        or p["current_priorities"]
    )


_PROFILE_PROMPT_MAX_CHARS = 700


def format_profile_for_prompt(profile: dict[str, Any] | None) -> str:
    p = normalize_personal_profile(profile)
    if profile_is_empty(p):
        return "USER PROFILE: none (set personal_fit=3)."
    horizon_label = {"now": "this week", "90d": "90d", "long": "long-term"}.get(
        p["horizon"], p["horizon"]
    )
    parts: list[str] = [f"USER PROFILE (horizon={horizon_label}):"]
    if p["role"]:
        parts.append(f"Role: {p['role'][:120]}")
    if p["goals"]:
        parts.append(f"Goals: {'; '.join(p['goals'][:5])[:220]}")
    if p["focuses"]:
        parts.append(f"Focus+: {', '.join(p['focuses'][:10])[:160]}")
    if p["anti_focuses"]:
        parts.append(f"Anti-: {', '.join(p['anti_focuses'][:8])[:120]}")
    if p["current_priorities"]:
        parts.append(f"Now: {p['current_priorities'][:180]}")
    rendered = "\n".join(parts)
    if len(rendered) > _PROFILE_PROMPT_MAX_CHARS:
        rendered = rendered[: _PROFILE_PROMPT_MAX_CHARS - 1].rstrip() + "…"
    return rendered


@dataclass
class PooledKey:
    id: int | str
    provider: str
    api_key: str
    label: str | None
    source: str
    enabled: bool = True


_PLACEHOLDERS = {"", "replace_me", "changeme", "xxx"}


def _env_key(provider: str) -> str | None:
    s = get_settings()
    if provider == "groq":
        k = (s.groq_api_key or "").strip()
    else:
        k = (s.google_ai_api_key or "").strip()
    if k.lower() in _PLACEHOLDERS:
        return None
    return k


async def get_app_settings(session: AsyncSession, *, user_id: str | None = None) -> dict:
    if user_id:
        rows = (
            await session.execute(select(UserSetting).where(UserSetting.user_id == user_id))
        ).scalars().all()
    else:
        rows = (await session.execute(select(AppSetting))).scalars().all()
    data = {r.key: r.value for r in rows}
    profile_raw = data.get("personal_profile")
    return {
        "default_depth": data.get("default_depth", SETTINGS_DEFAULTS["default_depth"]),
        "auto_moments": data.get("auto_moments", SETTINGS_DEFAULTS["auto_moments"]).lower()
        in {"1", "true", "yes"},
        "video_full": data.get("video_full", SETTINGS_DEFAULTS["video_full"]).lower()
        in {"1", "true", "yes"},
        "moments_vision_gate": data.get(
            "moments_vision_gate", SETTINGS_DEFAULTS["moments_vision_gate"]
        ).lower()
        in {"1", "true", "yes"},
        "provider_order": ["groq", "google"],
        "personal_profile": normalize_personal_profile(profile_raw),
    }


async def patch_app_settings(
    session: AsyncSession,
    *,
    user_id: str | None = None,
    default_depth: str | None = None,
    auto_moments: bool | None = None,
    moments_vision_gate: bool | None = None,
    video_full: bool | None = None,
    personal_profile: dict | None = None,
) -> dict:
    if default_depth is not None:
        if default_depth not in {"compact", "standard", "detailed"}:
            raise ValueError("default_depth must be compact|standard|detailed")
        await _upsert_setting(session, "default_depth", default_depth, user_id=user_id)
    if auto_moments is not None:
        await _upsert_setting(session, "auto_moments", "true" if auto_moments else "false", user_id=user_id)
    if video_full is not None:
        await _upsert_setting(session, "video_full", "true" if video_full else "false", user_id=user_id)
    if moments_vision_gate is not None:
        await _upsert_setting(
            session, "moments_vision_gate", "true" if moments_vision_gate else "false", user_id=user_id
        )
    if personal_profile is not None:
        normalized = normalize_personal_profile(personal_profile)
        await _upsert_setting(
            session, "personal_profile", json.dumps(normalized, ensure_ascii=False), user_id=user_id
        )
    await session.commit()
    return await get_app_settings(session, user_id=user_id)


async def _upsert_setting(
    session: AsyncSession, key: str, value: str, *, user_id: str | None = None
) -> None:
    if user_id:
        row = await session.get(UserSetting, (user_id, key))
        if row:
            row.value = value
        else:
            session.add(UserSetting(user_id=user_id, key=key, value=value))
        return
    row = await session.get(AppSetting, key)
    if row:
        row.value = value
    else:
        session.add(AppSetting(key=key, value=value))


async def list_keys(
    session: AsyncSession,
    provider: str | None = None,
    *,
    user_id: str | None = None,
    include_env: bool = True,
) -> list[dict]:
    q = select(ApiKey).order_by(ApiKey.id.desc())
    if provider:
        q = q.where(ApiKey.provider == provider)
    if user_id is not None:
        q = q.where(ApiKey.user_id == user_id)
    rows = (await session.execute(q)).scalars().all()
    out: list[dict] = []
    for r in rows:
        out.append(
            {
                "id": r.id,
                "provider": r.provider,
                "label": r.label,
                "hint": r.key_hint,
                "enabled": r.enabled,
                "source": r.source,
                "last_ok_at": r.last_ok_at,
                "last_error": r.last_error,
            }
        )
    if include_env:
        # virtual env keys
        for p in PROVIDERS:
            if provider and p != provider:
                continue
            ek = _env_key(p)
            if ek:
                out.append(
                    {
                        "id": f"env:{p}",
                        "provider": p,
                        "label": ".env",
                        "hint": key_hint(ek),
                        "enabled": True,
                        "source": "env",
                        "last_ok_at": None,
                        "last_error": None,
                    }
                )
    return out


def _parse_keys_blob(blob: str) -> list[str]:
    parts: list[str] = []
    for line in blob.replace(",", "\n").splitlines():
        k = line.strip()
        if k:
            parts.append(k)
    # unique preserve order
    seen: set[str] = set()
    uniq = []
    for k in parts:
        if k not in seen:
            seen.add(k)
            uniq.append(k)
    return uniq


async def add_keys(
    session: AsyncSession,
    provider: str,
    keys_blob: str,
    label: str | None,
    *,
    user_id: str | None = None,
) -> int:
    if provider not in PROVIDERS:
        raise ValueError("provider must be groq|google")
    keys = _parse_keys_blob(keys_blob)
    if not keys:
        raise ValueError("No keys provided")
    n = 0
    for k in keys:
        session.add(
            ApiKey(
                user_id=user_id,
                provider=provider,
                label=(label.strip() if label else None) or None,
                key_enc=encrypt_secret(k),
                key_hint=key_hint(k),
                enabled=True,
                source="crm",
            )
        )
        n += 1
    await session.commit()
    return n


async def patch_key(
    session: AsyncSession,
    key_id: int,
    *,
    enabled: bool | None = None,
    label: str | None = None,
    user_id: str | None = None,
    is_admin: bool = True,
) -> ApiKey:
    row = await session.get(ApiKey, key_id)
    if not row or (not is_admin and row.user_id != user_id):
        raise ValueError("Key not found")
    if enabled is not None:
        row.enabled = enabled
    if label is not None:
        row.label = label.strip() or None
    await session.commit()
    await session.refresh(row)
    return row


async def delete_key(
    session: AsyncSession,
    key_id: int,
    *,
    user_id: str | None = None,
    is_admin: bool = True,
) -> None:
    row = await session.get(ApiKey, key_id)
    if not row or (not is_admin and row.user_id != user_id):
        raise ValueError("Key not found")
    if row.source == "env":
        raise ValueError("Env keys cannot be deleted here")
    await session.delete(row)
    await session.commit()


_rr_counters: dict[str, int] = {}
_KEY_OK_TOUCH_INTERVAL_SEC = 60.0
_last_ok_touch: dict[int, float] = {}


def reset_key_touch_cache() -> None:
    """Clear in-memory last_ok_at throttle cache (useful for tests)."""
    _last_ok_touch.clear()


async def _commit_isolated(session: AsyncSession, fn) -> None:
    """
    Persist key-pool metadata without committing the caller's open Material transaction
    and without holding a SQLite writer lock across slow external I/O.

    When the caller already has pending writes (new/dirty/deleted) or runs against an
    in-memory SQLite DB, mutate inside the caller's session via flush() to prevent
    premature commits and self-deadlocks. When the caller only has an open read
    transaction from prior SELECTs, commit via a short-lived sibling session so
    SQLite's global write lock is released immediately.
    """
    bind = session.get_bind()
    is_sqlite = getattr(getattr(bind, "dialect", None), "name", "") == "sqlite"
    url_str = str(getattr(bind, "url", "") or "")
    is_memory_sqlite = is_sqlite and (":memory:" in url_str or not url_str)
    has_pending_writes = bool(session.new or session.dirty or session.deleted)
    if is_sqlite and (has_pending_writes or is_memory_sqlite):
        await fn(session)
        await session.flush()
        return
    async_bind = bind if isinstance(bind, AsyncEngine) else AsyncEngine(bind)
    async with AsyncSession(async_bind, expire_on_commit=False) as iso:
        await fn(iso)
        if is_sqlite:
            # Key stamps are bookkeeping: give up in 250 ms if processing holds the lock.
            from app.db import flush_with_short_lock_wait

            await flush_with_short_lock_wait(iso)
        await iso.commit()


def call_with_supported_kwargs(fn, *args, **kwargs):
    """Invoke `fn` passing only the keyword arguments it accepts (keeps test monkeypatches compatible)."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **filtered)


def _decrypt_rows(rows: list[ApiKey], provider: str) -> list[PooledKey]:
    pooled: list[PooledKey] = []
    for r in rows:
        try:
            plain = decrypt_secret(r.key_enc)
        except Exception as e:
            log.warning("key_decrypt_failed", id=r.id, error=str(e)[:120])
            continue
        pooled.append(
            PooledKey(id=r.id, provider=provider, api_key=plain, label=r.label, source=r.source, enabled=True)
        )
    return pooled


async def acquire_keys(
    session: AsyncSession,
    provider: str,
    *,
    user_id: str | None = None,
    include_shared_fallback: bool = True,
    check_quota: bool = True,
    charge_quota: bool = False,
) -> list[PooledKey]:
    """Ordered list of usable keys for provider without committing caller session.

    If `user_id` (or active LLM context user) has own keys, returns those with no quota.
    Otherwise falls back to owner/.env keys subject to the user's daily shared-LLM quota.
    """
    from app.services.ai_limits import key_in_cooldown
    from app.services.quotas import check_or_consume_shared_llm_quota, get_active_llm_user_id

    effective_uid = user_id if user_id is not None else get_active_llm_user_id()

    pooled: list[PooledKey] = []
    used_shared = False

    if effective_uid:
        own_rows = (
            await session.execute(
                select(ApiKey)
                .where(
                    ApiKey.provider == provider,
                    ApiKey.enabled.is_(True),
                    ApiKey.user_id == effective_uid,
                )
                .order_by(ApiKey.id.asc())
            )
        ).scalars().all()
        pooled.extend(_decrypt_rows(list(own_rows), provider))

    if not pooled and include_shared_fallback:
        if effective_uid:
            owner_ids = (
                await session.execute(select(User.id).where(User.is_owner.is_(True)))
            ).scalars().all()
            if owner_ids:
                shared_q = select(ApiKey).where(
                    ApiKey.provider == provider,
                    ApiKey.enabled.is_(True),
                    (ApiKey.user_id.in_(list(owner_ids))) | (ApiKey.user_id.is_(None)),
                )
            else:
                shared_q = select(ApiKey).where(
                    ApiKey.provider == provider,
                    ApiKey.enabled.is_(True),
                    ApiKey.user_id.is_(None),
                )
        else:
            shared_q = select(ApiKey).where(
                ApiKey.provider == provider,
                ApiKey.enabled.is_(True),
            )
        shared_rows = (await session.execute(shared_q.order_by(ApiKey.id.asc()))).scalars().all()
        pooled.extend(_decrypt_rows(list(shared_rows), provider))
        ek = _env_key(provider)
        if ek:
            pooled.append(PooledKey(id=f"env:{provider}", provider=provider, api_key=ek, label=".env", source="env"))
        if pooled:
            used_shared = True

    if not pooled:
        return []

    if used_shared and effective_uid and check_quota:
        await check_or_consume_shared_llm_quota(session, effective_uid, consume=charge_quota)

    usable = [pk for pk in pooled if not key_in_cooldown(pk.id)]
    if not usable:
        # All cooling down — still return RR order so callers can wait/fail explicitly
        usable = pooled
        log.warning("all_keys_in_cooldown", provider=provider, count=len(pooled))

    start = _rr_counters.get(provider, 0) % len(usable)
    ordered = usable[start:] + usable[:start]
    _rr_counters[provider] = (start + 1) % len(usable)
    return ordered


async def mark_key_result(session: AsyncSession, key_id: int | str, *, ok: bool, error: str | None = None) -> None:
    from app.services.ai_limits import (
        clear_key_cooldown,
        is_rate_limit_error,
        parse_retry_after_seconds,
        set_key_cooldown,
    )

    if ok:
        clear_key_cooldown(key_id)
    elif is_rate_limit_error(error):
        set_key_cooldown(key_id, seconds=parse_retry_after_seconds(error))

    if isinstance(key_id, str):
        return

    now_mono = time.monotonic()
    if ok:
        last_ts = _last_ok_touch.get(key_id)
        if last_ts is not None and (now_mono - last_ts) < _KEY_OK_TOUCH_INTERVAL_SEC:
            return
    else:
        _last_ok_touch.pop(key_id, None)

    async def _update(s: AsyncSession) -> None:
        row = await s.get(ApiKey, key_id)
        if not row:
            return
        if ok:
            row.last_ok_at = datetime.now(timezone.utc)
            row.last_error = None
        else:
            row.last_error = (error or "error")[:500]

    try:
        await _commit_isolated(session, _update)
        if ok:
            _last_ok_touch[key_id] = now_mono
    except OperationalError as exc:
        if "locked" not in str(exc).lower():
            raise
        log.warning("key_result_persist_skipped_locked", key_id=key_id, ok=ok, error=str(exc)[:160])


async def any_provider_ready(session: AsyncSession) -> bool:
    for p in PROVIDERS:
        if _env_key(p):
            return True
        row = (
            await session.execute(
                select(ApiKey.id).where(ApiKey.provider == p, ApiKey.enabled.is_(True)).limit(1)
            )
        ).first()
        if row:
            return True
    return False
