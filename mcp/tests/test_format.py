from __future__ import annotations

from chronicum_mcp.format import list_card, project_material, search_payload, taxonomy_payload


def test_list_card_clips_summary():
    card = list_card(
        {
            "id": "abc",
            "title": "Note",
            "usefulness_score": 8,
            "processing_status": "done",
            "category": "AI",
            "tags": ["llm"],
            "source_type": "note",
            "created_at": "2026-11-27T12:52:17",
            "summary": "x" * 400,
        }
    )
    assert card["id"] == "abc"
    assert card["score"] == 8
    assert card["created_at"] == "2026-11-27T12:52:17"
    assert card["summary"].endswith("…")
    assert len(card["summary"]) <= 280


def test_search_payload():
    out = search_payload(
        {
            "answer": "Use FastMCP.",
            "sources": [{"id": "1", "title": "MCP", "usefulness_score": 7, "processing_status": "done", "summary": "hi"}],
        }
    )
    assert out["answer"] == "Use FastMCP."
    assert out["sources"][0]["id"] == "1"


def test_project_material_levels():
    detail = {
        "id": "m1",
        "title": "Card",
        "source_type": "note",
        "source_url": None,
        "summary": "short",
        "main_idea": "idea",
        "category": "AI",
        "tags": ["mcp"],
        "usefulness_score": 9,
        "processing_status": "done",
        "processing_stage": "full",
        "created_at": "2026-11-27T12:52:17",
        "digest": "• a",
        "practical_takeaways": ["do x"],
        "raw_text": "SECRET RAW",
        "usage_tokens_in": 12,
    }
    summary = project_material(detail, "summary")
    assert summary["created_at"] == "2026-11-27T12:52:17"
    assert "digest" not in summary
    assert "raw_text" not in summary

    card = project_material(detail, "card")
    assert card["created_at"] == "2026-11-27T12:52:17"
    assert card["digest"] == "• a"
    assert "raw_text" not in card

    teach = project_material(detail, "teach")
    assert teach["created_at"] == "2026-11-27T12:52:17"
    assert "raw_text" not in teach

    full = project_material(detail, "full")
    assert full["created_at"] == "2026-11-27T12:52:17"
    assert full["raw_text"] == "SECRET RAW"
    assert "usage_tokens_in" not in full


def test_project_material_rejects_bad_level():
    try:
        project_material({"id": "x"}, "nope")
        assert False, "expected ValueError"
    except ValueError:
        pass


def test_taxonomy_truncates_tags():
    tags = [{"id": i, "name": f"t{i}", "status": "approved"} for i in range(250)]
    payload = taxonomy_payload([{"id": 1, "name": "AI"}], tags)
    assert len(payload["tags"]) == 80  # default limit
    assert payload["tags_truncated"] is True
    capped = taxonomy_payload([{"id": 1, "name": "AI"}], tags, limit=999)
    assert len(capped["tags"]) == 200  # hard max


def test_search_payload_caps_sources_and_reports_total():
    sources = [{"id": f"m{i}", "title": f"T{i}", "summary": "s"} for i in range(9)]
    out = search_payload({"answer": "a", "sources": sources})
    assert len(out["sources"]) == 5
    assert out["sources_total"] == 9


def test_list_card_exposes_trust_level():
    card = list_card({"id": "x", "trust_level": "review", "summary": "s"})
    assert card["trust_level"] == "review"


def test_taxonomy_returns_all_tags_approved_first_and_filters_by_name():
    tags = [
        {"id": 2, "name": "AI agents", "status": "pending"},
        {"id": 1, "name": "AI", "status": "approved"},
        {"id": 3, "name": "Claude", "status": "approved"},
    ]
    default = taxonomy_payload([], tags)
    assert [t["name"] for t in default["tags"]] == ["AI", "Claude", "AI agents"]
    assert default["tags_total"] == 3

    approved = taxonomy_payload([], tags, status="approved")
    assert [t["name"] for t in approved["tags"]] == ["AI", "Claude"]

    by_name = taxonomy_payload([], tags, q="ai")
    assert [t["name"] for t in by_name["tags"]] == ["AI", "AI agents"]


def test_taxonomy_caps_output_and_reports_truncation():
    tags = [{"id": i, "name": f"t{i:03d}", "status": "pending"} for i in range(120)]
    out = taxonomy_payload([], tags, limit=50)
    assert len(out["tags"]) == 50
    assert out["tags_total"] == 120
    assert out["tags_truncated"] is True
