"""Local break-glass CLI to set/reset a backup password when Google OAuth is unavailable.

Usage (from backend/ or with PYTHONPATH=backend):
    python -m app.cli_auth set-password --email user@gmail.com [--username optional_login]

Security invariants:
- Local DB access only; password is NEVER accepted via CLI arguments (always prompted via getpass).
- Enforces the exact same Argon2id hashing and password policy as the HTTP API.
- Rotates password_updated_at (invalidating all prior session JWTs) and prints 10 fresh
  one-time recovery codes ONCE to stdout; neither password nor codes are ever logged.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
from collections.abc import Callable

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import SessionLocal, engine
from app.logging_setup import get_logger
from app.models import User
from app.services import auth as auth_svc
from app.services.schema_migrate import ensure_schema, migrate_users_table_sqlite

log = get_logger(__name__)


async def set_password_for_email(
    session: AsyncSession,
    *,
    email: str,
    new_password: str,
    username: str | None = None,
) -> tuple[User, list[str]]:
    """Set or rotate backup password for a verified-email account (local break-glass)."""
    email_norm = auth_svc.normalize_identifier(email)
    if not email_norm or "@" not in email_norm:
        raise auth_svc.AuthError(400, "invalid_email", "Укажите корректный email аккаунта.")

    user = (
        await session.execute(
            select(User).where(
                User.email_verified.is_(True),
                (User.email_norm == email_norm) | (func.lower(User.email) == email_norm),
            )
        )
    ).scalars().first()
    if user is None:
        raise auth_svc.AuthError(
            404,
            "user_not_found",
            "Аккаунт с такой подтверждённой почтой не найден в локальной базе.",
        )

    raw_username = (username or "").strip()
    clean_username: str | None = None
    username_norm: str | None = None
    if raw_username:
        clean_username, username_norm = auth_svc.validate_username(raw_username)
        taken = (
            await session.execute(
                select(User.id).where(User.username_norm == username_norm, User.id != user.id)
            )
        ).first()
        if taken:
            raise auth_svc.AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.")

    auth_svc.validate_password(
        new_password,
        username=clean_username or user.username,
        email=user.email,
    )

    now_utc = auth_svc._bump_password_updated_at(user)
    if clean_username is not None and username_norm is not None:
        user.username = clean_username
        user.username_norm = username_norm
    user.password_hash = auth_svc.hash_password(new_password)
    user.password_updated_at = now_utc
    user.failed_login_count = 0
    user.locked_until = None

    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise auth_svc.AuthError(409, "username_taken", "Этот логин уже занят. Выберите другой.") from exc

    recovery_codes = await auth_svc.generate_recovery_codes(session, user.id, count=10)
    await session.commit()
    await session.refresh(user)
    # Never log password or recovery codes — only user_id.
    log.info("cli_break_glass_password_set", user_id=user.id)
    return user, recovery_codes


def prompt_new_password(prompt_fn: Callable[[str], str] = getpass.getpass) -> str:
    first = prompt_fn("Новый пароль (мин. 10 символов): ")
    second = prompt_fn("Повторите пароль: ")
    if first != second:
        raise auth_svc.AuthError(400, "password_mismatch", "Пароли не совпадают.")
    return first


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli_auth",
        description="Локальный аварийный CLI для резервного пароля Chronicum (пароль вводится только интерактивно).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sp = sub.add_parser(
        "set-password",
        help="Задать или обновить резервный пароль для аккаунта с подтверждённой почтой",
    )
    sp.add_argument("--email", required=True, help="Подтверждённая почта Google-аккаунта")
    sp.add_argument(
        "--username",
        default=None,
        help="Необязательный логин [A-Za-z0-9_.-] (можно не указывать — вход будет по почте)",
    )
    return parser


async def _run_set_password(
    *,
    email: str,
    username: str | None = None,
    prompt_fn: Callable[[str], str] = getpass.getpass,
) -> int:
    settings = get_settings()
    if engine.dialect.name == "sqlite":
        async with engine.connect() as raw_conn:
            await raw_conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
            await migrate_users_table_sqlite(raw_conn)
            await raw_conn.exec_driver_sql("PRAGMA foreign_keys = ON")
    async with engine.begin() as conn:
        await ensure_schema(conn, owner_email=settings.owner_email)

    try:
        new_password = prompt_new_password(prompt_fn=prompt_fn)
    except (KeyboardInterrupt, EOFError):
        print("\nОтменено.", file=sys.stderr)
        return 130
    except auth_svc.AuthError as exc:
        print(f"Ошибка: {exc.detail}", file=sys.stderr)
        return 1

    async with SessionLocal() as session:
        try:
            user, codes = await set_password_for_email(
                session,
                email=email,
                new_password=new_password,
                username=username,
            )
        except auth_svc.AuthError as exc:
            print(f"Ошибка: {exc.detail}", file=sys.stderr)
            return 1

    print(f"\nРезервный пароль установлен для {user.email}.")
    if user.username:
        print(f"Также доступен вход по логину: {user.username}")
    print("Все предыдущие сессии отозваны. Сохраните 10 одноразовых кодов восстановления (показаны 1 раз):\n")
    for idx, code in enumerate(codes, 1):
        print(f"  {idx:2d}. {code}")
    print("\nПосле закрытия терминала посмотреть эти коды снова будет невозможно.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "set-password":
        return asyncio.run(_run_set_password(email=args.email, username=args.username))
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
