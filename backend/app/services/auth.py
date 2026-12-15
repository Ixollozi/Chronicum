"""Google OAuth, username/password auth (Argon2id), recovery codes, session JWT, and PATs."""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import httpx
import jwt
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings, get_settings
from app.logging_setup import get_logger
from app.models import RevokedToken, User, UserApiToken, UserRecoveryCode

log = get_logger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v3/userinfo"
PAT_PREFIX = "chr_"
LAST_USED_TOUCH_INTERVAL = timedelta(minutes=5)

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

# OWASP Argon2id baseline (strong, fast enough for single-process async server)
_PH = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1, type=Type.ID)
_DUMMY_PASSWORD_HASH = _PH.hash("Chronicum-Timing-Equalizer-Dummy-Secret-2026!")

# Common >=10-char weak passwords + keyboard walks (checked case-insensitively)
_WEAK_PASSWORDS: frozenset[str] = frozenset(
    {
        "1234567890",
        "0123456789",
        "12345678901",
        "123456789012",
        "0987654321",
        "9876543210",
        "1111111111",
        "0000000000",
        "2222222222",
        "3333333333",
        "4444444444",
        "5555555555",
        "6666666666",
        "7777777777",
        "8888888888",
        "9999999999",
        "aaaaaaaaaa",
        "password12",
        "password123",
        "password1234",
        "password12345",
        "password!1",
        "p@ssword123",
        "passw0rd123",
        "qwerty1234",
        "qwerty12345",
        "qwertyuiop",
        "qwertyuiop1",
        "qwertyuiop12",
        "asdfghjkl1",
        "zxcvbnm123",
        "1q2w3e4r5t",
        "1q2w3e4r5t6y",
        "1qaz2wsx3edc",
        "zaq12wsxcde3",
        "qazwsxedcrfv",
        "admin12345",
        "admin123456",
        "administrator",
        "root123456",
        "letmein123",
        "letmein1234",
        "welcome123",
        "welcome1234",
        "iloveyou12",
        "iloveyou123",
        "sunshine12",
        "princess12",
        "football12",
        "baseball12",
        "dragon1234",
        "monkey1234",
        "master1234",
        "shadow1234",
        "superman12",
        "batman1234",
        "trustno123",
        "michael123",
        "jennifer12",
        "charlie123",
        "alexander1",
        "starwars12",
        "pokemon123",
        "minecraft1",
        "chronicum1",
        "chronicum12",
        "chronicum123",
        "test123456",
        "testing123",
        "changeme12",
        "changeme123",
        "default123",
        "secret1234",
        "pass123456",
        "user123456",
        "login12345",
        "access1234",
        "system1234",
        "computer12",
        "internet12",
        "security12",
        "freedom123",
        "whatever12",
        "nothing123",
        "abcdefghij",
        "abcdefghijk",
        "12345qwert",
        "123456qwer",
        "1231231231",
        "1212121212",
        "1234123412",
        "qweasdzxc1",
        "qwe123qwe123",
        "пароль1234",
        "пароль12345",
        "йцукен1234",
        "йцукен12345",
        "йцукенгшщз",
        "привет1234",
        "привет12345",
        "админ12345",
        "солнышко12",
        "любовь1234",
    }
)
_SEQUENTIAL_SAMPLES = (
    "01234567890123456789",
    "98765432109876543210",
    "abcdefghijklmnopqrstuvwxyz",
    "zyxwvutsrqponmlkjihgfedcba",
    "qwertyuiopasdfghjklzxcvbnm",
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    "йцукенгшщзхъфывапролджэячсмитьбю",
)


class AuthError(Exception):
    """Domain auth exception mapped to JSON {detail, code}."""

    def __init__(
        self,
        status_code: int,
        code: str,
        detail: str,
        *,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.retry_after = retry_after


@dataclass(frozen=True)
class AuthContext:
    user_id: str | None
    is_admin: bool
    email: str | None = None
    email_verified: bool = False
    name: str | None = None
    picture_url: str | None = None
    is_owner: bool = False
    username: str | None = None
    has_password: bool = False
    token_key: str | None = None
    token_exp: int | None = None


# --------------------------------------------------------------------------- Auth rate limit & virtual lockout

_auth_windows: dict[tuple[str, str], deque[float]] = {}
_unknown_lockouts: dict[str, tuple[int, float]] = {}  # username_norm -> (fails, locked_until_mono)


def reset_auth_rate_limits() -> None:
    """Clear in-memory auth rate-limit windows and virtual lockouts (for tests)."""
    _auth_windows.clear()
    _unknown_lockouts.clear()


def _hit_auth_window(bucket: str, key: str, limit: int, period_sec: float = 60.0) -> int:
    """Return 0 if allowed, else retry-after seconds."""
    if limit <= 0:
        return 0
    now = time.monotonic()
    dq = _auth_windows.setdefault((bucket, key), deque())
    while dq and now - dq[0] >= period_sec:
        dq.popleft()
    if len(dq) >= limit:
        wait = max(1, int(period_sec - (now - dq[0]) + 0.999))
        return wait
    dq.append(now)
    return 0


def _check_auth_rate_limits(
    *,
    bucket: str,
    client_ip: str,
    ip_limit: int,
    username_norm: str | None = None,
    user_limit: int = 0,
) -> None:
    ip_key = (client_ip or "unknown").strip() or "unknown"
    wait = _hit_auth_window(f"{bucket}:ip", ip_key, ip_limit)
    if wait > 0:
        raise AuthError(
            429,
            "too_many_attempts",
            f"Слишком много попыток. Повторите через {wait} сек.",
            retry_after=wait,
        )
    if username_norm and user_limit > 0:
        u_wait = _hit_auth_window(f"{bucket}:user", username_norm, user_limit)
        if u_wait > 0:
            raise AuthError(
                429,
                "too_many_attempts",
                f"Слишком много попыток для этого аккаунта. Повторите через {u_wait} сек.",
                retry_after=u_wait,
            )


def _format_lockout_message(seconds_left: int) -> str:
    mins = max(1, (seconds_left + 59) // 60)
    return f"Слишком много неудачных попыток. Вход временно заблокирован — попробуйте через {mins} мин."


# --------------------------------------------------------------------------- Validation & Argon2id

def normalize_identifier(raw: str) -> str:
    return (raw or "").strip().lower()


def normalize_username(raw: str) -> str:
    return normalize_identifier(raw)


def validate_username(raw: str) -> tuple[str, str]:
    cleaned = (raw or "").strip()
    if not _USERNAME_RE.fullmatch(cleaned):
        raise AuthError(
            400,
            "invalid_username",
            "Логин должен быть длиной от 3 до 32 символов и содержать только латинские буквы, цифры и . _ -",
        )
    return cleaned, cleaned.lower()


def validate_password(
    password: str,
    *,
    username: str | None = None,
    email: str | None = None,
) -> None:
    if not isinstance(password, str) or not password.strip():
        raise AuthError(400, "weak_password", "Пароль должен содержать минимум 10 символов.")
    if len(password) < 10:
        raise AuthError(400, "weak_password", "Пароль должен содержать минимум 10 символов.")
    if len(password) > 128:
        raise AuthError(400, "weak_password", "Пароль не должен превышать 128 символов.")

    p_low = password.lower()
    if username:
        u_norm = username.strip().lower()
        if u_norm and (p_low == u_norm or (len(u_norm) >= 3 and u_norm in p_low)):
            raise AuthError(
                400,
                "weak_password",
                "Пароль не должен совпадать с логином или содержать его.",
            )

    if email:
        e_norm = email.strip().lower()
        local_part = e_norm.split("@", 1)[0].strip() if "@" in e_norm else e_norm
        if e_norm and (p_low == e_norm or (len(e_norm) >= 3 and e_norm in p_low)):
            raise AuthError(
                400,
                "weak_password",
                "Пароль не должен совпадать с почтой или содержать её.",
            )
        if local_part and (p_low == local_part or (len(local_part) >= 3 and local_part in p_low)):
            raise AuthError(
                400,
                "weak_password",
                "Пароль не должен совпадать с почтой или содержать её.",
            )

    if len(set(p_low)) <= 2:
        raise AuthError(
            400,
            "weak_password",
            "Пароль слишком простой — используйте более разнообразные символы.",
        )

    if p_low in _WEAK_PASSWORDS:
        raise AuthError(
            400,
            "weak_password",
            "Этот пароль слишком распространённый — выберите более надёжный.",
        )

    for seq in _SEQUENTIAL_SAMPLES:
        if p_low in seq:
            raise AuthError(
                400,
                "weak_password",
                "Пароль не должен состоять из простой последовательности символов.",
            )


def hash_password(password: str) -> str:
    return _PH.hash(password)


def verify_password(stored_hash: str | None, password: str) -> bool:
    """Verify password in near-constant Argon2id time even when user/hash is absent."""
    target = stored_hash or _DUMMY_PASSWORD_HASH
    try:
        ok = _PH.verify(target, password)
        return bool(stored_hash and ok)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def _normalize_recovery_code(raw: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (raw or "").upper())


def _mint_recovery_code_plain() -> str:
    chars = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(12))
    return f"{chars[:4]}-{chars[4:8]}-{chars[8:12]}"


async def generate_recovery_codes(
    session: AsyncSession,
    user_id: str,
    *,
    count: int = 10,
) -> list[str]:
    """Replace any existing unused recovery codes with `count` fresh one-time codes."""
    await session.execute(
        delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user_id)
    )
    plain_codes: list[str] = []
    for _ in range(count):
        plain = _mint_recovery_code_plain()
        norm = _normalize_recovery_code(plain)
        session.add(
            UserRecoveryCode(
                id=str(uuid4()),
                user_id=user_id,
                code_hash=_PH.hash(norm),
            )
        )
        plain_codes.append(plain)
    await session.flush()
    return plain_codes


# --------------------------------------------------------------------------- Tokens & JWT

def hash_api_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def mint_api_token_raw() -> str:
    return f"{PAT_PREFIX}{secrets.token_urlsafe(32)}"


def issue_session_jwt(user: User, settings: Settings | None = None) -> str:
    s = settings or get_settings()
    now = datetime.now(timezone.utc)
    iat = int(now.timestamp())
    pwd_at = getattr(user, "password_updated_at", None)
    pwd_us = 0
    if pwd_at is not None:
        if pwd_at.tzinfo is None:
            pwd_at = pwd_at.replace(tzinfo=timezone.utc)
        iat = max(iat, int(pwd_at.timestamp()))
        pwd_us = int(pwd_at.timestamp() * 1_000_000)
    payload = {
        "sub": user.id,
        "email": user.email,
        "username": getattr(user, "username", None),
        "name": user.name or getattr(user, "username", None),
        "picture": user.picture_url,
        "typ": "session",
        "jti": uuid4().hex,
        "iat": iat,
        "pwd_us": pwd_us,
        "exp": int((now + timedelta(days=max(1, s.jwt_ttl_days))).timestamp()),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm="HS256")


def decode_session_jwt(token: str, settings: Settings | None = None) -> dict | None:
    s = settings or get_settings()
    try:
        payload = jwt.decode(token, s.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    if payload.get("typ") != "session" or not payload.get("sub"):
        return None
    return payload


def session_token_key(token: str, payload: dict) -> str:
    """Stable revocation key: jti when present, else sha256 of the raw (legacy) token."""
    jti = payload.get("jti")
    if jti:
        return str(jti)[:64]
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


async def is_session_token_revoked(session: AsyncSession, token_key: str) -> bool:
    row = (
        await session.execute(select(RevokedToken.token_key).where(RevokedToken.token_key == token_key))
    ).first()
    return row is not None


async def purge_expired_revoked_tokens(session: AsyncSession) -> int:
    res = await session.execute(
        delete(RevokedToken).where(RevokedToken.expires_at < datetime.now(timezone.utc))
    )
    return int(res.rowcount or 0)


async def revoke_session_token(
    session: AsyncSession,
    *,
    token_key: str,
    user_id: str | None,
    expires_at: datetime,
) -> None:
    """Revoke exactly one session JWT; other tokens of the same user stay valid."""
    await purge_expired_revoked_tokens(session)
    if not await is_session_token_revoked(session, token_key):
        session.add(RevokedToken(token_key=token_key, user_id=user_id, expires_at=expires_at))
    await session.commit()


# --------------------------------------------------------------------------- Google OAuth

def google_authorize_url(
    settings: Settings | None = None,
    state: str | None = None,
    redirect_uri: str | None = None,
) -> str:
    s = settings or get_settings()
    from urllib.parse import urlencode

    params = {
        "client_id": s.google_client_id,
        "redirect_uri": redirect_uri or s.google_redirect_uri,
        "response_type": "code",
        "scope": "openid email profile",
        "access_type": "online",
        "prompt": "select_account",
        "state": state or secrets.token_urlsafe(16),
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


async def exchange_google_code(
    code: str,
    settings: Settings | None = None,
    redirect_uri: str | None = None,
) -> dict:
    s = settings or get_settings()
    async with httpx.AsyncClient(timeout=30.0) as client:
        token_res = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "code": code,
                "client_id": s.google_client_id,
                "client_secret": s.google_client_secret,
                "redirect_uri": redirect_uri or s.google_redirect_uri,
                "grant_type": "authorization_code",
            },
        )
        token_res.raise_for_status()
        tokens = token_res.json()
        access = tokens.get("access_token")
        if not access:
            raise ValueError("Google token response missing access_token")
        info_res = await client.get(
            GOOGLE_USERINFO_URL,
            headers={"Authorization": f"Bearer {access}"},
        )
        info_res.raise_for_status()
        return info_res.json()


async def _find_user_by_identifier(session: AsyncSession, identifier_norm: str) -> User | None:
    """Resolve user by verified email (when '@' is present) or by username_norm."""
    if not identifier_norm:
        return None
    if "@" in identifier_norm:
        return (
            await session.execute(
                select(User).where(
                    User.email_verified.is_(True),
                    (User.email_norm == identifier_norm) | (func.lower(User.email) == identifier_norm),
                )
            )
        ).scalars().first()
    return (
        await session.execute(select(User).where(User.username_norm == identifier_norm))
    ).scalars().first()


def _bump_password_updated_at(user: User) -> datetime:
    now_utc = datetime.now(timezone.utc)
    prev_pwd_at = getattr(user, "password_updated_at", None)
    if prev_pwd_at is not None:
        if prev_pwd_at.tzinfo is None:
            prev_pwd_at = prev_pwd_at.replace(tzinfo=timezone.utc)
        if now_utc <= prev_pwd_at:
            now_utc = prev_pwd_at + timedelta(microseconds=1)
    return now_utc


async def upsert_google_user(session: AsyncSession, info: dict) -> User:
    sub = str(info.get("sub") or "").strip()
    email = str(info.get("email") or "").strip().lower()
    if not sub or not email:
        raise ValueError("Google profile missing sub/email")
    if info.get("email_verified") is not True:
        raise AuthError(
            403,
            "email_not_verified",
            "Почта в Google-аккаунте не подтверждена. Подтвердите email в Google и повторите вход.",
        )
    name = (info.get("name") or info.get("given_name") or "").strip() or None
    picture = (info.get("picture") or "").strip() or None
    owner_email = (get_settings().owner_email or "").strip().lower()
    matches_owner = bool(owner_email and email == owner_email)

    user = (
        await session.execute(select(User).where(User.google_sub == sub))
    ).scalars().first()
    if user:
        other = (
            await session.execute(
                select(User.id).where(User.email_norm == email, User.id != user.id)
            )
        ).first()
        if other:
            raise AuthError(
                409,
                "email_conflict",
                "Эта почта уже привязана к другому аккаунту.",
            )
        user.email = email
        user.email_norm = email
        user.email_verified = True
        user.name = name
        user.picture_url = picture
        if matches_owner:
            user.is_owner = True
    else:
        existing_by_email = (
            await session.execute(select(User.id).where(User.email_norm == email))
        ).first()
        if existing_by_email is not None:
            raise AuthError(
                409,
                "email_conflict",
                "Эта почта уже привязана к другому аккаунту.",
            )
        user = User(
            id=str(uuid4()),
            google_sub=sub,
            email=email,
            email_norm=email,
            email_verified=True,
            name=name,
            picture_url=picture,
            is_owner=matches_owner,
        )
        session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


# --------------------------------------------------------------------------- Password Registration / Login / Recovery

async def register_password_user(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    client_ip: str = "unknown",
    settings: Settings | None = None,
) -> tuple[User, str, list[str]]:
    cfg = settings or get_settings()
    if not getattr(cfg, "password_auth_enabled", True):
        raise AuthError(403, "password_auth_disabled", "Регистрация по логину и паролю отключена.")
    if not getattr(cfg, "registration_open", True):
        raise AuthError(403, "registration_closed", "Регистрация новых пользователей временно закрыта.")

    _check_auth_rate_limits(
        bucket="register",
        client_ip=client_ip,
        ip_limit=int(getattr(cfg, "auth_register_rate_per_min", 5) or 5),
    )

    clean_username, username_norm = validate_username(username)
    validate_password(password, username=clean_username)

    existing = (
        await session.execute(select(User.id).where(User.username_norm == username_norm))
    ).first()
    if existing:
        raise AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.")

    pw_hash = hash_password(password)
    user = User(
        id=str(uuid4()),
        google_sub=None,
        email=None,
        email_norm=None,
        email_verified=False,
        username=clean_username,
        username_norm=username_norm,
        password_hash=pw_hash,
        name=clean_username,
        is_owner=False,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.") from exc

    recovery_codes = await generate_recovery_codes(session, user.id, count=10)
    await session.commit()
    await session.refresh(user)
    token = issue_session_jwt(user, cfg)
    log.info("password_user_registered", user_id=user.id, username=user.username_norm)
    return user, token, recovery_codes


async def login_password_user(
    session: AsyncSession,
    *,
    username: str,
    password: str,
    client_ip: str = "unknown",
    settings: Settings | None = None,
) -> tuple[User, str]:
    cfg = settings or get_settings()
    if not getattr(cfg, "password_auth_enabled", True):
        raise AuthError(403, "password_auth_disabled", "Вход по логину и паролю отключён.")

    ident_norm = normalize_identifier(username)
    _check_auth_rate_limits(
        bucket="login",
        client_ip=client_ip,
        ip_limit=int(getattr(cfg, "auth_login_rate_per_min", 12) or 12),
        username_norm=ident_norm or "__empty__",
        user_limit=int(getattr(cfg, "auth_login_user_rate_per_min", 8) or 8),
    )

    max_fails = max(1, int(getattr(cfg, "auth_lockout_max_failures", 5) or 5))
    lock_minutes = max(1, int(getattr(cfg, "auth_lockout_duration_minutes", 15) or 15))
    now_utc = datetime.now(timezone.utc)
    now_mono = time.monotonic()

    user = await _find_user_by_identifier(session, ident_norm) if ident_norm else None

    # Check account lockout (and virtual lockout for non-existent accounts so behavior is identical).
    # Note: password lockout never blocks Google OAuth sign-in.
    if user is not None and user.locked_until is not None:
        locked_until = user.locked_until
        if locked_until.tzinfo is None:
            locked_until = locked_until.replace(tzinfo=timezone.utc)
        if locked_until > now_utc:
            verify_password(None, password)  # keep Argon2id timing constant
            secs_left = int((locked_until - now_utc).total_seconds())
            raise AuthError(
                429,
                "too_many_attempts",
                _format_lockout_message(secs_left),
                retry_after=max(1, secs_left),
            )
    elif user is None and ident_norm:
        v_fails, v_until = _unknown_lockouts.get(ident_norm, (0, 0.0))
        if v_until > now_mono:
            verify_password(None, password)
            secs_left = int(v_until - now_mono)
            raise AuthError(
                429,
                "too_many_attempts",
                _format_lockout_message(secs_left),
                retry_after=max(1, secs_left),
            )

    stored_hash = user.password_hash if user is not None else None
    password_ok = verify_password(stored_hash, password if isinstance(password, str) else "")

    if not password_ok or user is None:
        if user is not None:
            fails = int(user.failed_login_count or 0) + 1
            user.failed_login_count = fails
            if fails >= max_fails:
                user.locked_until = now_utc + timedelta(minutes=lock_minutes)
                user.failed_login_count = 0
                await session.commit()
                secs = lock_minutes * 60
                log.warning("auth_account_locked", user_id=user.id)
                raise AuthError(
                    429,
                    "too_many_attempts",
                    _format_lockout_message(secs),
                    retry_after=secs,
                )
            await session.commit()
        elif ident_norm:
            v_fails, _ = _unknown_lockouts.get(ident_norm, (0, 0.0))
            v_fails += 1
            if v_fails >= max_fails:
                _unknown_lockouts[ident_norm] = (0, now_mono + lock_minutes * 60)
                secs = lock_minutes * 60
                raise AuthError(
                    429,
                    "too_many_attempts",
                    _format_lockout_message(secs),
                    retry_after=secs,
                )
            _unknown_lockouts[ident_norm] = (v_fails, 0.0)

        raise AuthError(401, "invalid_credentials", "Неверный логин/почта или пароль.")

    if user.failed_login_count or user.locked_until is not None:
        user.failed_login_count = 0
        user.locked_until = None
        await session.commit()
    _unknown_lockouts.pop(ident_norm, None)

    token = issue_session_jwt(user, cfg)
    log.info("password_login_ok", user_id=user.id)
    return user, token


async def change_user_password(
    session: AsyncSession,
    *,
    user: User,
    current_password: str | None,
    new_password: str,
    settings: Settings | None = None,
) -> str:
    cfg = settings or get_settings()
    if not user.password_hash:
        raise AuthError(
            400,
            "password_not_set",
            "Пароль ещё не задан. Задайте пароль в разделе «Установить пароль».",
        )
    if not current_password or not verify_password(user.password_hash, current_password):
        raise AuthError(401, "invalid_credentials", "Текущий пароль указан неверно.")
    if current_password == new_password:
        raise AuthError(400, "weak_password", "Новый пароль должен отличаться от текущего.")
    validate_password(new_password, username=user.username, email=user.email)

    now_utc = _bump_password_updated_at(user)
    user.password_hash = hash_password(new_password)
    user.password_updated_at = now_utc
    user.failed_login_count = 0
    user.locked_until = None
    await session.commit()
    await session.refresh(user)
    log.info("password_changed", user_id=user.id)
    return issue_session_jwt(user, cfg)


async def set_initial_password(
    session: AsyncSession,
    *,
    user: User,
    username: str | None = None,
    new_password: str,
    settings: Settings | None = None,
) -> tuple[str, list[str]]:
    """Attach password (and optional login) to an account without one (e.g. Google-only), from a live session."""
    cfg = settings or get_settings()
    if not getattr(cfg, "password_auth_enabled", True):
        raise AuthError(403, "password_auth_disabled", "Вход по логину и паролю отключён.")
    if user.password_hash:
        raise AuthError(
            409,
            "password_already_set",
            "Пароль уже задан. Используйте смену пароля с текущим паролем.",
        )

    _check_auth_rate_limits(
        bucket="setpw",
        client_ip=f"user:{user.id}",
        ip_limit=int(getattr(cfg, "auth_register_rate_per_min", 5) or 5),
    )

    raw_username = (username or "").strip()
    clean_username: str | None = None
    username_norm: str | None = None
    if raw_username:
        clean_username, username_norm = validate_username(raw_username)
        taken = (
            await session.execute(
                select(User.id).where(User.username_norm == username_norm, User.id != user.id)
            )
        ).first()
        if taken:
            raise AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.")
    else:
        has_verified_email = bool(user.email and getattr(user, "email_verified", False))
        if not has_verified_email and not user.username_norm:
            raise AuthError(
                400,
                "invalid_username",
                "Укажите логин (у аккаунта нет подтверждённой почты).",
            )

    validate_password(new_password, username=clean_username or user.username, email=user.email)

    now_utc = _bump_password_updated_at(user)
    if clean_username is not None and username_norm is not None:
        user.username = clean_username
        user.username_norm = username_norm
    user.password_hash = hash_password(new_password)
    user.password_updated_at = now_utc
    user.failed_login_count = 0
    user.locked_until = None
    await session.execute(delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.") from exc

    recovery_codes = await generate_recovery_codes(session, user.id, count=10)
    await session.commit()
    await session.refresh(user)
    log.info("password_initial_set", user_id=user.id, has_username=bool(user.username_norm))
    return issue_session_jwt(user, cfg), recovery_codes


async def reset_password_with_recovery(
    session: AsyncSession,
    *,
    username: str,
    recovery_code: str,
    new_password: str,
    client_ip: str = "unknown",
    settings: Settings | None = None,
) -> tuple[User, str]:
    cfg = settings or get_settings()
    if not getattr(cfg, "password_auth_enabled", True):
        raise AuthError(403, "password_auth_disabled", "Вход по логину и паролю отключён.")

    ident_norm = normalize_identifier(username)
    _check_auth_rate_limits(
        bucket="recovery",
        client_ip=client_ip,
        ip_limit=int(getattr(cfg, "auth_recovery_rate_per_min", 6) or 6),
        username_norm=ident_norm or "__empty__",
        user_limit=int(getattr(cfg, "auth_recovery_rate_per_min", 6) or 6),
    )

    norm_code = _normalize_recovery_code(recovery_code)
    user = await _find_user_by_identifier(session, ident_norm) if ident_norm else None

    matched_row: UserRecoveryCode | None = None
    if user is not None and norm_code:
        rows = (
            await session.execute(
                select(UserRecoveryCode).where(
                    UserRecoveryCode.user_id == user.id,
                    UserRecoveryCode.used_at.is_(None),
                )
            )
        ).scalars().all()
        if not rows:
            verify_password(None, norm_code)
        else:
            for row in rows:
                if verify_password(row.code_hash, norm_code):
                    matched_row = row
                    break
    else:
        verify_password(None, norm_code or "invalid")

    if user is None or matched_row is None:
        if user is not None:
            max_fails = max(1, int(getattr(cfg, "auth_lockout_max_failures", 5) or 5))
            lock_minutes = max(1, int(getattr(cfg, "auth_lockout_duration_minutes", 15) or 15))
            fails = int(user.failed_login_count or 0) + 1
            user.failed_login_count = fails
            if fails >= max_fails:
                user.locked_until = datetime.now(timezone.utc) + timedelta(minutes=lock_minutes)
                user.failed_login_count = 0
            await session.commit()
        raise AuthError(
            401,
            "invalid_recovery_code",
            "Неверный логин/почта или одноразовый код восстановления.",
        )

    validate_password(new_password, username=user.username, email=user.email)
    now_utc = _bump_password_updated_at(user)
    matched_row.used_at = now_utc
    user.password_hash = hash_password(new_password)
    user.password_updated_at = now_utc
    user.failed_login_count = 0
    user.locked_until = None
    await session.commit()
    await session.refresh(user)
    token = issue_session_jwt(user, cfg)
    log.info("password_reset_via_recovery", user_id=user.id)
    return user, token


# --------------------------------------------------------------------------- Personal API Tokens

async def lookup_api_token(session: AsyncSession, raw: str) -> tuple[User, UserApiToken] | None:
    digest = hash_api_token(raw)
    row = (
        await session.execute(
            select(UserApiToken, User)
            .join(User, User.id == UserApiToken.user_id)
            .where(UserApiToken.token_hash == digest, UserApiToken.revoked_at.is_(None))
        )
    ).first()
    if not row:
        return None
    token, user = row
    now = datetime.now(timezone.utc)
    last_used = token.last_used_at
    if last_used is not None and last_used.tzinfo is None:
        last_used = last_used.replace(tzinfo=timezone.utc)
    if last_used is None or (now - last_used) >= LAST_USED_TOUCH_INTERVAL:
        token.last_used_at = now
        try:
            # Bookkeeping only: never make a read request wait ~30 s behind a processing write.
            from app.db import flush_with_short_lock_wait

            await flush_with_short_lock_wait(session)
            await session.commit()
        except OperationalError:
            await session.rollback()
            refreshed = (
                await session.execute(
                    select(UserApiToken, User)
                    .join(User, User.id == UserApiToken.user_id)
                    .where(UserApiToken.token_hash == digest, UserApiToken.revoked_at.is_(None))
                )
            ).first()
            if refreshed:
                token, user = refreshed
    return user, token


async def list_api_tokens(session: AsyncSession, user_id: str) -> list[UserApiToken]:
    rows = (
        await session.execute(
            select(UserApiToken)
            .where(UserApiToken.user_id == user_id, UserApiToken.revoked_at.is_(None))
            .order_by(UserApiToken.created_at.desc())
        )
    ).scalars().all()
    return list(rows)


async def create_api_token(
    session: AsyncSession, user_id: str, *, label: str | None = None
) -> tuple[UserApiToken, str]:
    raw = mint_api_token_raw()
    row = UserApiToken(
        id=str(uuid4()),
        user_id=user_id,
        token_hash=hash_api_token(raw),
        token_prefix=raw[:10],
        label=(label or "").strip() or None,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row, raw


async def revoke_api_token(session: AsyncSession, user_id: str, token_id: str) -> bool:
    row = (
        await session.execute(
            select(UserApiToken).where(
                UserApiToken.id == token_id,
                UserApiToken.user_id == user_id,
                UserApiToken.revoked_at.is_(None),
            )
        )
    ).scalars().first()
    if not row:
        return False
    row.revoked_at = datetime.now(timezone.utc)
    await session.commit()
    return True


async def get_user(session: AsyncSession, user_id: str) -> User | None:
    return (await session.execute(select(User).where(User.id == user_id))).scalars().first()
