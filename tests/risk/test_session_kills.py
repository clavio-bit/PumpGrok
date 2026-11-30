"""Append-only session kills. A listed mint cannot be downgraded from KILL."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pumpgrok.risk.session_kills import (
    SessionKillFileError,
    append_session_kill,
    read_session_kills,
)
from pumpgrok.tools.safety.score_report import _apply_session_kill


def test_append_keeps_earlier_lines_and_the_first_reason(tmp_path: Path) -> None:
    path = tmp_path / "kills.jsonl"
    append_session_kill(path, "MintA", "session rug")
    append_session_kill(path, "MintA", "later note")
    append_session_kill(path, "MintB", "other")
    assert read_session_kills(path) == {"MintA": "session rug", "MintB": "other"}
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0])["reason"] == "session rug"


def test_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_session_kills(tmp_path / "absent.jsonl") == {}


def test_malformed_line_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text('{"mint": "MintA", "reason": "ok"}\nnot-json\n', encoding="utf-8")
    with pytest.raises(SessionKillFileError):
        read_session_kills(path)


def test_session_kill_forces_kill_and_does_not_downgrade(tmp_path: Path) -> None:
    path = tmp_path / "kills.jsonl"
    append_session_kill(path, "MintA", "session rug")
    assert _apply_session_kill("CONDITIONAL", "MintA", str(path)) == "KILL"
    assert _apply_session_kill("CLEAR", "MintA", str(path)) == "KILL"
    assert _apply_session_kill("KILL", "MintA", str(path)) == "KILL"
    assert _apply_session_kill("CONDITIONAL", "MintB", str(path)) == "CONDITIONAL"


def test_unreadable_registry_is_kill(tmp_path: Path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("{}\n", encoding="utf-8")
    assert _apply_session_kill("CLEAR", "MintA", str(path)) == "KILL"
