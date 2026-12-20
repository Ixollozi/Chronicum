import pytest

from chronicum_mcp.tools import create_mcp

EXPECTED = {
    "health",
    "search",
    "list_materials",
    "get_material",
    "list_taxonomy",
    "add_note",
    "add_url",
    "list_clients",
    "append_client_message",
    "get_client_context",
}


@pytest.mark.asyncio
async def test_create_mcp_registers_v1_tools():
    mcp = create_mcp()
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert EXPECTED <= names


def test_instructions_defer_to_local_rules_and_forbid_guessing():
    from chronicum_mcp.tools import INSTRUCTIONS

    assert "local rules" in INSTRUCTIONS
    assert "take priority" in INSTRUCTIONS
    assert "Do not look for project-local rules" not in INSTRUCTIONS
    assert "instead of guessing" in INSTRUCTIONS


def test_tool_errors_are_raised_not_returned_as_payload():
    from mcp.server.mcpserver.exceptions import ToolError

    from chronicum_mcp.client import ChronicumApiError
    from chronicum_mcp.tools import _error_message, _fail

    exc = ChronicumApiError(404, "not found")
    assert _error_message(exc) == "Chronicum API 404: not found"
    with pytest.raises(ToolError, match="Chronicum API 404: not found"):
        _fail(exc)


@pytest.mark.asyncio
async def test_model_sees_why_a_tool_failed():
    from mcp import Client
    from mcp.server import MCPServer

    from chronicum_mcp.client import ChronicumApiError
    from chronicum_mcp.tools import _fail

    server = MCPServer("t")

    @server.tool()
    def broken() -> str:
        _fail(ChronicumApiError(404, "card not found"))

    async with Client(server) as client:
        res = await client.call_tool("broken", {})
    assert res.is_error and "card not found" in res.content[0].text


@pytest.mark.asyncio
async def test_read_tools_are_marked_read_only_and_writers_are_not():
    mcp = create_mcp()
    tools = {t.name: t for t in await mcp.list_tools()}
    read_only = {"health", "search", "list_materials", "get_material", "list_taxonomy",
                 "list_clients", "resolve_client", "get_client_context"}
    writers = {"add_note", "add_url", "create_client", "update_client",
               "append_client_message", "refresh_client_summary", "explain_material"}
    for name in read_only:
        ann = tools[name].annotations
        assert ann is not None and ann.read_only_hint is True, name
    for name in writers:
        ann = tools[name].annotations
        assert ann is None or not ann.read_only_hint, name


@pytest.mark.asyncio
async def test_retry_material_is_a_write_tool():
    mcp = create_mcp()
    tools = {t.name: t for t in await mcp.list_tools()}
    assert "retry_material" in tools
    ann = tools["retry_material"].annotations
    assert ann is None or not ann.read_only_hint
