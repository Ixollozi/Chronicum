from __future__ import annotations

import hmac
import json
import re
from collections.abc import Callable

from chronicum_mcp.config import DEFAULT_DEV_TOKEN, OPEN_TOKENS
from chronicum_mcp.request_token import reset_request_bearer, set_request_bearer

# Personal API tokens are "chr_" + secrets.token_urlsafe(32) (43 url-safe chars).
_PAT_RE = re.compile(r"^chr_[A-Za-z0-9_\-]{32,}$")
# Session JWTs: three base64url segments.
_JWT_RE = re.compile(r"^[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+$")


def _looks_like_user_credential(token: str) -> bool:
    """Accept only the formats Chronicum issues: personal API tokens or session JWTs.

    The gateway checks the shape, the backend checks the value and the owner. Anything
    else is rejected here with 401, without a backend round-trip.
    """
    if _PAT_RE.fullmatch(token):
        return True
    return len(token) >= 40 and bool(_JWT_RE.fullmatch(token))


class BearerAuthMiddleware:
    """Require Authorization: Bearer <token> on HTTP MCP when a real token is set or hardened.

    Accepts:
    - exact constant-time match to configured CHRONICUM_TOKEN / WEB_API_TOKEN (admin/dev)
    - Chronicum personal API tokens (chr_...) or JWTs — forwarded and validated by the API
    """

    def __init__(
        self,
        app,
        token: str = "",
        *,
        allow_placeholder_secrets: bool = True,
        token_provider: Callable[[], tuple[str, bool]] | None = None,
    ) -> None:
        self.app = app
        self.token = (token or "").strip()
        self.allow_placeholder_secrets = allow_placeholder_secrets
        self._token_provider = token_provider
        self.required = (self.token not in OPEN_TOKENS) or (not self.allow_placeholder_secrets)

    def _resolve_policy(self) -> tuple[str, bool]:
        if self._token_provider is not None:
            tok, allow_placeholders = self._token_provider()
            return (tok or "").strip(), bool(allow_placeholders)
        return self.token, self.allow_placeholder_secrets

    @staticmethod
    async def _send_json(send, status: int, payload: dict, extra_headers: list[tuple[bytes, bytes]] | None = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        method = scope.get("method", "GET")
        if method == "OPTIONS":
            await self.app(scope, receive, send)
            return

        expected, allow_placeholders = self._resolve_policy()

        headers = {k.decode("latin1").lower(): v.decode("latin1") for k, v in scope.get("headers") or []}
        auth = headers.get("authorization", "").strip()
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth.split(" ", 1)[1].strip()

        if expected in OPEN_TOKENS:
            if allow_placeholders:
                tok = set_request_bearer(provided or expected)
                try:
                    await self.app(scope, receive, send)
                finally:
                    reset_request_bearer(tok)
                return
            await self._send_json(
                send,
                503,
                {"error": "server_misconfigured", "error_description": "WEB_API_TOKEN is not configured"},
            )
            return

        if expected == DEFAULT_DEV_TOKEN and not allow_placeholders:
            await self._send_json(
                send,
                503,
                {"error": "server_misconfigured", "error_description": "WEB_API_TOKEN is still set to an insecure default"},
            )
            return

        ok = bool(provided) and (
            hmac.compare_digest(provided, expected) or _looks_like_user_credential(provided)
        )
        if not ok:
            await self._send_json(
                send,
                401,
                {"error": "invalid_token", "error_description": "Bearer token required"},
                extra_headers=[(b"www-authenticate", b'Bearer error="invalid_token"')],
            )
            return

        tok = set_request_bearer(provided or expected)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_request_bearer(tok)
