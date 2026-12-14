from datetime import datetime, timezone

from app.services.sync import _next_cursor_point, parse_cursor


def _t(minute: int) -> datetime:
    return datetime(2026, 12, 14, 12, minute, tzinfo=timezone.utc)


def test_truncated_materials_do_not_let_tombstones_skip_rows():
    # Materials list hit the limit and stops at minute 5.
    # Tombstones list is not truncated and reaches minute 9.
    # Cursor must stop at minute 5, otherwise materials at minutes 6-8 are lost.
    mats = [(_t(1), "a"), (_t(5), "b")]
    tombs = [(_t(3), "x"), (_t(9), "y")]
    cursor = _next_cursor_point([(mats, True), ([], False), (tombs, False)])
    dt, entity_id = parse_cursor(cursor)
    assert dt == _t(5)
    assert entity_id == "b"


def test_no_truncation_advances_to_latest_point():
    mats = [(_t(1), "a")]
    tombs = [(_t(9), "y")]
    cursor = _next_cursor_point([(mats, False), ([], False), (tombs, False)])
    dt, entity_id = parse_cursor(cursor)
    assert dt == _t(9)
    assert entity_id == "y"


def test_empty_returns_none():
    assert _next_cursor_point([([], False), ([], False), ([], False)]) is None
