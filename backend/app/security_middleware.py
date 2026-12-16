"""Pure-ASGI hardening middlewares: security headers, body size cap, rate limit + brute force lockout.

In-memory state is per process (fine for the single-process lite server). Settings are read
per request so tests and env changes apply without re-creating the app.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections import deque
from typing import Any

from app.config import get_settings
from app.logging_setup import get_logger

log = get_logger("chronicum.security")

Scope = dict[str, Any]

_HEAVY_POST_RE = re.compile(
    r"^/api/(?:search|composer|tts|embeddings/reindex|settings/keys/check|corrections/global"
    r"|materials/[^/]+/(?:digest|explain|evaluate|opinion|moments|reprocess|retry|process-full)"
    r"|clients/[^/]+/summary/refresh)/?$"
)
_INGEST_POST_RE = re.compile(
    r"^/api/(?:materials/(?:note|url|upload)|clients/[^/]+/(?:paste|paste/preview|messages|materials))/?$"
)
_UPLOAD_PATH = "/api/materials/upload"
_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")


def _header(scope: Scope, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            return v.decode("latin-1")
    return ""


def client_ip(scope: Scope) -> str:
    if get_settings().trust_proxy_headers:
        fwd = _header(scope, b"x-forwarded-for")
        if fwd:
            return fwd.split(",", 1)[0].strip()
    client = scope.get("client")
    return str(client[0]) if client else "unknown"


async def _send_json(send, status: int, payload: dict, headers: list[tuple[bytes, bytes]] | None = None) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json; charset=utf-8"),
                (b"content-length", str(len(body)).encode()),
                *(headers or []),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


# --------------------------------------------------------------------------- headers


class SecurityHeadersMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        settings = get_settings()
        is_https = scope.get("scheme") == "https" or _header(scope, b"x-forwarded-proto") == "https"

        extra: list[tuple[bytes, bytes]] = [
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=(), payment=()"),
            (b"cross-origin-opener-policy", b"same-origin"),
        ]
        if not path.startswith(_DOCS_PATHS):
            extra.append(
                (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
            )
        if path.startswith("/api/auth/"):
            extra.append((b"cache-control", b"no-store"))
        if is_https or settings.security_hsts:
            extra.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers") or [])
                present = {k.lower() for k, _ in headers}
                headers.extend((k, v) for k, v in extra if k not in present)
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, _send)


# --------------------------------------------------------------------------- body size


class _BodyTooLarge(Exception):
    pass


class RequestBodyLimitMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    @staticmethod
    def limit_for(path: str) -> int:
        settings = get_settings()
        if path.rstrip("/") == _UPLOAD_PATH:
            # multipart framing on top of the file itself
            return (max(1, int(settings.max_upload_mb)) + 1) * 1024 * 1024
        return max(1, int(settings.max_request_body_mb)) * 1024 * 1024

    async def __call__(self, scope: Scope, receive, send) -> None:
        if scope["type"] != "http" or scope.get("method") not in {"POST", "PUT", "PATCH"}:
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope.get("path") or "")
        detail = {"detail": f"Слишком большой запрос: максимум {limit // (1024 * 1024)} МБ."}
        declared = _header(scope, b"content-length")
        if declared.isdigit() and int(declared) > limit:
            await _send_json(send, 413, detail)
            return

        received = 0
        started = False

        async def _receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body") or b"")
                if received > limit:
                    raise _BodyTooLarge
            return message

        async def _send(message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, _receive, _send)
        except _BodyTooLarge:
            if not started:
                await _send_json(send, 413, detail)


# --------------------------------------------------------------------------- rate limit


class _Window:
    """Sliding-window counters keyed by (bucket, ip)."""

    def __init__(self) -> None:
        self.hits: dict[tuple[str, str], deque[float]] = {}
        self._last_sweep = 0.0

    def hit(self, key: tuple[str, str], limit: int, period: float, now: float) -> float:
        """Record a hit; return 0 when allowed, else seconds until a slot frees up."""
        dq = self.hits.setdefault(key, deque())
        while dq and now - dq[0] >= period:
            dq.popleft()
        if len(dq) >= limit:
            return max(1.0, period - (now - dq[0]))
        dq.append(now)
        self._sweep(now, period)
        return 0.0

    def _sweep(self, now: float, period: float) -> None:
        if now - self._last_sweep < 60:
            return
        self._last_sweep = now
        for key in [k for k, dq in self.hits.items() if not dq or now - dq[-1] >= period]:
            self.hits.pop(key, None)


class _AuthFailures:
    WINDOW = 600.0

    def __init__(self) -> None:
        self.bad: dict[str, dict[str, float]] = {}
        self.locked_until: dict[str, float] = {}

    def locked(self, ip: str, now: float) -> float:
        until = self.locked_until.get(ip, 0.0)
        if until <= now:
            self.locked_until.pop(ip, None)
            return 0.0
        return until - now

    def record(self, ip: str, token_hash: str, now: float, *, threshold: int, lockout: float) -> None:
        seen = self.bad.setdefault(ip, {})
        seen[token_hash] = now
        for h in [h for h, t in seen.items() if now - t >= self.WINDOW]:
            seen.pop(h, None)
        if len(seen) >= max(1, threshold):
            self.locked_until[ip] = now + lockout
            seen.clear()
            log.warning("auth_bruteforce_lockout", ip=ip, minutes=round(lockout / 60))


_window = _Window()
_failures = _AuthFailures()


def reset_rate_limits() -> None:
    _window.hits.clear()
    _failures.bad.clear()
    _failures.locked_until.clear()


def classify(method: str, path: str) -> str | None:
    if path == "/health" or not (path.startswith("/api/") or path.startswith("/mcp")):
        return None
    if path.startswith("/api/auth/google") or path.startswith("/api/oauth/"):
        return "auth"
    if method == "POST" and _INGEST_POST_RE.match(path):
        return "ingest"
    if method == "POST" and _HEAVY_POST_RE.match(path):
        return "heavy"
    return "api"


def _presented_token(scope: Scope) -> str:
    auth = _header(scope, b"authorization")
    if auth.lower().startswith("bearer "):
        return auth.split(" ", 1)[1].strip()
    qs = (scope.get("query_string") or b"").decode("latin-1")
    m = re.search(r"(?:^|&)token=([^&]+)", qs)
    return m.group(1) if m else ""


def _too_many(seconds: float, what: str) -> tuple[dict, list[tuple[bytes, bytes]]]:
    wait = int(math.ceil(seconds))
    return (
        {
            "detail": f"Слишком много запросов ({what}). Подождите {wait} с и повторите.",
            "retry_after": wait,
        },
        [(b"retry-after", str(wait).encode())],
    )


_BUCKET_LABELS = {
    "auth": "вход",
    "ingest": "добавление материалов",
    "heavy": "поиск и AI-операции",
    "api": "API",
}


class RateLimitMiddleware:
    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        method = scope.get("method") or "GET"
        path = scope.get("path") or ""
        bucket = classify(method, path)
        if not settings.rate_limit_enabled or bucket is None or method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        ip = client_ip(scope)
        now = time.monotonic()
        token = _presented_token(scope)

        locked = _failures.locked(ip, now)
        if locked and token and bucket != "auth":
            payload, headers = _too_many(locked, "неудачные попытки авторизации")
            await _send_json(send, 429, payload, headers)
            return

        limits = {
            "auth": settings.rate_limit_auth_per_min,
            "ingest": settings.rate_limit_ingest_per_min,
            "heavy": settings.rate_limit_heavy_per_min,
            "api": settings.rate_limit_api_per_min,
        }
        wait = _window.hit((bucket, ip), max(1, int(limits[bucket])), 60.0, now)
        if wait:
            log.info("rate_limited", bucket=bucket, ip=ip, path=path)
            payload, headers = _too_many(wait, _BUCKET_LABELS[bucket])
            await _send_json(send, 429, payload, headers)
            return

        status_holder: dict[str, int] = {}

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                status_holder["status"] = int(message.get("status") or 0)
            await send(message)

        await self.app(scope, receive, _send)

        if status_holder.get("status") == 401 and token:
            _failures.record(
                ip,
                hashlib.sha256(token.encode("utf-8", errors="ignore")).hexdigest(),
                time.monotonic(),
                threshold=int(settings.auth_fail_distinct_tokens),
                lockout=max(1, int(settings.auth_lockout_minutes)) * 60.0,
            )
