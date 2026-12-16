"""Keep this computer's Claude skills and rules (~/.claude) in step with the Chronicum cloud.

Runs inside the local Chronicum app (never on the server): on start, every 10 minutes, and on
"Sync now". Switched on/off per device in Settings -> IDE. Uses the same code as
``scripts/agent_sync.py`` (the Claude Code SessionStart hook), with a lock file so the two
never write at the same time, and the server sign-in of this app, so no extra login is needed.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import PROJECT_ROOT, get_settings
from app.logging_setup import get_logger
from app.models import AppSetting

log = get_logger(__name__)

SETTING_KEY = "claude_sync_enabled"
INTERVAL_SEC = 600
FIRST_RUN_DELAY_SEC = 20
_SCRIPT = PROJECT_ROOT / "scripts" / "agent_sync.py"

_module: ModuleType | None = None
_run_lock = asyncio.Lock()
_state: dict[str, Any] = {"last_run": None, "last_ok": None, "last_error": None, "last_report": None, "running": False}


def _script() -> ModuleType:
    global _module
    if _module is None:
        spec = importlib.util.spec_from_file_location("chronicum_agent_sync", _SCRIPT)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"sync script not found: {_SCRIPT}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["chronicum_agent_sync"] = mod
        spec.loader.exec_module(mod)
        _module = mod
    return _module


def claude_dir() -> Path:
    raw = (getattr(get_settings(), "claude_dir", "") or "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".claude"


def credentials() -> tuple[str, str] | None:
    """Server + token: this app's server sign-in first, then the env sync settings."""
    from app.services.sync import load_remote_session

    sess = load_remote_session()
    if sess and sess.get("server") and sess.get("token"):
        return sess["server"].rstrip("/"), sess["token"]
    s = get_settings()
    url = (s.chronicum_sync_remote_url or "").strip().rstrip("/")
    tok = (s.chronicum_sync_token or "").strip()
    return (url, tok) if url and tok else None


def availability() -> tuple[bool, str | None]:
    if get_settings().is_production:
        return False, "server"  # the server has no Claude folder of yours
    if credentials() is None:
        return False, "not_signed_in"
    return True, None


async def is_enabled(session: AsyncSession) -> bool:
    row = await session.get(AppSetting, SETTING_KEY)
    return bool(row and row.value.strip().lower() in {"1", "true", "yes"})


async def set_enabled(session: AsyncSession, enabled: bool) -> None:
    row = await session.get(AppSetting, SETTING_KEY)
    if row is None:
        session.add(AppSetting(key=SETTING_KEY, value="true" if enabled else "false"))
    else:
        row.value = "true" if enabled else "false"
    await session.commit()
    try:  # the Claude Code hook reads the same switch
        await asyncio.to_thread(_script().set_disabled, claude_dir(), not enabled)
    except Exception as exc:  # noqa: BLE001 - the setting itself is saved
        log.warning("claude_sync_flag_write_failed", error=str(exc)[:200])


def _summary(report: dict[str, list[str]]) -> dict[str, Any]:
    return {k: len(v) for k, v in report.items()} | {
        "changed": [x for k in ("pulled", "pushed", "conflicts", "trashed", "excluded") for x in report.get(k, [])][:30],
        "errors": report.get("errors", [])[:10],
    }


async def run_once(reason: str = "manual") -> dict[str, Any]:
    ok, why = availability()
    if not ok:
        raise RuntimeError("Войдите в Chronicum через аккаунт сервера" if why == "not_signed_in" else "Недоступно на сервере")
    if _run_lock.locked():
        return status_snapshot()
    async with _run_lock:
        server, token = credentials()  # type: ignore[misc]
        mod = _script()
        _state["running"] = True
        _state["last_run"] = datetime.now(timezone.utc).isoformat()
        try:
            report = await asyncio.to_thread(
                mod.sync_locked,
                mod.Api(server, token),
                claude_dir(),
                dry_run=False,
                push_deletes=False,
                source="Chronicum app",
            )
        except mod.SyncBusy:
            _state["last_error"] = None
            return status_snapshot()
        except Exception as exc:  # noqa: BLE001 - reported in Settings
            _state["last_error"] = str(exc)[:300]
            log.warning("claude_sync_failed", reason=reason, error=str(exc)[:300])
            raise RuntimeError(str(exc)[:300]) from exc
        finally:
            _state["running"] = False
        _state["last_ok"] = datetime.now(timezone.utc).isoformat()
        _state["last_error"] = "; ".join(report.get("errors", [])[:3]) or None
        _state["last_report"] = _summary(report)
        changed = _state["last_report"]["changed"]
        if changed:
            log.info("claude_sync_done", reason=reason, **{k: v for k, v in _state["last_report"].items() if isinstance(v, int) and v})
        return status_snapshot()


def status_snapshot() -> dict[str, Any]:
    ok, why = availability()
    return {
        "available": ok,
        "unavailable_reason": why,
        "claude_dir": str(claude_dir()),
        "interval_sec": INTERVAL_SEC,
        **_state,
    }


async def _loop() -> None:
    from app.db import SessionLocal

    await asyncio.sleep(FIRST_RUN_DELAY_SEC)
    while True:
        try:
            async with SessionLocal() as session:
                enabled = await is_enabled(session)
            if enabled and availability()[0]:
                await run_once("auto")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - already logged in run_once
            pass
        await asyncio.sleep(INTERVAL_SEC)


def start_task() -> asyncio.Task | None:
    if get_settings().is_production:
        return None
    return asyncio.create_task(_loop(), name="claude_sync")
