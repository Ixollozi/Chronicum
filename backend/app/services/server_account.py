"""Server-first sign-in for a local Chronicum install.

The account lives on the server. On a local device the normal login form sends the
credentials to the configured server (CHRONICUM_SYNC_REMOTE_URL), takes the server
profile, and makes sure the local `users` row has the SAME id as on the server.
Every synced row carries that id, so the data is visible right after the first pull,
whatever was (or was not) in the local database before.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx
from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.logging_setup import get_logger
from app.models import (
    ApiKey,
    Client,
    Correction,
    Material,
    RevokedToken,
    SearchFeedback,
    SyncTombstone,
    User,
    UserApiToken,
    UserDailyUsage,
    UserRecoveryCode,
    UserSetting,
)
from app.services import auth as auth_svc

log = get_logger(__name__)

# Set on the proxied request so a server that points at itself can never loop.
PROXY_HEADER = "X-Chronicum-Login-Proxy"

# Tables whose rows belong to a user (FK or plain owner column).
_OWNED_MODELS = (
    Material,
    Client,
    ApiKey,
    Correction,
    SearchFeedback,
    SyncTombstone,
    UserApiToken,
    UserRecoveryCode,
    RevokedToken,
)
# Composite primary key (user_id, …): a moved row may collide with one the target already has.
_KEYED_MODELS = ((UserSetting, UserSetting.key), (UserDailyUsage, UserDailyUsage.day))


@dataclass
class ServerLoginOutcome:
    """token set → signed in via the server. error set → the server refused these credentials."""

    token: str | None = None
    error: auth_svc.AuthError | None = None


def server_base(settings: Settings | None = None) -> str:
    cfg = settings or get_settings()
    return (cfg.chronicum_sync_remote_url or "").strip().rstrip("/")


def server_login_enabled(settings: Settings | None = None, *, proxied: bool = False) -> bool:
    """Only a local install with a configured server signs in through it (never the server itself)."""
    cfg = settings or get_settings()
    return bool(server_base(cfg)) and not cfg.is_production and not proxied


def _norm(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text or None


async def adopt_server_identity(session: AsyncSession, profile: dict[str, Any]) -> User:
    """Make the local user row match the server account id, moving any local data onto it.

    A local user that is the same person (same email or username) but has another id is
    merged into the server id: every owned row is re-stamped, then that old row is removed.
    """
    sid = str(profile.get("id") or "").strip()
    if not sid:
        raise ValueError("server profile has no id")
    email = (str(profile.get("email") or "").strip()) or None
    email_norm = _norm(email)
    username = (str(profile.get("username") or "").strip()) or None
    username_norm = _norm(username)

    target = await session.get(User, sid)
    clash = []
    if email_norm:
        clash.append(User.email_norm == email_norm)
    if username_norm:
        clash.append(User.username_norm == username_norm)
    olds: list[User] = []
    if clash:
        olds = list(
            (await session.execute(select(User).where(User.id != sid, or_(*clash)))).scalars().all()
        )

    base = olds[0] if olds else None
    carried = {
        "google_sub": base.google_sub if base else None,
        "password_hash": base.password_hash if base else None,
        "password_updated_at": base.password_updated_at if base else None,
        "is_owner": any(bool(o.is_owner) for o in olds),
    }
    if olds:
        # Free the unique columns before the server-id row takes them over.
        for o in olds:
            o.email_norm = None
            o.username_norm = None
            o.google_sub = None
        await session.flush()

    if target is None:
        target = User(id=sid)
        session.add(target)
        if carried["google_sub"]:
            target.google_sub = carried["google_sub"]
        if carried["password_hash"]:
            target.password_hash = carried["password_hash"]
            target.password_updated_at = carried["password_updated_at"]
    elif carried["google_sub"] and not target.google_sub:
        target.google_sub = carried["google_sub"]

    target.email = email
    target.email_norm = email_norm
    target.email_verified = bool(profile.get("email_verified")) or bool(email)
    target.username = username
    target.username_norm = username_norm
    if profile.get("name"):
        target.name = str(profile["name"])
    if profile.get("picture_url"):
        target.picture_url = str(profile["picture_url"])
    target.is_owner = bool(profile.get("is_owner")) or carried["is_owner"] or bool(target.is_owner)
    await session.flush()

    for old in olds:
        moved = 0
        for model in _OWNED_MODELS:
            res = await session.execute(
                update(model).where(model.user_id == old.id).values(user_id=sid)
            )
            moved += int(res.rowcount or 0)
        for model, key_col in _KEYED_MODELS:
            taken = select(key_col).where(model.user_id == sid)
            await session.execute(delete(model).where(model.user_id == old.id, key_col.in_(taken)))
            res = await session.execute(update(model).where(model.user_id == old.id).values(user_id=sid))
            moved += int(res.rowcount or 0)
        await session.delete(old)
        log.warning("server_identity_merged", old_user_id=old.id, user_id=sid, rows_moved=moved)
    await session.flush()
    return target


async def _fetch_server_session(base: str, username: str, password: str) -> tuple[str, dict[str, Any]] | ServerLoginOutcome:
    """Return (server token, profile), or an outcome: refused credentials / server unreachable."""
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.post(
                f"{base}/api/auth/login",
                json={"username": username, "password": password},
                headers={PROXY_HEADER: "1"},
            )
            if resp.status_code in (400, 401, 403, 429):
                body: dict[str, Any] = {}
                try:
                    body = resp.json() or {}
                except ValueError:
                    pass
                code = str(body.get("code") or ("too_many_attempts" if resp.status_code == 429 else "invalid_credentials"))
                detail = str(body.get("detail") or "Неверный логин/почта или пароль.")
                retry = resp.headers.get("Retry-After")
                return ServerLoginOutcome(
                    error=auth_svc.AuthError(
                        resp.status_code if resp.status_code in (401, 429) else 401,
                        code,
                        detail,
                        retry_after=int(retry) if retry and retry.isdigit() else None,
                    )
                )
            if resp.status_code != 200:
                log.warning("server_login_unavailable", status=resp.status_code)
                return ServerLoginOutcome()
            token = str((resp.json() or {}).get("token") or "")
            if not token:
                return ServerLoginOutcome()
            me = await client.get(f"{base}/api/auth/me", headers={"Authorization": f"Bearer {token}"})
            if me.status_code != 200:
                log.warning("server_profile_unavailable", status=me.status_code)
                return ServerLoginOutcome()
            profile = me.json() or {}
            if not profile.get("id"):
                return ServerLoginOutcome()
            return token, profile
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("server_login_unreachable", error=str(exc)[:200])
        return ServerLoginOutcome()


MCP_KEY_LABEL = "claude.ai (кнопка)"


async def mint_server_mcp_key(sess: dict[str, str], *, label: str = MCP_KEY_LABEL) -> str:
    """Create a personal MCP token on the server with this device's saved sign-in.

    claude.ai talks to the server, so the key must exist in the server DB, not the local one.
    """
    base = sess["server"]
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.post(
                f"{base}/api/auth/tokens",
                json={"label": label},
                headers={"Authorization": f"Bearer {sess['token']}"},
            )
    except httpx.HTTPError as exc:
        log.warning("server_mcp_key_unreachable", error=str(exc)[:200])
        raise auth_svc.AuthError(502, "server_unavailable", "Сервер недоступен. Попробуйте позже.") from exc
    if resp.status_code == 401:
        from app.services import sync as sync_svc

        sync_svc.clear_remote_session()
        # 409, not 401: a 401 here would make the web client drop its local session.
        raise auth_svc.AuthError(
            409, "server_session_expired", "Вход на сервер истёк. Выйдите и войдите снова."
        )
    if resp.status_code not in (200, 201):
        log.warning("server_mcp_key_failed", status=resp.status_code)
        raise auth_svc.AuthError(502, "server_unavailable", f"Сервер не выдал ключ (HTTP {resp.status_code}).")
    token = str((resp.json() or {}).get("token") or "")
    if not token:
        raise auth_svc.AuthError(502, "server_unavailable", "Сервер не вернул ключ.")
    return token


async def login_via_server(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    settings: Settings | None = None,
    proxied: bool = False,
) -> ServerLoginOutcome:
    """Sign in through the server. Empty outcome = no server / unreachable → caller uses local login."""
    cfg = settings or get_settings()
    if not server_login_enabled(cfg, proxied=proxied):
        return ServerLoginOutcome()
    base = server_base(cfg)
    got = await _fetch_server_session(base, username, password)
    if isinstance(got, ServerLoginOutcome):
        return got
    server_token, profile = got

    user = await adopt_server_identity(session, profile)
    # Keep an offline login on this device: same password, stored only as a hash.
    if not auth_svc.verify_password(user.password_hash, password):
        user.password_hash = auth_svc.hash_password(password)
        user.password_updated_at = auth_svc._bump_password_updated_at(user)
    user.failed_login_count = 0
    user.locked_until = None
    await session.commit()
    await session.refresh(user)

    from app.services import sync as sync_svc

    sync_svc.save_remote_session(base, server_token, username, user_id=user.id)
    try:
        sync_svc.start_catch_up()
    except RuntimeError:
        pass
    log.info("server_login_ok", user_id=user.id, server=base)
    return ServerLoginOutcome(token=auth_svc.issue_session_jwt(user, cfg))
