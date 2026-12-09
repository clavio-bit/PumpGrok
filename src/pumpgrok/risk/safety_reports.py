"""Paper safety-report notes the RISK verdict reads.

``safety.score_report`` computes ``fee_program_creator`` and
``fee_program_unresolved``. A CLEAR or CONDITIONAL verdict may be recorded
only when a fresh note of this shape exists for the same mint. The note is
one line::

    SAFETY mint=<mint> at=<utc> fee_program_creator=<true|false>
    fee_program_unresolved=<true|false> creator_owner=<owner>

``creator_owner`` is ``system``, ``fees``, ``other``, or ``unreadable``.
A missing or stale note refuses CLEAR and CONDITIONAL. Flags taken from the
note are restrictions: a caller may add ``fee_program_creator`` or
``fee_program_unresolved``, and cannot clear either.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import parse_ts_utc
from pumpgrok.tools import ensure_paper_genesis

# Same window as EngineLimits.blind_max_s. A report older than this cannot
# authorise CLEAR or CONDITIONAL.
SAFETY_REPORT_STALE_S = 300.0
_OWNERS = frozenset({"system", "fees", "other", "unreadable"})
_LINE = re.compile(
    r"^SAFETY mint=(?P<mint>\S+) "
    r"at=(?P<at>\S+) "
    r"fee_program_creator=(?P<creator>true|false) "
    r"fee_program_unresolved=(?P<unresolved>true|false) "
    r"creator_owner=(?P<owner>system|fees|other|unreadable)$"
)


@dataclass(frozen=True, slots=True)
class SafetyReport:
    """The fee-program facts from one safety report for one mint."""

    mint: str
    at: str
    fee_program_creator: bool
    fee_program_unresolved: bool
    creator_owner: str

    @property
    def flags(self) -> frozenset[str]:
        """Restrictions this report adds. Unresolved implies the creator flag."""
        names: set[str] = set()
        if self.fee_program_creator or self.fee_program_unresolved or self.creator_owner == "fees":
            names.add("fee_program_creator")
        if self.fee_program_unresolved:
            names.add("fee_program_unresolved")
        return frozenset(names)


def safety_report_line(report: SafetyReport) -> str:
    """The one line stored on the safety-report note."""
    creator = "true" if report.fee_program_creator else "false"
    unresolved = "true" if report.fee_program_unresolved else "false"
    return (
        f"SAFETY mint={report.mint} at={report.at} "
        f"fee_program_creator={creator} fee_program_unresolved={unresolved} "
        f"creator_owner={report.creator_owner}"
    )


def parse_safety_report(text: str) -> SafetyReport | None:
    """The structured line, or None when the text is a different note."""
    match = _LINE.fullmatch(text.strip())
    if match is None:
        return None
    return SafetyReport(
        mint=match.group("mint"),
        at=match.group("at"),
        fee_program_creator=match.group("creator") == "true",
        fee_program_unresolved=match.group("unresolved") == "true",
        creator_owner=match.group("owner"),
    )


def latest_safety_report(store: LedgerStore, mint: str) -> SafetyReport | None:
    """The last safety-report note for ``mint``. Other notes are ignored."""
    found: SafetyReport | None = None
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "safety_report":
            continue
        parsed = parse_safety_report(str(payload.get("text") or ""))
        if parsed is not None and parsed.mint == mint:
            found = parsed
    return found


def report_problem(report: SafetyReport | None, mint: str, now: float, stale_after_s: float) -> str:
    """Empty when ``report`` may authorise a paper verdict. Otherwise a reason code."""
    if report is None or report.mint != mint or report.creator_owner not in _OWNERS:
        return "safety_report_missing"
    if report.creator_owner == "unreadable":
        return "safety_report_missing"
    try:
        at = parse_ts_utc(report.at)
    except ValueError:
        return "safety_report_stale"
    age = now - at
    if age < 0 or age > stale_after_s:
        return "safety_report_stale"
    return ""


def record_safety_report(
    store: LedgerStore,
    *,
    mint: str,
    at: str,
    fee_program_creator: bool,
    fee_program_unresolved: bool,
    creator_owner: str,
    budget: RiskBudget,
    mode: str = "paper",
) -> SafetyReport:
    """Append one safety-report note. Returns the parsed report."""
    if mode != "paper":
        raise ValueError("live mode is refused; paper only")
    if creator_owner not in _OWNERS:
        raise ValueError(f"bad creator owner {creator_owner!r}")
    if fee_program_unresolved:
        fee_program_creator = True
    report = SafetyReport(
        mint=mint,
        at=at,
        fee_program_creator=fee_program_creator,
        fee_program_unresolved=fee_program_unresolved,
        creator_owner=creator_owner,
    )
    if parse_safety_report(safety_report_line(report)) is None:
        raise ValueError("safety report line did not parse")
    ensure_paper_genesis(store, budget)
    store.append(
        ts_utc=at,
        source="paper",
        correlation_id="desk",
        idempotency_key=(
            f"safety-report|{mint}|{at}|{int(report.fee_program_creator)}|"
            f"{int(report.fee_program_unresolved)}|{report.creator_owner}"
        ),
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": "bot-02-risk",
            "note_kind": "safety_report",
            "text": safety_report_line(report),
            "refs": [mint],
        },
    )
    return report
