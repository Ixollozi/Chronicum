"""External MCP servers behind the Chronicum MCP endpoint ("one link for everything").

The owner lists upstream servers in a JSON config on the server; their API keys are referenced
as ``${VAR}`` and read from the server environment, so keys never reach a device or an AI app.
Agents see two tools instead of hundreds of foreign tool definitions (saves context tokens):

* ``external_tools(server="")`` - list servers, or the tools of one server with their schemas;
* ``call_external(server, tool, arguments)`` - run one upstream tool.

Only the Chronicum owner (or the admin token) may use them: the keys are the owner's.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT, get_settings
from app.logging_setup import get_logger

log = get_logger(__name__)

_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
TOOLS_CACHE_SEC = 600.0
LIST_TIMEOUT_SEC = 45.0
CALL_TIMEOUT_SEC = 120.0
_MAX_RESULT_CHARS = 60_000


class UpstreamError(RuntimeError):
    pass


@dataclass
class Upstream:
    name: str
    description: str = ""
    url: str | None = None
    headers: dict[str, str] = field(default_factory=dict)
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    problem: str | None = None  # why it is unavailable (missing key, bad config)

    @property
    def available(self) -> bool:
        return self.problem is None

    @property
    def kind(self) -> str:
        return "http" if self.url else "stdio"


def _expand(value: str, missing: list[str]) -> str:
    def sub(m: re.Match[str]) -> str:
        var, default = m.group(1), m.group(2)
        got = os.environ.get(var)
        if got:
            return got
        if default is not None:
            return default
        missing.append(var)
        return ""

    return _VAR_RE.sub(sub, value)


def _load_raw() -> list[dict[str, Any]]:
    s = get_settings()
    inline = (getattr(s, "mcp_upstreams", "") or "").strip()
    path_s = (getattr(s, "mcp_upstreams_file", "") or "").strip()
    text = inline
    if not text and path_s:
        path = Path(path_s)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        if path.is_file():
            text = path.read_text(encoding="utf-8")
    if not text:
        return []
    data = json.loads(text)
    if isinstance(data, dict):
        data = data.get("servers") or data.get("mcpServers") or []
        if isinstance(data, dict):  # {"name": {...}} shape
            data = [{"name": k, **v} for k, v in data.items() if isinstance(v, dict)]
    if not isinstance(data, list):
        raise ValueError("upstream config must be a list of servers")
    return [x for x in data if isinstance(x, dict)]


def load_upstreams() -> list[Upstream]:
    try:
        raw = _load_raw()
    except (OSError, ValueError) as exc:
        log.warning("mcp_upstreams_config_invalid", error=str(exc)[:200])
        return []
    out: list[Upstream] = []
    seen: set[str] = set()
    for item in raw:
        name = str(item.get("name") or "").strip().lower()
        if not _NAME_RE.fullmatch(name) or name in seen:
            log.warning("mcp_upstream_skipped", name=name[:40], reason="bad or duplicate name")
            continue
        seen.add(name)
        missing: list[str] = []
        up = Upstream(name=name, description=str(item.get("description") or "")[:300])
        if item.get("url"):
            up.url = _expand(str(item["url"]), missing)
            up.headers = {str(k): _expand(str(v), missing) for k, v in (item.get("headers") or {}).items()}
        elif item.get("command"):
            up.command = _expand(str(item["command"]), missing)
            up.args = [_expand(str(a), missing) for a in (item.get("args") or [])]
            up.env = {str(k): _expand(str(v), missing) for k, v in (item.get("env") or {}).items()}
        else:
            up.problem = "neither url nor command is set"
        if missing and up.problem is None:
            up.problem = "missing server env: " + ", ".join(sorted(set(missing)))
        out.append(up)
    return out


def get_upstream(name: str) -> Upstream:
    key = (name or "").strip().lower()
    for up in load_upstreams():
        if up.name == key:
            if not up.available:
                raise UpstreamError(f"server '{key}' is not available: {up.problem}")
            return up
    names = ", ".join(u.name for u in load_upstreams()) or "none configured"
    raise UpstreamError(f"unknown server '{key}'. Available: {names}")


def _client_target(up: Upstream) -> Any:
    """What `mcp.client.Client` connects to (tests replace this with an in-process server)."""
    if up.url:
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        return streamable_http_client(up.url, http_client=create_mcp_http_client(headers=up.headers or None))
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = {**os.environ, **up.env} if up.env else None
    return stdio_client(StdioServerParameters(command=up.command or "", args=up.args, env=env))


_tools_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def reset_cache() -> None:
    _tools_cache.clear()


async def list_tools(up: Upstream) -> list[dict[str, Any]]:
    hit = _tools_cache.get(up.name)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    from mcp.client import Client

    async def run() -> list[dict[str, Any]]:
        async with Client(_client_target(up)) as client:
            res = await client.list_tools()
            tools = list(res.tools)
            cursor = getattr(res, "next_cursor", None)
            while cursor:
                res = await client.list_tools(cursor=cursor)
                tools.extend(res.tools)
                cursor = getattr(res, "next_cursor", None)
        return [
            {"name": t.name, "description": (t.description or "")[:1500], "input_schema": t.input_schema}
            for t in tools
        ]

    try:
        tools = await asyncio.wait_for(run(), timeout=LIST_TIMEOUT_SEC)
    except asyncio.TimeoutError as exc:
        raise UpstreamError(f"server '{up.name}' did not answer in {int(LIST_TIMEOUT_SEC)} s") from exc
    except UpstreamError:
        raise
    except Exception as exc:
        raise UpstreamError(f"server '{up.name}' failed: {type(exc).__name__}: {str(exc)[:200]}") from exc
    _tools_cache[up.name] = (time.monotonic() + TOOLS_CACHE_SEC, tools)
    return tools


def _render_content(items: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    budget = _MAX_RESULT_CHARS
    for item in items:
        data = item.model_dump(by_alias=True, exclude_none=True) if hasattr(item, "model_dump") else dict(item)
        if data.get("type") == "text":
            text = str(data.get("text") or "")
            if len(text) > budget:
                text = text[:budget] + "\n…[truncated]"
            budget -= len(text)
            out.append({"type": "text", "text": text})
        elif data.get("type") in ("image", "audio"):
            out.append({"type": data["type"], "mimeType": data.get("mimeType"), "note": "binary content omitted"})
        else:
            out.append(data)
        if budget <= 0:
            break
    return out


async def call_tool(up: Upstream, tool: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
    from mcp.client import Client

    async def run() -> Any:
        async with Client(_client_target(up)) as client:
            return await client.call_tool(tool, arguments or {})

    try:
        res = await asyncio.wait_for(run(), timeout=CALL_TIMEOUT_SEC)
    except asyncio.TimeoutError as exc:
        raise UpstreamError(f"{up.name}.{tool} did not finish in {int(CALL_TIMEOUT_SEC)} s") from exc
    except Exception as exc:
        raise UpstreamError(f"{up.name}.{tool} failed: {type(exc).__name__}: {str(exc)[:300]}") from exc
    content = _render_content(list(res.content or []))
    if res.is_error:
        text = " ".join(c.get("text", "") for c in content if c.get("type") == "text")[:1000]
        raise UpstreamError(f"{up.name}.{tool} returned an error: {text or 'no details'}")
    payload: dict[str, Any] = {"server": up.name, "tool": tool, "content": content}
    if res.structured_content is not None:
        payload["structured"] = res.structured_content
    return payload


# --------------------------------------------------------------------------- access + MCP tools


async def _caller_may_use() -> bool:
    """Owner or admin token only: upstream keys belong to the Chronicum owner."""
    from fastapi import HTTPException

    from app.api.deps import require_auth
    from app.db import SessionLocal

    try:
        from chronicum_mcp.request_token import get_request_bearer
    except ImportError:  # pragma: no cover
        return False
    token = (get_request_bearer() or "").strip()
    if not token:
        return False
    async with SessionLocal() as session:
        try:
            auth = await require_auth(authorization=f"Bearer {token}", token=None, session=session)
        except HTTPException:
            return False
    return bool(auth.is_admin or auth.is_owner)


def _servers_overview() -> list[dict[str, Any]]:
    return [
        {"name": u.name, "description": u.description, "available": u.available, **({"problem": u.problem} if u.problem else {})}
        for u in load_upstreams()
    ]


def register_upstream_tools(mcp: Any) -> None:
    """Add external_tools / call_external to the Chronicum MCP server (HTTP mount only)."""
    try:
        from mcp.types import ToolAnnotations

        read_only = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
        open_world = ToolAnnotations(readOnlyHint=False, openWorldHint=True)
    except ImportError:  # pragma: no cover
        read_only = open_world = None

    # mcp 2.3+ shows the model only ToolError texts; others become "Error executing tool"
    from mcp.server.mcpserver.exceptions import ToolError

    @mcp.tool(annotations=read_only)
    async def external_tools(server: str = "") -> Any:
        """Other MCP servers reachable through Chronicum (docs, design refs, UI kits…), keys stay on the server.
        No server: list servers. With server: its tools and their input schemas. Then use call_external."""
        if not await _caller_may_use():
            raise ToolError("External MCP servers are available to the Chronicum owner only")
        if not server.strip():
            return {"servers": _servers_overview()}
        try:
            up = get_upstream(server)
            return {"server": up.name, "tools": await list_tools(up)}
        except UpstreamError as exc:
            raise ToolError(str(exc)) from exc

    @mcp.tool(annotations=open_world)
    async def call_external(server: str, tool: str, arguments: dict[str, Any] | None = None) -> Any:
        """Run one tool of an external MCP server (see external_tools for names and argument schemas)."""
        if not await _caller_may_use():
            raise ToolError("External MCP servers are available to the Chronicum owner only")
        try:
            up = get_upstream(server)
            result = await call_tool(up, tool.strip(), arguments)
        except UpstreamError as exc:
            log.info("mcp_upstream_call_failed", server=server[:40], tool=tool[:80], error=str(exc)[:200])
            raise ToolError(str(exc)) from exc
        log.info("mcp_upstream_call", server=up.name, tool=tool[:80])
        return result
