import asyncio
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.gzip import GZipMiddleware

from app.api.auth_routes import router as auth_router
from app.api.deps import AuthContext, require_auth
from app.api.oauth_routes import router as oauth_router
from app.api.agent_docs_routes import router as agent_docs_router
from app.api.claude_sync_routes import router as claude_sync_router
from app.api.routes import router as api_router
from app.api.sync_routes import router as sync_router
from app.config import get_settings
from app.db import get_session
from app.logging_setup import get_logger, setup_logging
from app.mcp_http import build_mcp_asgi, mcp_http_enabled
from app.middleware_access import AccessLogMiddleware
from app.security_middleware import (
    RateLimitMiddleware,
    RequestBodyLimitMiddleware,
    SecurityHeadersMiddleware,
)
from app.services.auth import AuthError
from app.services.disk_guard import DiskGuardError, get_cached_disk_status, read_disk_state
from app.services.quotas import QuotaExceededError

settings = get_settings()
setup_logging(settings.log_level)
log = get_logger(__name__)
_mcp_server, _mcp_asgi = build_mcp_asgi()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    current = get_settings()
    current.validate_security_posture()
    for warning in current.security_warnings():
        log.warning("security_posture_warning", detail=warning)
    if current.dev_auto_login_owner:
        log.warning(
            "dev_auto_login_owner_enabled",
            app_env=current.app_env,
            note="Local loopback/LAN requests can auto-sign in as owner via /api/auth/dev-login",
        )
    backup_task = None
    sync_task = None
    sqlite_lock = None
    if current.is_lite:
        from app.db import init_lite_db
        from app.services.backup import resolve_sqlite_db_path, start_auto_backup_task
        from app.services.queue import recover_lite_queue, start_lite_watchdog

        if current.is_production and current.is_sqlite:
            db_path = resolve_sqlite_db_path(current.database_url)
            if db_path is not None:
                from app.services.sqlite_lock import acquire_sqlite_process_lock

                sqlite_lock = acquire_sqlite_process_lock(db_path)

        await init_lite_db()
        try:
            await recover_lite_queue()
        except Exception as e:  # noqa: BLE001 — startup must not die on reclaim
            log.warning("startup_reclaim_failed", error=str(e)[:300])
        start_lite_watchdog()
        backup_task = start_auto_backup_task(current)
    else:
        try:
            from app.services.queue import reclaim_and_enqueue

            await reclaim_and_enqueue()
        except Exception as e:  # noqa: BLE001 — startup must not die on reclaim
            log.warning("startup_reclaim_failed", error=str(e)[:300])
    if current.ai_provider == "groq" and current.ai_ready:
        from app.services.groq_health import probe_groq_llm

        await probe_groq_llm(current)
    try:
        from app.services.sync import start_auto_sync_task

        sync_task = start_auto_sync_task(current)
    except Exception as e:  # noqa: BLE001 — sync must not block startup
        log.warning("auto_sync_start_failed", error=str(e)[:300])
    claude_task = None
    try:
        from app.services.claude_sync import start_task as start_claude_sync

        claude_task = start_claude_sync()
    except Exception as e:  # noqa: BLE001 — optional device feature
        log.warning("claude_sync_start_failed", error=str(e)[:300])
    scan_task = None
    try:
        from app.services.contradictions import start_contradiction_scan_task

        scan_task = start_contradiction_scan_task(current)
    except Exception as e:  # noqa: BLE001 — optional background job
        log.warning("contradiction_scan_start_failed", error=str(e)[:300])
    manager = getattr(_mcp_server, "session_manager", None) if _mcp_server is not None else None
    try:
        if manager is not None:
            async with manager.run():
                yield
        else:
            yield
    finally:
        try:
            for task in (sync_task, backup_task, claude_task, scan_task):
                if task is not None:
                    task.cancel()
            await asyncio.gather(
                *(t for t in (sync_task, backup_task, claude_task, scan_task) if t is not None),
                return_exceptions=True,
            )
        finally:
            try:
                if current.is_lite:
                    from app.services.queue import shutdown_lite_queue

                    await shutdown_lite_queue()
            finally:
                if sqlite_lock is not None:
                    sqlite_lock.release()


_docs = bool(settings.api_docs_enabled and not settings.is_production)
app = FastAPI(
    title="Chronicum",
    version="0.3.0",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)


@app.exception_handler(AuthError)
async def _auth_error(_request: Request, exc: AuthError) -> JSONResponse:
    headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.detail, "code": exc.code},
        headers=headers,
    )


@app.exception_handler(QuotaExceededError)
async def _quota_error(_request: Request, exc: QuotaExceededError) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": exc.message, "code": exc.code},
    )


@app.exception_handler(DiskGuardError)
async def _disk_guard_error(_request: Request, exc: DiskGuardError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": exc.message, "code": "disk_space_low"},
    )


@app.exception_handler(Exception)
async def _unhandled_error(request: Request, exc: Exception) -> JSONResponse:
    # Details (and the traceback) go to the server log only, never to the client.
    log.error("unhandled_exception", path=request.url.path, error_type=type(exc).__name__)
    return JSONResponse(
        status_code=500,
        content={"detail": "Внутренняя ошибка сервера. Подробности записаны в лог."},
    )


class _McpPathNormalizeMiddleware:
    """Serve /mcp without Starlette's 307 trailing-slash Mount redirect."""

    def __init__(self, asgi_app):
        self.asgi_app = asgi_app

    async def __call__(self, scope, receive, send):
        if _mcp_asgi is not None and scope.get("type") == "http" and scope.get("path") == "/mcp":
            scope = dict(scope)
            scope["path"] = "/mcp/"
            raw_path = scope.get("raw_path")
            if isinstance(raw_path, bytes) and raw_path == b"/mcp":
                scope["raw_path"] = b"/mcp/"
        await self.asgi_app(scope, receive, send)


class _ApiGZipMiddleware:
    """Compress JSON/text API responses while bypassing streaming MCP and binary media."""

    def __init__(self, asgi_app, minimum_size: int = 500):
        self.asgi_app = asgi_app
        self.gzip_app = GZipMiddleware(asgi_app, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            path = scope.get("path") or ""
            if (
                path.startswith("/mcp")
                or path.endswith("/audio")
                or path.endswith("/tts")
                or "/moments/" in path
            ):
                await self.asgi_app(scope, receive, send)
                return
            await self.gzip_app(scope, receive, send)
            return
        await self.asgi_app(scope, receive, send)


# Starlette runs the last-added middleware first: MCP path norm -> CORS -> gzip -> headers -> access log -> limits.
app.add_middleware(RequestBodyLimitMiddleware)
app.add_middleware(RateLimitMiddleware)
app.add_middleware(AccessLogMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(_ApiGZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Request-Id", "Mcp-Session-Id", "Mcp-Protocol-Version"],
    expose_headers=["X-Request-Id", "Retry-After"],
    max_age=600,
)
app.add_middleware(_McpPathNormalizeMiddleware)
app.include_router(auth_router)
app.include_router(api_router)
app.include_router(sync_router)
app.include_router(oauth_router)
app.include_router(agent_docs_router)
app.include_router(claude_sync_router)
if _mcp_asgi is not None:
    app.mount("/mcp", _mcp_asgi)


async def _ai_ready_including_pool(s, session) -> bool:
    """`.env` key OR any enabled key in the key pool (same rule search uses)."""
    if s.ai_ready:
        return True
    import asyncio

    from app.services.key_pool import any_provider_ready

    try:
        # Liveness probe: never let a locked/slow DB hang it; fall back to "not ready".
        return await asyncio.wait_for(any_provider_ready(session), timeout=2.0)
    except Exception:
        return False


@app.get("/health")
async def health(session: AsyncSession = Depends(get_session)) -> JSONResponse:
    """Public liveness probe: no provider/model/usage details (those need auth)."""
    s = get_settings()
    disk = get_cached_disk_status(s)
    return JSONResponse(
        {
            "status": "ok",
            "mode": "lite" if s.is_lite else "full",
            "ai_ready": await _ai_ready_including_pool(s, session),
            "web_ready": True,
            "disk_ok": disk.disk_ok,
            "media_ingest": disk.media_ingest,
            "mcp_http": mcp_http_enabled(),
            "mcp_path": "/mcp" if mcp_http_enabled() else None,
        }
    )


@app.get("/api/health/details")
async def health_details(_auth: AuthContext = Depends(require_auth)) -> JSONResponse:
    s = get_settings()
    from app.services.groq_health import get_groq_llm_status

    disk = get_cached_disk_status(s)
    disk_state = read_disk_state(s)
    groq_ok, groq_err = get_groq_llm_status()
    usage_alert = None
    try:
        from datetime import datetime, timezone

        from sqlalchemy import func, select

        from app.db import SessionLocal
        from app.models import Material

        # Soft daily budget (tokens in+out). Not a hard stop — warning for free-tier.
        soft_limit = 250_000
        day_start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        async with SessionLocal() as session:
            row = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(Material.usage_tokens_in), 0),
                        func.coalesce(func.sum(Material.usage_tokens_out), 0),
                    ).where(Material.updated_at >= day_start)
                )
            ).one()
            used = int(row[0] or 0) + int(row[1] or 0)
            if used >= soft_limit:
                usage_alert = {
                    "level": "warn",
                    "message": f"Groq usage today ~{used} tokens (soft limit {soft_limit})",
                    "tokens_today": used,
                    "soft_limit": soft_limit,
                }
            else:
                usage_alert = {
                    "level": "ok",
                    "tokens_today": used,
                    "soft_limit": soft_limit,
                }
    except Exception:
        usage_alert = None

    return JSONResponse(
        {
            "status": "ok",
            "mode": "lite" if s.is_lite else "full",
            "secrets_ready": s.secrets_ready,
            "telegram_ready": s.telegram_ready,
            "ai_ready": s.ai_ready,
            "ai_provider": s.ai_provider,
            "transcribe_provider": s.transcribe_provider,
            "groq_llm_model": s.groq_llm_model,
            "groq_llm_ok": groq_ok,
            "groq_llm_error": groq_err,
            "usage_alert": usage_alert,
            "disk": {
                "level": disk.level,
                "disk_ok": disk.disk_ok,
                "media_ingest": disk.media_ingest,
                "disk_free_gb": disk.free_gb,
                "alert_gb": disk.alert_gb,
                "short_window_gb": disk.short_window_gb,
                "hard_gb": disk.hard_gb,
                "resume_gb": disk.resume_gb,
                "last_cleanup": disk_state.get("last_summary"),
            },
            "web_ready": True,
            "mcp_http": mcp_http_enabled(),
            "mcp_path": "/mcp" if mcp_http_enabled() else None,
        }
    )
