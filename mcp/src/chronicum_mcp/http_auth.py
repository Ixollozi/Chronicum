from __future__ import annotations

import hmac
import json
import re
from collections.abc import Awaitable, Callable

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
        token_validator: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self.app = app
        # When mounted inside the Chronicum API: check the token value too (revoked / unknown
        # tokens get 401 here, so OAuth clients re-authorize instead of failing every tool call).
        self._token_validator = token_validator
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

    @staticmethod
    def _resource_metadata_url(headers: dict[str, str], scope) -> str:
        """RFC 9728 pointer for OAuth discovery, built from the origin the client used."""
        proto = (headers.get("x-forwarded-proto") or scope.get("scheme") or "http").split(",")[0].strip()
        host = (headers.get("x-forwarded-host") or "").split(",")[0].strip() or headers.get("host", "")
        if proto not in ("http", "https") or not host or any(c in host for c in ' "\\\r\n'):
            return ""
        return f"{proto}://{host}/.well-known/oauth-protected-resource/mcp"

    async def _unauthorized(self, send, headers: dict[str, str], scope, description: str) -> None:
        meta = self._resource_metadata_url(headers, scope)
        challenge = 'Bearer error="invalid_token"'
        if meta:
            challenge += f', resource_metadata="{meta}"'
        await self._send_json(
            send,
            401,
            {"error": "invalid_token", "error_description": description},
            extra_headers=[(b"www-authenticate", challenge.encode("latin1"))],
        )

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

        if not provided:
            await self._unauthorized(send, headers, scope, "Bearer token required")
            return
        is_admin = hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))
        if not is_admin and not _looks_like_user_credential(provided):
            await self._unauthorized(send, headers, scope, "Bearer token required")
            return
        if not is_admin and self._token_validator is not None:
            try:
                valid = await self._token_validator(provided)
            except Exception:
                valid = True  # validator outage: fall back to the API's own per-call check
            if not valid:
                await self._unauthorized(send, headers, scope, "Token is invalid or revoked")
                return

        tok = set_request_bearer(provided or expected)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_request_bearer(tok)
