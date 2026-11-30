"""Append-only session KILL registry. The engine only reads it.

One JSON object per line: ``{"mint": "...", "reason": "..."}``. A later line
cannot remove an earlier mint. The path is absolute and anchored at the repo
root, never the process cwd. A missing, unreadable, or malformed file is an
error, and the caller KILLs every mint.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

# src/pumpgrok/risk/session_kills.py -> repo root is parents[3].
_REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SESSION_KILL_FILE = _REPO_ROOT / "var" / "desk" / "session_kills.jsonl"


class SessionKillFileError(Exception):
    """The registry cannot be trusted. Carries no file text."""


def repo_root() -> Path:
    """Directory that contains ``pyproject.toml``. Not the process cwd."""
    return _REPO_ROOT


def session_kill_path(explicit: Path | str | None = None) -> Path:
    """Absolute registry path. Relative values are anchored at the repo root."""
    chosen = DEFAULT_SESSION_KILL_FILE
    if explicit is not None and str(explicit).strip():
        chosen = Path(explicit)
    else:
        for name in ("PUMPGROK_SESSION_KILLS", "PUMPGROK_SAFETY__SESSION_KILL_FILE"):
            text = os.environ.get(name, "").strip()
            if text:
                chosen = Path(text)
                break
    if not chosen.is_absolute():
        chosen = _REPO_ROOT / chosen
    return chosen.resolve()


def read_session_kills(path: Path | str | None = None) -> dict[str, str]:
    """Mint to the first reason recorded for it. A missing file is an error."""
    file = session_kill_path(path)
    if not file.is_file():
        raise SessionKillFileError("session kill registry missing")
    try:
        text = file.read_text(encoding="utf-8")
    except OSError as exc:
        raise SessionKillFileError("session kill registry unreadable") from exc
    found: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        mint, reason = _entry(line)
        if mint not in found:
            found[mint] = reason
    return found


def append_session_kill(path: Path | str, mint: str, reason: str) -> None:
    """Append one kill. Earlier lines are left as they are."""
    clean_mint, clean_reason = _pair(mint, reason)
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    row = json.dumps({"mint": clean_mint, "reason": clean_reason}, separators=(",", ":"))
    with file.open("a", encoding="utf-8") as handle:
        handle.write(row + "\n")


def _pair(mint: object, reason: object) -> tuple[str, str]:
    if not isinstance(mint, str) or not isinstance(reason, str):
        raise SessionKillFileError("session kill entry is malformed")
    clean_mint = mint.strip()
    clean_reason = reason.strip()
    if not clean_mint or any(char.isspace() for char in clean_mint) or not clean_reason:
        raise SessionKillFileError("session kill entry is malformed")
    return clean_mint, clean_reason


def _entry(line: str) -> tuple[str, str]:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError as exc:
        raise SessionKillFileError("session kill entry is malformed") from exc
    if not isinstance(payload, dict):
        raise SessionKillFileError("session kill entry is malformed")
    return _pair(payload.get("mint"), payload.get("reason"))
