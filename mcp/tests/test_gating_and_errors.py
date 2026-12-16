from __future__ import annotations

import json

import httpx
import pytest

from chronicum_mcp.client import ChronicumApiError, ChronicumClient, _error_detail
from chronicum_mcp.format import project_material
from chronicum_mcp.http_auth import _looks_like_user_credential
from chronicum_mcp.tools import INSTRUCTIONS, READ_ONLY, WRITE_OPEN, create_mcp

SAFE = {
    "id": "m1", "title": "T", "trust_level": "mcp_safe", "summary": "s", "main_idea": "m",
    "digest": "d", "detailed_explanation": "explain", "tools": ["x"], "links": ["https://a"],
    "key_moments": [], "code_blocks": [], "source_url": "https://src",
}


def test_teach_pack_is_returned_for_mcp_safe():
    out = project_material(SAFE, "teach")
    assert out["detailed_explanation"] == "explain"
    assert "teach_blocked" not in out


@pytest.mark.parametrize("trust", ["review", "weak", None])
def test_teach_body_is_withheld_when_not_mcp_safe(trust):
    detail = {**SAFE, "trust_level": trust}
    out = project_material(detail, "teach")
    for key in ("digest", "detailed_explanation", "tools", "links", "key_moments", "code_blocks"):
        assert key not in out, key
    assert out["teach_blocked"] is True
    assert "not verified" in out["warning"]


def test_card_and_full_carry_trust_warning_when_not_safe():
    detail = {**SAFE, "trust_level": "review"}
    assert "trust_warning" in project_material(detail, "card")
    assert "trust_warning" in project_material(detail, "full")
    assert "trust_warning" not in project_material(SAFE, "card")


def test_structured_409_candidates_stay_json():
    class Resp:
        status_code = 409
        reason_phrase = "Conflict"
        text = ""
        content = b"x"

        def json(self):
            return {"detail": {"error": "possible_duplicate", "candidates": [{"id": "c1", "name": "Анна"}]}}

    detail = _error_detail(Resp())  # type: ignore[arg-type]
    parsed = json.loads(detail)
    assert parsed["error"] == "possible_duplicate"
    assert parsed["candidates"][0]["name"] == "Анна"


def test_plain_string_detail_is_unchanged():
    class Resp:
        reason_phrase = "x"
        text = ""

        def json(self):
            return {"detail": "not found"}

    assert _error_detail(Resp()) == "not found"  # type: ignore[arg-type]


def test_api_error_keeps_status():
    err = ChronicumApiError(404, "nope")
    assert err.status_code == 404 and "404" in str(err)


@pytest.mark.parametrize("token", [
    "chr_" + "A" * 43,
    "eyJhbGciOiJIUzI1NiJ9." + "a" * 30 + "." + "b" * 30,
])
def test_gateway_accepts_issued_formats(token):
    assert _looks_like_user_credential(token)


@pytest.mark.parametrize("token", [
    "chr_USER_A_TOKEN_0000000",  # too short to be issued
    "chr_" + "A" * 43 + " ",     # trailing junk
    "random-string-without-dots",
    "a.b.c",
    "",
])
def test_gateway_rejects_other_shapes(token):
    assert not _looks_like_user_credential(token)


def test_instructions_point_to_ide_tab():
    assert "Settings → IDE" in INSTRUCTIONS
    assert "Settings → Account" not in INSTRUCTIONS
    # One-link connect and the shared skills/rules workflow are explained to the agent.
    assert "OAuth" in INSTRUCTIONS and "get_rules" in INSTRUCTIONS and "save_skill" in INSTRUCTIONS


def test_skill_tools_are_annotated():
    import asyncio

    tools = {t.name: t for t in asyncio.run(create_mcp().list_tools())}
    for name in ("get_rules", "list_skills", "get_skill"):
        assert tools[name].annotations.read_only_hint is True, name
    save = tools["save_skill"].annotations
    assert save.read_only_hint is False and save.idempotent_hint is True


def test_writes_and_reads_are_annotated_correctly():
    mcp = create_mcp()
    import asyncio

    tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
    for name in ("explain_material", "retry_material", "add_note", "add_url"):
        ann = tools[name].annotations
        assert ann is not None and ann.read_only_hint is False and ann.open_world_hint is True, name
    for name in ("search", "get_material", "list_clients"):
        assert tools[name].annotations.read_only_hint is True, name
    assert READ_ONLY is not None and WRITE_OPEN is not None


def test_client_pool_reuses_connection_within_loop(monkeypatch):
    import asyncio

    async def run():
        a = ChronicumClient(base_url="http://127.0.0.1:9", token="chr_" + "B" * 43)
        b = ChronicumClient(base_url="http://127.0.0.1:9", token="chr_" + "B" * 43)
        assert a._client is b._client
        other = ChronicumClient(base_url="http://127.0.0.1:9", token="chr_" + "C" * 43)
        assert other._client is not a._client

    asyncio.run(run())
