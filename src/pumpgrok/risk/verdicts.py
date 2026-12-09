"""RISK mint verdicts. Only the risk seat writes one.

A paper ticket, its approval, and the sniper place all require the latest
verdict for that exact mint to be CLEAR or CONDITIONAL, unexpired, and
written by ``bot-02-risk``. KILL, a missing row, a bad row, or an expired
row refuses. A KILL row is terminal for that mint: any later CLEAR or
CONDITIONAL is ignored, and create, approve, and place keep refusing.
Session kills are a separate registry and are not cleared here.

CLEAR and CONDITIONAL also require a fresh safety-report note for the mint.
``fee_program_creator`` and ``fee_program_unresolved`` are taken from that
note. Caller flags may add those restrictions and cannot remove them.
A fee-program creator cannot be recorded as CLEAR. An optional
``reserve_lamports`` suffix stores the curve's real SOL at verdict time.

The text shape is one line::

    RISK verdict=<CLEAR|CONDITIONAL|KILL> mint=<mint> at=<utc> expires=<utc> flags=<flags>

``flags`` is ``none`` or a comma-separated subset of ``fee_program_creator``
and ``fee_program_unresolved``. Unresolved implies the creator flag.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import format_ts_utc, parse_ts_utc
from pumpgrok.risk.engine.constants import KILL_VERDICT_RE
from pumpgrok.risk.safety_reports import (
    SAFETY_REPORT_STALE_S,
    SafetyReport,
    latest_safety_report,
    report_problem,
)
from pumpgrok.tools import ensure_paper_genesis

RISK_SEAT = "bot-02-risk"
RISK_SEAT_ALIASES = frozenset({RISK_SEAT, "risk"})
FLAG_CREATOR = "fee_program_creator"
FLAG_UNRESOLVED = "fee_program_unresolved"
_FLAG_ORDER = (FLAG_CREATOR, FLAG_UNRESOLVED)
_KNOWN_FLAGS = frozenset(_FLAG_ORDER)
_VERDICTS = frozenset({"CLEAR", "CONDITIONAL", "KILL"})

_LINE = re.compile(
    r"^RISK verdict=(?P<verdict>CLEAR|CONDITIONAL|KILL) "
    r"mint=(?P<mint>\S+) "
    r"at=(?P<at>\S+) "
    r"expires=(?P<expires>\S+) "
    r"flags=(?P<flags>\S+)"
    r"(?: reserve_lamports=(?P<reserve>\d+))?$"
)


class VerdictError(Exception):
    """The verdict record was refused. ``reason`` is the CLI code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True, slots=True)
class MintVerdict:
    """One risk-seat verdict for one mint."""

    mint: str
    verdict: str
    flags: frozenset[str]
    at: str
    expires: str
    seat: str
    reserve_lamports: int | None = None

    @property
    def fee_program_creator(self) -> bool:
        return FLAG_CREATOR in self.flags

    @property
    def fee_program_unresolved(self) -> bool:
        return FLAG_UNRESOLVED in self.flags


def format_flags(flags: frozenset[str]) -> str:
    """Stable flag token. Empty is ``none``."""
    ordered = [name for name in _FLAG_ORDER if name in flags]
    return ",".join(ordered) if ordered else "none"


def parse_flags(text: str) -> frozenset[str]:
    """Parse a flags token. Unknown names and a bare unresolved flag are refused."""
    if text == "none":
        return frozenset()
    parts = frozenset(piece for piece in text.split(",") if piece)
    if not parts or not parts <= _KNOWN_FLAGS:
        raise ValueError(f"bad verdict flags {text!r}")
    if FLAG_UNRESOLVED in parts and FLAG_CREATOR not in parts:
        raise ValueError("fee_program_unresolved requires fee_program_creator")
    return parts


def verdict_line(
    *,
    verdict: str,
    mint: str,
    at: str,
    expires: str,
    flags: frozenset[str],
    reserve_lamports: int | None = None,
) -> str:
    """The one line stored on the verdict note."""
    line = (
        f"RISK verdict={verdict} mint={mint} at={at} expires={expires} flags={format_flags(flags)}"
    )
    if reserve_lamports is not None:
        line += f" reserve_lamports={reserve_lamports}"
    return line


def parse_verdict_line(text: str) -> MintVerdict | None:
    """The structured line, or None when the text is a different note."""
    match = _LINE.fullmatch(text.strip())
    if match is None:
        return None
    try:
        flags = parse_flags(match.group("flags"))
    except ValueError:
        return None
    reserve = match.group("reserve")
    return MintVerdict(
        mint=match.group("mint"),
        verdict=match.group("verdict"),
        flags=flags,
        at=match.group("at"),
        expires=match.group("expires"),
        seat=RISK_SEAT,
        reserve_lamports=int(reserve) if reserve is not None else None,
    )


def _legacy_kill(text: str, mint: str) -> MintVerdict | None:
    """An older ``verdict=KILL mint=`` note with no expiry. It still refuses."""
    match = KILL_VERDICT_RE.match(text.strip())
    if match is None or match.group("mint") != mint:
        return None
    return MintVerdict(
        mint=mint, verdict="KILL", flags=frozenset(), at="", expires="", seat=RISK_SEAT
    )


def _row_verdict(text: str, mint: str) -> MintVerdict | None:
    """A structured verdict for ``mint``, or a legacy KILL note for ``mint``."""
    parsed = parse_verdict_line(text)
    if parsed is not None and parsed.mint == mint:
        return parsed
    return _legacy_kill(text, mint)


def latest_mint_verdict(store: LedgerStore, mint: str) -> MintVerdict | None:
    """The verdict that authorises ``mint``.

    Any KILL row for the mint, including a legacy note, is terminal and is
    returned even when a later CLEAR or CONDITIONAL exists. Otherwise the
    last risk-seat row is returned. Other seats are ignored.
    """
    found: MintVerdict | None = None
    killed: MintVerdict | None = None
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("note_kind") != "verdict" or payload.get("seat") != RISK_SEAT:
            continue
        parsed = _row_verdict(str(payload.get("text") or ""), mint)
        if parsed is None:
            continue
        if parsed.verdict == "KILL":
            killed = parsed
        found = parsed
    if killed is not None:
        return killed
    return found


def verdict_problem(
    found: MintVerdict | None,
    mint: str,
    now: float,
    *,
    ticket_flags: frozenset[str] | None = None,
) -> str:
    """Empty when the verdict may authorise a paper ticket. Otherwise a reason code."""
    reason = ""
    deadline: float | None
    if found is None or found.mint != mint:
        reason = "verdict_missing"
    elif found.verdict == "KILL":
        reason = "verdict_kill"
    elif found.verdict not in ("CLEAR", "CONDITIONAL") or not found.expires:
        reason = "verdict_mismatch"
    else:
        try:
            deadline = parse_ts_utc(found.expires)
        except ValueError:
            deadline = None
        # Ticket flags may add restrictions. They may not drop a verdict flag.
        flags_differ = ticket_flags is not None and not found.flags <= ticket_flags
        if deadline is None or flags_differ:
            reason = "verdict_mismatch"
        elif now > deadline:
            reason = "risk_verdict_expired"
    return reason


def require_mint_verdict(
    store: LedgerStore,
    mint: str,
    now: float,
    *,
    ticket_flags: frozenset[str] | None = None,
) -> MintVerdict:
    """The usable verdict, or ``VerdictError``."""
    found = latest_mint_verdict(store, mint)
    reason = verdict_problem(found, mint, now, ticket_flags=ticket_flags)
    if reason or found is None:
        detail = {
            "verdict_missing": f"no RISK verdict for {mint}",
            "verdict_kill": f"RISK verdict for {mint} is KILL",
            "verdict_mismatch": f"RISK verdict for {mint} does not match the ticket",
            "risk_verdict_expired": f"RISK verdict for {mint} has expired",
        }.get(reason, f"RISK verdict for {mint} was refused")
        raise VerdictError(reason or "verdict_missing", detail)
    return found


def acting_risk_seat(seat: str) -> str:
    """``bot-02-risk`` for the risk seat. Any other seat is refused."""
    if seat in RISK_SEAT_ALIASES:
        return RISK_SEAT
    raise VerdictError("seat_refused", "only the risk seat records a mint verdict")


def _merged_flags(manual: frozenset[str], report: SafetyReport | None) -> frozenset[str]:
    """Manual flags union the report. The report's restrictions stay set."""
    merged = set(manual)
    if report is not None:
        merged |= set(report.flags)
    if FLAG_UNRESOLVED in merged:
        merged.add(FLAG_CREATOR)
    return frozenset(merged)


def _flags_from_report(
    store: LedgerStore,
    mint: str,
    verdict: str,
    flags: frozenset[str],
    at: str,
    *,
    stale_after_s: float,
) -> frozenset[str]:
    """Derive restrictions from the safety report. CLEAR needs a fresh note."""
    report = latest_safety_report(store, mint)
    if verdict == "KILL":
        return _merged_flags(flags, report)
    try:
        now = parse_ts_utc(at)
    except ValueError as exc:
        raise VerdictError("bad_expiry", "verdict times must be UTC ISO-8601") from exc
    problem = report_problem(report, mint, now, stale_after_s)
    if problem:
        detail = {
            "safety_report_missing": f"no fresh safety report for {mint}",
            "safety_report_stale": f"safety report for {mint} is stale",
        }.get(problem, f"safety report for {mint} was refused")
        raise VerdictError(problem, detail)
    return _merged_flags(flags, report)


def record_risk_verdict(
    store: LedgerStore,
    *,
    mint: str,
    verdict: str,
    flags: frozenset[str],
    at: str,
    expires: str,
    seat: str,
    budget: RiskBudget,
    mode: str = "paper",
    stale_after_s: float = SAFETY_REPORT_STALE_S,
    reserve_lamports: int | None = None,
) -> str:
    """Append one risk-seat verdict. Returns the stored line.

    A fee-program creator is at most CONDITIONAL. CLEAR is refused when the
    merged flags include ``fee_program_creator``.
    """
    if mode != "paper":
        raise VerdictError("live_refused", "live mode is refused; paper only")
    acting = acting_risk_seat(seat)
    if verdict not in _VERDICTS:
        raise VerdictError("bad_verdict", "verdict must be CLEAR, CONDITIONAL, or KILL")
    if not 32 <= len(mint) <= 44:
        raise VerdictError("bad_mint", "mint must be 32-44 characters")
    try:
        parse_ts_utc(at)
        parse_ts_utc(expires)
    except ValueError as exc:
        raise VerdictError("bad_expiry", "verdict times must be UTC ISO-8601") from exc
    try:
        checked = parse_flags(format_flags(flags))
    except ValueError as exc:
        raise VerdictError("bad_flags", str(exc)) from exc
    if checked != flags:
        raise VerdictError("bad_flags", "verdict flags are not a known set")
    prior = latest_mint_verdict(store, mint)
    if prior is not None and prior.verdict == "KILL" and verdict != "KILL":
        raise VerdictError("verdict_kill", f"RISK verdict for {mint} is KILL")
    flags = _flags_from_report(store, mint, verdict, flags, at, stale_after_s=stale_after_s)
    if verdict == "CLEAR" and FLAG_CREATOR in flags:
        raise VerdictError(
            "fee_program_clear",
            "a fee-program creator is at most CONDITIONAL",
        )
    line = verdict_line(
        verdict=verdict,
        mint=mint,
        at=at,
        expires=expires,
        flags=flags,
        reserve_lamports=reserve_lamports,
    )
    if parse_verdict_line(line) is None:
        raise VerdictError("bad_verdict", "verdict line did not parse")
    ensure_paper_genesis(store, budget)
    store.append(
        ts_utc=at,
        source="paper",
        correlation_id="desk",
        idempotency_key=(
            f"risk-verdict|{mint}|{at}|{verdict}|{format_flags(flags)}|{reserve_lamports}"
        ),
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": acting,
            "note_kind": "verdict",
            "text": line,
            "refs": [mint],
        },
    )
    return line


def canonical_expiry(text: str) -> str:
    """UTC timestamp rendered the same way the ledger clock writes one."""
    return format_ts_utc(parse_ts_utc(text))
