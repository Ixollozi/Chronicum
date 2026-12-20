from __future__ import annotations

from typing import Any, Literal, NoReturn

from chronicum_mcp.client import ChronicumApiError, ChronicumClient
from chronicum_mcp.format import list_card, project_material, search_payload, taxonomy_payload

INSTRUCTIONS = (
    "Chronicum is the user's unified knowledge base + living client memory. "
    "Chronicum is an additional knowledge source, not a replacement for the user's local rules. "
    "The user's local rules and project instructions (CLAUDE.md, ~/.claude/rules, repo docs) take priority: "
    "if Chronicum conflicts with them, follow the local rules and tell the user about the conflict. "
    "Search here when the question is about the user's saved knowledge; if nothing relevant is found, say so instead of guessing. "
    "AUTH: connect with the URL alone and sign in when the client asks (OAuth), "
    "or put a Personal API Token from Settings → IDE into the Bearer header (CHRONICUM_TOKEN for local stdio). "
    "SKILLS AND RULES live in Chronicum and are the same on every device and AI app. "
    "At the start of a task call get_rules once and follow those rules (local rules still win on conflict). "
    "Use list_skills / get_skill to find and read a skill before doing work it covers. "
    "Whenever you create or change a skill or rule, save the full new text with save_skill "
    "(pass base_hash from get_skill so a parallel edit is not overwritten; on a conflict, merge and save again). "
    "Use search for questions, list_materials/get_material for a specific card. "
    "get_material level=summary for citations, card for structured takeaways, "
    "teach for lesson pack (digest+explanation+tools+links, no raw_text), "
    "full only when you need raw_text. "
    "TRUST: teach or explain only when trust_level is mcp_safe. "
    "If trust_level is review or weak, warn the user and do not invent missing links/tools. "
    "FACTS: before you rely on a card's facts, read fact_check and fact_check_note. Only verified means the facts "
    "were confirmed by web search (on the date in the note). For conflict, self_conflict, disputed, partly_verified, "
    "unchecked or no_conflicts_found check the facts with the user or a source and say so. "
    "Put notes into the base with add_note or add_url; skills and rules go through save_skill. "
    "For people/correspondence use list_clients, resolve_client, create_client, update_client, "
    "append_client_message, refresh_client_summary, get_client_context "
    "(summary + last messages — never dump the whole chat). "
    "If a client lookup is ambiguous, ask the user which person — never guess. "
    "If summary_stale is true, say so and offer refresh_client_summary."
)


try:
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    ToolAnnotations = None

READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False) if ToolAnnotations else None
# Writes that cost quota or fetch external content: not read-only, open world, nothing destroyed.
WRITE_OPEN = (
    ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)
    if ToolAnnotations else None
)
# Writes into the user's own cloud copy (skills/rules): an update replaces the previous text.
WRITE_CLOUD = (
    ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True, openWorldHint=False)
    if ToolAnnotations else None
)


def _error_message(exc: Exception) -> str:
    if isinstance(exc, ChronicumApiError):
        return f"Chronicum API {exc.status_code}: {exc.detail}"
    return str(exc)


def _fail(exc: Exception) -> NoReturn:
    """Raise so MCP reports a tool error (isError=true) instead of a successful text payload.

    ToolError, not RuntimeError: mcp 2.3+ hides the text of any other exception from the model.
    """
    from mcp.server.mcpserver.exceptions import ToolError

    raise ToolError(_error_message(exc)) from exc


def create_mcp():
    from mcp.server import MCPServer
    from mcp.types import Icon

    from chronicum_mcp.brand_icon import ICON_SRC

    # serverInfo: name/title/icon come from Chronicum itself, not from the client's defaults.
    icon = Icon(src=ICON_SRC, mime_type="image/png", sizes=["192x192"])
    mcp = MCPServer(
        "chronicum",
        title="Chronicum",
        instructions=INSTRUCTIONS,
        icons=[icon],
    )

    @mcp.tool(annotations=READ_ONLY)
    async def health() -> Any:
        """Check whether the Chronicum API is up (mode, ai_ready)."""
        try:
            async with ChronicumClient() as client:
                return (await client.health())
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def search(query: str) -> Any:
        """Ask the knowledge base. Returns an answer plus source cards (id, title, score, summary)."""
        try:
            async with ChronicumClient() as client:
                data = await client.search(query)
            return (search_payload(data))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def list_materials(
        q: str | None = None,
        category: str | None = None,
        tag: str | None = None,
        status: str | None = None,
        limit: int = 10,
        offset: int = 0,
    ) -> Any:
        """List materials. Filters: q, category, tag, status (queued|processing|done|failed|…). Default limit 10, max 30."""
        try:
            limit = max(1, min(int(limit), 30))
            offset = max(0, int(offset))
            async with ChronicumClient() as client:
                data = await client.list_materials(
                    q=q, category=category, tag=tag, status=status, limit=limit, offset=offset
                )
            items = [list_card(x) for x in data.get("items") or []]
            return ({"total": data.get("total", len(items)), "items": items})
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def get_material(
        material_id: str,
        level: Literal["summary", "card", "teach", "full"] = "card",
    ) -> Any:
        """Fetch one material. summary|card|teach (lesson pack)|full (includes raw_text). Prefer teach when trust_level=mcp_safe."""
        try:
            async with ChronicumClient() as client:
                detail = await client.get_material(material_id)
            return (project_material(detail, level))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=WRITE_OPEN)
    async def explain_material(material_id: str) -> Any:
        """Generate/refresh the teacher explanation for a material (POST /explain). Use for review cards on demand."""
        try:
            async with ChronicumClient() as client:
                detail = await client.explain_material(material_id)
            return (project_material(detail, "teach"))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def list_taxonomy(status: str = "all", q: str = "", limit: int = 80) -> Any:
        """List categories and tags so you reuse existing names. Approved tags come first.
        status: all (default) | approved | pending. q: case-insensitive name substring. limit: max 200."""
        try:
            async with ChronicumClient() as client:
                categories = await client.list_categories()
                tags = await client.list_tags()
            return (taxonomy_payload(
                categories, tags,
                status=None if status in ("", "all") else status,
                q=q or None,
                limit=limit,
            ))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def get_rules() -> Any:
        """The user's rules for AI agents (all of them, one text). Read once at the start of a task and follow them."""
        try:
            async with ChronicumClient() as client:
                return await client.rules_bundle()
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def list_skills(kind: Literal["skill", "rule", "all"] = "skill") -> Any:
        """List the user's skills (or rules): name, description, version, content_hash. Read one with get_skill."""
        try:
            async with ChronicumClient() as client:
                data = await client.list_agent_docs(None if kind == "all" else kind)
            return {"items": data.get("items") or []}
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def get_skill(name: str, kind: Literal["skill", "rule"] = "skill") -> Any:
        """Full text of one skill (SKILL.md in content, extra files in files) or rule. Keep content_hash for save_skill."""
        try:
            async with ChronicumClient() as client:
                return await client.get_agent_doc(kind, name)
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=WRITE_CLOUD)
    async def save_skill(
        name: str,
        content: str,
        kind: Literal["skill", "rule"] = "skill",
        files: dict[str, str] | None = None,
        base_hash: str = "",
        source: str = "",
    ) -> Any:
        """Create or update a skill or rule in the cloud so every device and AI app gets it.
        content: the whole SKILL.md (skill) or rule markdown. files: other text files of a skill {relative_path: text}.
        base_hash: content_hash you read with get_skill (empty for a new one); a 409 means it changed meanwhile —
        merge with the returned current copy and save again. source: who saves, e.g. "Claude Code on <PC>"."""
        try:
            async with ChronicumClient() as client:
                return await client.save_agent_doc(
                    kind, name, content, files=files, base_hash=base_hash or None, source=source or None
                )
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=WRITE_OPEN)
    async def add_note(text: str) -> Any:
        """Save a note/rule/skill into Chronicum. Returns {id, status, message}; poll get_material when status is done."""
        try:
            async with ChronicumClient() as client:
                return (await client.add_note(text))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=WRITE_OPEN)
    async def retry_material(material_id: str) -> Any:
        """Re-queue a material whose processing failed (status=failed). Spends processing quota; use only for failed cards."""
        try:
            async with ChronicumClient() as client:
                return await client.retry_material(material_id)
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=WRITE_OPEN)
    async def add_url(url: str) -> Any:
        """Enqueue a URL (article/video) for processing. Returns {id, status, message}."""
        try:
            async with ChronicumClient() as client:
                return (await client.add_url(url))
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def list_clients(q: str = "", limit: int = 30) -> Any:
        """List living client cards (people memory). Optional name/alias filter q. limit: 1..100."""
        try:
            limit = max(1, min(int(limit), 100))
            async with ChronicumClient() as client:
                return (await client.list_clients(q=q or None, limit=limit))
        except Exception as exc:
            _fail(exc)

    @mcp.tool()
    async def create_client(display_name: str, context_line: str = "", force: bool = False) -> Any:
        """Create a client card. Returns 409-style error with candidates on possible duplicate unless force."""
        try:
            async with ChronicumClient() as client:
                return (
                    await client.create_client(
                        display_name, context_line=context_line or None, force=force
                    )
                )
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def resolve_client(q: str) -> Any:
        """Resolve a person by name/alias/contact/id. Ambiguous returns candidates — ask the user."""
        try:
            async with ChronicumClient() as client:
                return (await client.resolve_client(q))
        except Exception as exc:
            _fail(exc)

    @mcp.tool()
    async def update_client(
        client_id: str,
        display_name: str = "",
        aliases: str = "",
        context_line: str = "",
        canon_facts: str = "",
    ) -> Any:
        """Patch a client card. aliases is comma-separated."""
        fields: dict = {}
        if display_name:
            fields["display_name"] = display_name
        if aliases:
            fields["aliases"] = [a.strip() for a in aliases.split(",") if a.strip()]
        if context_line:
            fields["context_line"] = context_line
        if canon_facts:
            fields["canon_facts"] = canon_facts
        try:
            async with ChronicumClient() as client:
                return (await client.update_client(client_id, **fields))
        except Exception as exc:
            _fail(exc)

    @mcp.tool()
    async def refresh_client_summary(client_id: str) -> Any:
        """Rebuild the living summary for a client (pass UUID)."""
        try:
            async with ChronicumClient() as client:
                return (await client.refresh_client_summary(client_id))
        except Exception as exc:
            _fail(exc)

    @mcp.tool()
    async def append_client_message(client_id: str, text: str, refresh_summary: bool = False) -> Any:
        """Append a message to a client thread. Pass client UUID from list_clients."""
        try:
            async with ChronicumClient() as client:
                return (
                    await client.append_client_message(
                        client_id, text, refresh_summary=refresh_summary
                    )
                )
        except Exception as exc:
            _fail(exc)

    @mcp.tool(annotations=READ_ONLY)
    async def get_client_context(query_or_id: str, n: int = 20, search: str = "") -> Any:
        """Agent pack for a person: summary + last N messages (+ optional search hits). Use name, alias, or id. n: 1..50."""
        try:
            n = max(1, min(int(n), 50))
            async with ChronicumClient() as client:
                return (
                    await client.get_client_context(
                        query_or_id, n=n, search=search or None
                    )
                )
        except Exception as exc:
            _fail(exc)

    return mcp
