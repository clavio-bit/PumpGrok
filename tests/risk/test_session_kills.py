"""Append-only session kills. A listed mint cannot be downgraded from KILL."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from pumpgrok.risk.session_kills import (
    SessionKillFileError,
    append_session_kill,
    read_session_kills,
    repo_root,
    session_kill_path,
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


def test_missing_file_kills_every_mint(tmp_path: Path) -> None:
    missing = tmp_path / "absent.jsonl"
    with pytest.raises(SessionKillFileError):
        read_session_kills(missing)
    assert _apply_session_kill("CONDITIONAL", "MintA", str(missing)) == "KILL"
    assert _apply_session_kill("CLEAR", "MintB", str(missing)) == "KILL"


def test_path_is_absolute_and_ignores_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    planted = tmp_path / "var" / "desk" / "session_kills.jsonl"
    planted.parent.mkdir(parents=True)
    planted.write_text('{"mint": "FromCwd", "reason": "no"}\n', encoding="utf-8")
    resolved = session_kill_path()
    assert resolved.is_absolute()
    assert resolved == (repo_root() / "var" / "desk" / "session_kills.jsonl").resolve()
    assert "FromCwd" not in resolved.read_text(encoding="utf-8")
    anchored = session_kill_path("var/desk/session_kills.jsonl")
    assert anchored == resolved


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
