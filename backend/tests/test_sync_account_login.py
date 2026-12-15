"""Saved server sign-in on a device: the sync uses its token; an expired one is dropped."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import app.services.sync as sync_mod


@pytest.fixture
def storage(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(sync_mod, "resolve_storage_root", lambda *a, **k: tmp_path)
    monkeypatch.setattr(sync_mod, "ensure_storage", lambda *a, **k: None)
    return tmp_path


def test_save_and_load_session_roundtrip(storage: Path):
    assert sync_mod.load_remote_session() is None
    sync_mod.save_remote_session("https://chronicum.example/", "sess-token", "sam", user_id="uid-1")
    assert sync_mod.load_remote_session() == {
        "server": "https://chronicum.example",
        "token": "sess-token",
        "username": "sam",
        "user_id": "uid-1",
    }
    assert sync_mod.session_user_id() == "uid-1"
    assert json.loads((storage / ".sync_session.json").read_text(encoding="utf-8"))["token"] == "sess-token"


def test_session_token_overrides_admin_token_in_headers(storage: Path):
    sync_mod.save_remote_session("https://chronicum.example", "user-token", "sam")
    assert sync_mod._remote_headers()["Authorization"] == "Bearer user-token"
    assert sync_mod._remote_base() == "https://chronicum.example"
    assert sync_mod.remote_configured() is True


def test_clear_session_removes_file(storage: Path):
    sync_mod.save_remote_session("https://chronicum.example", "t", "sam")
    sync_mod.clear_remote_session()
    assert sync_mod.load_remote_session() is None
    sync_mod.clear_remote_session()  # idempotent


def test_corrupt_session_file_is_ignored(storage: Path):
    (storage / ".sync_session.json").write_text("{not json", encoding="utf-8")
    assert sync_mod.load_remote_session() is None


def test_expired_server_session_is_dropped_only_on_401(storage: Path):
    sync_mod.save_remote_session("https://chronicum.example", "t", "sam", user_id="u")
    sync_mod._drop_expired_session(500)
    assert sync_mod.load_remote_session() is not None
    sync_mod._drop_expired_session(401)
    assert sync_mod.load_remote_session() is None
