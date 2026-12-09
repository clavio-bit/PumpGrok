"""Paper exec grant. CHIEF records a human phrase. SNIPER places one paper buy.

No live adapter, no signer, no broadcast, no key. A live mode call is refused
before any ledger write. The SOL/USDC rate is read once at approval. SNIPER
places the recorded lamports and does not quote a new size. Curve reads for
the fill are getAccountInfo only.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.approvals import (
    ApprovalRecord,
    TradePhrase,
    format_trade_phrase,
    lamports_for_phrase,
    parse_trade_phrase,
    record_human_approval,
    sha256_text,
)
from pumpgrok.core.bankroll import paper_ticket_cap_usdc, trade_lamports_from_usdc
from pumpgrok.core.ids import IdFactory, bind_calling_seat
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.execution.paper_adapter.adapter import PaperAdapter
from pumpgrok.execution.paper_adapter.models import CurveSnapshot, PriceSource
from pumpgrok.ledger.reducer import initial_state, reduce
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import Clock, FixtureClock, format_ts_utc, parse_ts_utc
from pumpgrok.replay.rng import make_rng
from pumpgrok.risk.engine import RiskEngine
from pumpgrok.risk.engine.constants import BUY_SEAT
from pumpgrok.risk.limits import EngineLimits
from pumpgrok.risk.safety_reports import latest_safety_report
from pumpgrok.risk.session_kills import SessionKillFileError, read_session_kills
from pumpgrok.risk.verdicts import (
    FLAG_CREATOR,
    FLAG_UNRESOLVED,
    MintVerdict,
    VerdictError,
    format_flags,
    latest_mint_verdict,
    parse_flags,
    require_mint_verdict,
)
from pumpgrok.tools import ensure_paper_genesis
from pumpgrok.tools.exec.place import PlaceIn, run_place
from pumpgrok.tools.market.sol_price import read_sol_price_usdc
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address
from pumpgrok.tools.onchain.curve_drawdown import fresh_drawdown_problem
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.fee_creator import PUMP_FEES_PROGRAM_ID, read_curve_creator_owner
from pumpgrok.tools.onchain.flow_gate import assess_verdict_flow
from pumpgrok.tools.onchain.pumpswap_pda import PdaError as CurvePdaError
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

CHIEF_SEATS = frozenset({"chief", "desk", "bot-00-chief"})
SNIPER_SEATS = frozenset({"sniper", "bot-04-sniper"})
APPROVAL_TTL_S = 24 * 60 * 60
_LABELS = ("verb", "ticket", "mint", "size", "unit", "slippage")
_SEAT_NAMES = frozenset(
    {
        "chief",
        "scout",
        "risk",
        "whale",
        "sniper",
        "rug",
        "exit",
        "shill",
        "signal",
        "journal",
        "human",
        "desk",
    }
)
_MSG_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
# A creator owned by any other program is refused. Unreadable is refused too.
_OWNER_OK = frozenset({"fees", "system"})
_FEE_NOTE = "creator = fee program mint="

PriceReader = Callable[[], Awaitable[tuple[Decimal, str] | None]]


class ApprovalError(Exception):
    """A paper approval or place was refused. ``reason`` is the CLI code."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


def phrase_mismatch(phrase: str, drafted: str) -> str:
    """Empty when the phrase equals the drafted line. Otherwise the first bad token."""
    if phrase == drafted:
        return ""
    left, right = phrase.split(), drafted.split()
    if left == right:
        return "phrase mismatch: spacing"
    width = max(len(left), len(right))
    for index in range(width):
        got = left[index] if index < len(left) else ""
        want = right[index] if index < len(right) else ""
        if got != want:
            label = _LABELS[index] if index < len(_LABELS) else f"token{index}"
            return f"{label} mismatch: phrase {got!r} ticket {want!r}"
    return "phrase mismatch"


def _require_paper(mode: str) -> None:
    if mode != "paper":
        raise ApprovalError("live_refused", "live mode is refused; paper only")


def human_signer(by: str) -> str:
    """The only accepted signer is the literal ``human``.

    Stored as ``human:human``. A seat id, including ``human:<seat>``, is refused.
    This is an operator attestation. The CLI cannot cryptographically prove a human.
    """
    if by == "human":
        return "human:human"
    raise ApprovalError(
        "not_human",
        "approved_by must be --by human, never a seat id; the CLI cannot prove a human",
    )


def _specific_message_ref(ref: str) -> bool:
    """A reference names one message when it carries a digit or a separator."""
    return "-" in ref or "_" in ref or any(char.isdigit() for char in ref)


def human_message_ref(ref: str) -> str:
    """One token naming a specific human message.

    Seat names (chief, scout, risk, whale, sniper, rug, exit, shill, signal,
    journal) and bot ids (``bot-NN-*``) are refused. The token is at least
    eight characters and contains a digit, hyphen, or underscore.
    """
    if not ref or ref != ref.strip() or any(char.isspace() for char in ref):
        raise ApprovalError("human_ref", "a --human-msg-ref token is required")
    lowered = ref.lower()
    if lowered in _SEAT_NAMES or lowered.startswith("bot-") or lowered.startswith("human:"):
        raise ApprovalError("human_ref", "the message reference must not be a seat or bot id")
    if _MSG_REF.fullmatch(ref) is None or not _specific_message_ref(ref):
        raise ApprovalError("human_ref", "the message reference must name a specific message")
    return ref


def _ticket_text(store: LedgerStore, ticket_id: str) -> str | None:
    found: str | None = None
    for note in store.read(types=["JournalNote"], limit=None):
        payload = note.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "ticket":
            continue
        refs = payload.get("refs") or []
        if refs and refs[0] == ticket_id:
            found = str(payload.get("text") or "")
    return found


def _drafted_phrase(text: str) -> str:
    return text.splitlines()[0].strip()


def _verdict_deadline(text: str) -> str:
    for line in text.splitlines()[1:]:
        if line.startswith("expires "):
            return line.split(" ", 1)[1].strip()
    return ""


def ticket_flags(text: str) -> frozenset[str] | None:
    """Flags line on a drafted ticket. None when the line is missing or bad."""
    for line in text.splitlines()[1:]:
        if line.startswith("flags "):
            try:
                return parse_flags(line.split(" ", 1)[1].strip())
            except ValueError:
                return None
    return None


def _fee_program(flags: frozenset[str]) -> bool:
    return FLAG_CREATOR in flags or FLAG_UNRESOLVED in flags


def _bound_flags(store: LedgerStore, verdict: MintVerdict, creator_owner: str) -> frozenset[str]:
    """Verdict flags, plus any restriction from the report or the live owner.

    ``creator_owner`` is the on-chain class of the curve creator. ``fees``
    forces the 1 USDC cap. An unread owner refuses. A report can add flags
    and cannot clear them.
    """
    if creator_owner == "other":
        raise ApprovalError(
            "creator_owner",
            "creator owner is not System or the pump fee program",
        )
    if creator_owner not in _OWNER_OK:
        raise ApprovalError("creator_unreadable", "creator owner could not be verified")
    flags = set(verdict.flags)
    report = latest_safety_report(store, verdict.mint)
    if report is not None:
        flags |= set(report.flags)
    if creator_owner == "fees":
        flags.add(FLAG_CREATOR)
    if FLAG_UNRESOLVED in flags:
        flags.add(FLAG_CREATOR)
    return frozenset(flags)


def _open_mints(store: LedgerStore) -> set[str]:
    state = initial_state(source="paper", initial_equity_lamports=0, day_utc="1970-01-01")
    for event in store.read(limit=None):
        state = reduce(state, event)
    return {mint for mint, pos in state.positions.items() if pos.token_units > 0}


def _fee_note_mints(store: LedgerStore, open_mints: set[str]) -> set[str]:
    """Open mints tagged by a fee-program fill note."""
    if not open_mints:
        return set()
    flagged: set[str] = set()
    for event in store.read(types=["JournalNote"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict) or payload.get("note_kind") != "note":
            continue
        text = str(payload.get("text") or "")
        if text.startswith(_FEE_NOTE):
            flagged.update(mint for mint in open_mints if f"mint={mint}" in text)
    return flagged


def _placed_buys(store: LedgerStore) -> set[str]:
    placed: set[str] = set()
    for event in store.read(types=["OrderPlaced"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("side") == "buy":
            placed.add(str(payload.get("ticket_id") or ""))
    return placed


def _expired(expires: str, now: float) -> bool:
    """True only when ``expires`` parses and is already past. A bad stamp stays open."""
    try:
        deadline = parse_ts_utc(expires)
    except ValueError:
        return False
    return now > deadline


def _pending_fee_ticket(payload: dict[str, Any], now: float, placed: set[str]) -> str:
    """Ticket id of an approved fee-program buy that has not been placed."""
    if payload.get("kind") != "human_buy" or payload.get("consumed") is True:
        return ""
    ticket = str(payload.get("ticket_id") or "")
    if not ticket or ticket in placed:
        return ""
    creator = payload.get("fee_program_creator") is True
    unresolved = payload.get("fee_program_unresolved") is True
    if not creator and not unresolved:
        return ""
    expires = str(payload.get("expires_at") or "")
    if expires and _expired(expires, now):
        return ""
    return ticket


def _unplaced_fee_tickets(store: LedgerStore, now: float) -> set[str]:
    placed = _placed_buys(store)
    pending: set[str] = set()
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict):
            ticket = _pending_fee_ticket(payload, now, placed)
            if ticket:
                pending.add(ticket)
    return pending


def _require_fee_room(store: LedgerStore, flags: frozenset[str], now: float) -> None:
    """One open fee-program position, or one approved ticket that is not placed yet."""
    if not _fee_program(flags):
        return
    open_count = len(_fee_note_mints(store, _open_mints(store)))
    waiting = len(_unplaced_fee_tickets(store, now))
    if open_count + waiting >= 1:
        raise ApprovalError("max_open_positions", "fee_program_open_limit")


def _approval_flag_set(payload: dict[str, Any]) -> frozenset[str]:
    names: set[str] = set()
    if payload.get("fee_program_creator") is True:
        names.add(FLAG_CREATOR)
    if payload.get("fee_program_unresolved") is True:
        names.add(FLAG_UNRESOLVED)
        names.add(FLAG_CREATOR)
    return frozenset(names)


def _require_ticket_hash(store: LedgerStore, ticket_id: str, payload: dict[str, Any]) -> None:
    """Refuse when the ticket text is not the text that was approved."""
    text = _ticket_text(store, ticket_id)
    recorded = payload.get("ticket_hash")
    if not isinstance(text, str) or not isinstance(recorded, str) or not recorded:
        raise ApprovalError("ticket_hash", "approval has no ticket hash")
    if sha256_text(text) != recorded:
        raise ApprovalError("ticket_hash", "ticket text changed after approval")


def _cap_usdc(budget: RiskBudget, flags: frozenset[str]) -> Decimal:
    return paper_ticket_cap_usdc(
        bankroll_usdc=budget.paper_bankroll_usdc,
        fraction=budget.max_trade_fraction,
        fee_program=_fee_program(flags),
    )


def _require_notional(notional: Decimal, cap: Decimal) -> None:
    if notional > cap:
        raise ApprovalError(
            "size_cap",
            f"size {notional} USDC exceeds the paper cap {cap} USDC",
        )


def _require_lamports(lamports: int, cap: Decimal, price: Decimal) -> None:
    capped = trade_lamports_from_usdc(
        bankroll_usdc=cap, fraction=Decimal("1"), sol_price_usdc=price
    )
    if capped is None or lamports > capped:
        raise ApprovalError(
            "size_cap",
            f"size {lamports} lamports exceeds the paper cap {cap} USDC",
        )


def _require_session_clear(path: Path, mint: str) -> None:
    """Refuse when the mint is session-killed or the registry cannot be read."""
    try:
        kills = read_session_kills(path)
    except SessionKillFileError as exc:
        raise ApprovalError("session_kill", "session kill registry unreadable") from exc
    if mint in kills:
        raise ApprovalError("session_kill", "mint is session-killed")


def _require_risk_verdict(
    store: LedgerStore,
    mint: str,
    now: float,
    *,
    ticket_flags: frozenset[str] | None = None,
) -> MintVerdict:
    try:
        return require_mint_verdict(store, mint, now, ticket_flags=ticket_flags)
    except VerdictError as exc:
        raise ApprovalError(exc.reason, exc.detail) from exc


def _price_decimal(text: str) -> Decimal:
    try:
        price = Decimal(text)
    except InvalidOperation as exc:
        raise ApprovalError("price_unread", "SOL/USDC rate is not a decimal") from exc
    if price <= 0:
        raise ApprovalError("price_unread", "SOL/USDC rate is not positive")
    return price


def _human_buy_exists(store: LedgerStore, ticket_id: str) -> bool:
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("ticket_id") == ticket_id and payload.get("kind") == "human_buy":
            return True
    return False


def _buy_already_placed(store: LedgerStore, ticket_id: str) -> bool:
    for event in store.read(types=["OrderPlaced"], limit=None):
        payload = event.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("ticket_id") == ticket_id and payload.get("side") == "buy":
            return True
    return False


def draft_ticket(
    store: LedgerStore,
    *,
    ticket_id: str,
    mint: str,
    size_text: str,
    unit: str,
    slippage_bps: int,
    ts_utc: str,
    budget: RiskBudget,
    session_kill_path: Path,
    sol_price_usdc: Decimal | None = None,
    expires_at: str = "",
    creator_owner: str,
    mode: str = "paper",
) -> str:
    """Append the ticket phrase. The first line is what the human must repeat.

    A recorded RISK verdict of CLEAR or CONDITIONAL for this mint is required.
    The size must be within the paper USDC cap. Fee-program creators are at most
    1 USDC. ``creator_owner`` is re-read from the curve and can only tighten
    that cap. A session kill refuses the draft. One fee-program position, or
    one approved fee-program ticket that is not placed yet, refuses another.
    """
    _require_paper(mode)
    if unit not in ("USDC", "SOL"):
        raise ApprovalError("bad_unit", "unit must be USDC or SOL")
    phrase = format_trade_phrase(ticket_id, mint, size_text, unit, slippage_bps)
    try:
        parsed = parse_trade_phrase(phrase)
    except ValueError as exc:
        raise ApprovalError("bad_phrase", str(exc)) from exc
    if parsed.ticket_id != ticket_id or parsed.mint != mint:
        raise ApprovalError("bad_ticket", "ticket id does not match the phrase")
    if expires_at:
        _parse_deadline(expires_at)
    now = _parse_deadline(ts_utc)
    _require_session_clear(session_kill_path, mint)
    verdict = _require_risk_verdict(store, mint, now)
    bound = _bound_flags(store, verdict, creator_owner)
    _require_fee_room(store, bound, now)
    cap = _cap_usdc(budget, bound)
    if parsed.unit == "USDC":
        _require_notional(Decimal(parsed.size_text), cap)
    else:
        if sol_price_usdc is None or sol_price_usdc <= 0:
            raise ApprovalError(
                "price_unread", "SOL size cannot be checked without a SOL/USDC rate"
            )
        _require_notional(Decimal(parsed.size_text) * sol_price_usdc, cap)
        _require_lamports(lamports_for_phrase(parsed, None), cap, sol_price_usdc)
    ensure_paper_genesis(store, budget)
    if _ticket_text(store, ticket_id) is not None:
        raise ApprovalError("ticket_taken", f"ticket already exists: {ticket_id}")
    lines = [phrase]
    if expires_at:
        lines.append(f"expires {expires_at}")
    lines.append(f"flags {format_flags(bound)}")
    text = "\n".join(lines)
    store.append(
        ts_utc=ts_utc,
        source="paper",
        correlation_id="desk",
        idempotency_key=f"ticket:{ticket_id}",
        type="JournalNote",
        payload={
            "source": "paper",
            "seat": "desk",
            "note_kind": "ticket",
            "text": text,
            "refs": [ticket_id],
        },
    )
    return phrase


def _parse_deadline(text: str) -> float:
    try:
        return parse_ts_utc(text)
    except ValueError as exc:
        raise ApprovalError("bad_expiry", "expiry must be UTC ISO-8601") from exc


def _require_window(deadline: str, now: float) -> None:
    if deadline and now > _parse_deadline(deadline):
        raise ApprovalError("verdict_expired", "RISK verdict window has expired")


async def _quoted_lamports(
    parsed: TradePhrase,
    price_reader: PriceReader | None,
    clock: Clock,
) -> tuple[int, Decimal, str, str, str]:
    """Lamports plus the SOL/USDC rate used to prove the USDC cap.

    A SOL phrase still converts from the phrase. The rate is required either
    way so the 2 USDC cap can be checked. A missing rate refuses.
    """
    quoted = None if price_reader is None else await price_reader()
    if quoted is None:
        raise ApprovalError("price_unread", "SOL/USDC price read failed")
    price, source = quoted
    if price <= 0:
        raise ApprovalError("price_unread", "SOL/USDC price read failed")
    try:
        lamports = (
            lamports_for_phrase(parsed, None)
            if parsed.unit == "SOL"
            else lamports_for_phrase(parsed, price)
        )
    except ValueError as exc:
        raise ApprovalError("price_unread", "SOL/USDC price read failed") from exc
    return lamports, price, format(price, "f"), source, format_ts_utc(clock.now())


def _slippage_cap(slippage_bps: int, cap: int) -> None:
    if slippage_bps > cap:
        raise ApprovalError(
            "slippage_cap",
            f"slippage {slippage_bps} bps exceeds the engine cap {cap} bps",
        )


async def record_ticket_approval(
    store: LedgerStore,
    *,
    ticket_id: str,
    phrase: str,
    by: str,
    seat: str,
    clock: Clock,
    budget: RiskBudget,
    approval_id: str,
    price_reader: PriceReader | None,
    max_slippage_bps: int,
    human_msg_ref: str,
    session_kill_path: Path,
    creator_owner: str,
    mode: str = "paper",
    source: str = "paper",
) -> ApprovalRecord:
    """Append one unconsumed human_buy. The phrase is the caller's text, not a generated one.

    ``--by human`` plus ``human_msg_ref`` is an attestation. The phrase must
    match the ticket exactly. The CLI cannot cryptographically prove a human.
    """
    _require_paper(mode)
    if seat not in CHIEF_SEATS:
        raise ApprovalError("seat_refused", "ticket approve runs as CHIEF")
    signer = human_signer(by)
    message_ref = human_message_ref(human_msg_ref)
    text = _ticket_text(store, ticket_id)
    if text is None:
        raise ApprovalError("unknown_ticket", f"unknown ticket {ticket_id}")
    mismatch = phrase_mismatch(phrase, _drafted_phrase(text))
    if mismatch:
        raise ApprovalError("phrase_mismatch", mismatch)
    now = clock.now()
    _require_window(_verdict_deadline(text), now)
    flags = ticket_flags(text)
    if flags is None:
        raise ApprovalError("verdict_mismatch", "ticket has no RISK flags")
    try:
        drafted = parse_trade_phrase(_drafted_phrase(text))
    except ValueError as exc:
        raise ApprovalError("bad_phrase", str(exc)) from exc
    verdict = _require_risk_verdict(store, drafted.mint, now, ticket_flags=flags)
    bound = _bound_flags(store, verdict, creator_owner)
    _require_fee_room(store, bound, now)
    _require_session_clear(session_kill_path, verdict.mint)
    if _human_buy_exists(store, ticket_id):
        raise ApprovalError("approval_used", "this ticket already has a human_buy approval")
    try:
        parsed = parse_trade_phrase(phrase)
    except ValueError as exc:
        raise ApprovalError("bad_phrase", str(exc)) from exc
    if parsed.ticket_id != ticket_id or parsed.mint != verdict.mint:
        raise ApprovalError("phrase_mismatch", "ticket mismatch")
    _slippage_cap(parsed.slippage_bps, max_slippage_bps)
    lamports, price, rate, rate_source, rate_at = await _quoted_lamports(
        parsed, price_reader, clock
    )
    notional = (
        Decimal(parsed.size_text) if parsed.unit == "USDC" else Decimal(parsed.size_text) * price
    )
    cap = _cap_usdc(budget, bound)
    _require_notional(notional, cap)
    _require_lamports(lamports, cap, price)
    ensure_paper_genesis(store, budget)
    deadline = _verdict_deadline(text)
    expires_at = deadline or format_ts_utc(now + APPROVAL_TTL_S)
    record = ApprovalRecord(
        id=approval_id,
        kind="human_buy",
        ticket_id=parsed.ticket_id,
        mint=parsed.mint,
        size_lamports=lamports,
        max_slippage_bps=parsed.slippage_bps,
        approved_by=signer,
        raw_message=phrase,
        at=datetime.fromtimestamp(now, tz=UTC),
        size_text=parsed.size_text,
        size_unit=parsed.unit,
        usdc_per_sol_rate=rate,
        rate_source=rate_source,
        rate_at=rate_at,
        expires_at=expires_at,
        phrase_hash=sha256_text(phrase),
        ticket_hash=sha256_text(text),
        human_msg_ref=message_ref,
        fee_program_creator=FLAG_CREATOR in bound,
        fee_program_unresolved=FLAG_UNRESOLVED in bound,
    )
    ts_utc = format_ts_utc(now)
    record_human_approval(store, record, ts_utc=ts_utc, source=source, correlation_id="desk")
    _append_rate_note(store, record, ts_utc=ts_utc, source=source)
    return record


def _append_rate_note(
    store: LedgerStore, record: ApprovalRecord, *, ts_utc: str, source: str
) -> None:
    rate = record.usdc_per_sol_rate or "n/a"
    source_name = record.rate_source or "phrase"
    text = (
        f"{record.ticket_id} lamports {record.size_lamports} rate {rate} "
        f"source {source_name} at {record.rate_at or ts_utc}"
    )
    store.append(
        ts_utc=ts_utc,
        source=source,
        correlation_id="desk",
        idempotency_key=f"ticket-rate:{record.ticket_id}",
        type="JournalNote",
        payload={
            "source": source,
            "seat": "desk",
            "note_kind": "note",
            "text": text,
            "refs": [record.ticket_id or ""],
        },
    )


def _approval_mint(store: LedgerStore, approval_id: str) -> str:
    """Mint on the approval, or empty when the approval is not on the ledger."""
    payload = _latest_approval(store, approval_id)
    if payload is None:
        return ""
    return str(payload.get("mint") or "")


def _latest_approval(store: LedgerStore, approval_id: str) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    for event in store.read(types=["ApprovalRecorded"], limit=None):
        payload = event.get("payload")
        if isinstance(payload, dict) and payload.get("id") == approval_id:
            found = payload
    return found


def _require_sniper(seat: str) -> str:
    if seat not in SNIPER_SEATS:
        raise ApprovalError("seat_refused", f"exec place buys only from {BUY_SEAT}")
    return BUY_SEAT


def _usable_approval(
    store: LedgerStore, approval_id: str, ticket_id: str, now: float, cap: int
) -> dict[str, Any]:
    payload = _latest_approval(store, approval_id)
    if payload is None:
        raise ApprovalError("unknown_approval", f"unknown approval {approval_id}")
    if payload.get("kind") != "human_buy":
        raise ApprovalError("approval_mismatch", "approval is not a human_buy")
    if payload.get("ticket_id") != ticket_id:
        raise ApprovalError("ticket_mismatch", "approval names another ticket")
    if _buy_already_placed(store, ticket_id):
        raise ApprovalError("ticket_already_placed", "this ticket already has a paper buy")
    if payload.get("consumed"):
        raise ApprovalError("approval_used", "approval already used")
    expires_at = str(payload.get("expires_at") or "")
    if expires_at and now > _parse_deadline(expires_at):
        raise ApprovalError("approval_expired", "approval has expired")
    slippage = int(payload.get("max_slippage_bps") or 0)
    _slippage_cap(slippage, cap)
    return payload


async def _drive(work: Coroutine[Any, Any, dict[str, Any]], clock: Clock) -> dict[str, Any]:
    task: asyncio.Task[dict[str, Any]] = asyncio.create_task(work)
    if isinstance(clock, FixtureClock):
        for _ in range(400):
            if task.done():
                break
            clock.advance_to(clock.now() + 1.0)
            await clock.yield_to_loop()
    return await task


async def place_sniper_buy(
    store: LedgerStore,
    *,
    ticket_id: str,
    approval_id: str,
    seat: str,
    clock: Clock,
    budget: RiskBudget,
    limits: EngineLimits,
    price_source: PriceSource,
    session_kill_path: Path,
    seed: int,
    creator_owner: str,
    mode: str = "paper",
    env: Mapping[str, str] | None = None,
    killswitch_path: Path | None = None,
) -> dict[str, Any]:
    """One paper BUY through PaperAdapter for an approved ticket. SNIPER only."""
    _require_paper(mode)
    acting = _require_sniper(seat)
    ensure_paper_genesis(store, budget)
    payload = _usable_approval(store, approval_id, ticket_id, clock.now(), limits.max_slippage_bps)
    _require_ticket_hash(store, ticket_id, payload)
    mint = str(payload.get("mint") or "")
    size_lamports = int(payload.get("size_lamports") or 0)
    slippage = int(payload.get("max_slippage_bps") or 0)
    recorded = _approval_flag_set(payload)
    verdict = _require_risk_verdict(store, mint, clock.now(), ticket_flags=recorded)
    bound = recorded | _bound_flags(store, verdict, creator_owner)
    price = _price_decimal(str(payload.get("usdc_per_sol_rate") or ""))
    size_text = str(payload.get("size_text") or "")
    unit = str(payload.get("size_unit") or "")
    if not size_text or unit not in ("USDC", "SOL"):
        raise ApprovalError("size_cap", "approval has no sized phrase")
    try:
        notional = Decimal(size_text) if unit == "USDC" else Decimal(size_text) * price
    except InvalidOperation as exc:
        raise ApprovalError("size_cap", "approval size is not a decimal") from exc
    cap = _cap_usdc(budget, bound)
    _require_notional(notional, cap)
    _require_lamports(size_lamports, cap, price)
    snap = await price_source.curve(mint)
    if snap is None or snap.s_lamports <= 0 or snap.t_units <= 0:
        raise ApprovalError("curve_unread", "curve reserves unread")
    placed = dict(payload)
    placed["fee_program_creator"] = FLAG_CREATOR in bound
    placed["fee_program_unresolved"] = FLAG_UNRESOLVED in bound
    outcome = await _fill(
        store,
        payload=placed,
        mint=mint,
        size_lamports=size_lamports,
        slippage=slippage,
        snap=snap,
        price_source=price_source,
        clock=clock,
        budget=budget,
        limits=limits,
        session_kill_path=session_kill_path,
        seed=seed,
        acting=acting,
        env=env,
        killswitch_path=killswitch_path,
        sol_price_usdc=price,
    )
    return outcome


async def _fill(
    store: LedgerStore,
    *,
    payload: dict[str, Any],
    mint: str,
    size_lamports: int,
    slippage: int,
    snap: CurveSnapshot,
    price_source: PriceSource,
    clock: Clock,
    budget: RiskBudget,
    limits: EngineLimits,
    session_kill_path: Path,
    seed: int,
    acting: str,
    env: Mapping[str, str] | None,
    killswitch_path: Path | None,
    sol_price_usdc: Decimal,
) -> dict[str, Any]:
    ids = IdFactory(clock, make_rng(seed))
    reserves = (snap.s_lamports, snap.t_units)
    # USDC bankroll cap (2 percent of 100 USDC), not 2 percent of the 10 SOL ledger.
    engine = RiskEngine(
        store=store,
        budget=budget,
        ids=IdFactory(clock, make_rng(seed + 1)),
        clock=clock,
        limits=limits,
        mode="paper",
        autonomy="manual-ticket",
        get_reserves=lambda _mint: reserves,
        session_kill_path=session_kill_path,
        env=env,
        killswitch_path=killswitch_path,
        usdc_sizing=True,
        sol_price_usdc=sol_price_usdc,
    )
    adapter = PaperAdapter(
        store=store,
        risk=engine,
        ids=ids,
        clock=clock,
        rng=make_rng(seed),
        budget=budget,
        limits=limits,
        price_source=price_source,
        p_drop=0.0,
    )
    decision_id = ids.ulid()
    place_in = PlaceIn(
        ticket_id=str(payload["ticket_id"]),
        mint=mint,
        side="buy",
        decision_id=decision_id,
        size_lamports=size_lamports,
        max_slippage_bps=slippage,
        approval_id=str(payload["id"]),
        correlation_id="desk",
        fee_program_creator=payload.get("fee_program_creator") is True,
        fee_program_unresolved=payload.get("fee_program_unresolved") is True,
    )

    async def _call() -> dict[str, Any]:
        with bind_calling_seat(acting):
            return await run_place(place_in, adapter, lambda: budget, clock)

    outcome = await _drive(_call(), clock)
    if outcome.get("status") != "filled":
        raise ApprovalError(
            str(outcome.get("reason") or "rejected"),
            f"paper buy refused: {outcome.get('reason')}",
        )
    outcome["size_lamports"] = size_lamports
    outcome["approval_id"] = str(payload["id"])
    return outcome


class RpcCurveSource:
    """Read-only bonding-curve reserves. getAccountInfo only. No signature, no send."""

    def __init__(self, rpc: Any) -> None:
        self._rpc = rpc

    async def curve(self, mint: str) -> CurveSnapshot | None:
        try:
            result = await self._rpc.call(
                "getAccountInfo",
                [bonding_curve_address(mint), {"encoding": "base64"}],
            )
        except (RpcError, CurvePdaError, CurveDecodeError):
            return None
        if not isinstance(result, dict):
            return None
        value = result.get("value")
        if not isinstance(value, dict):
            return None
        try:
            state = decode_curve_account_base64(value.get("data"))
        except CurveDecodeError:
            return None
        if not state.quote_is_sol or state.virtual_sol_reserves_lamports <= 0:
            return None
        return CurveSnapshot(
            mint=mint,
            s_lamports=state.virtual_sol_reserves_lamports,
            t_units=state.virtual_token_reserves_units,
            complete=state.complete,
            source="rpc",
        )


def new_approval_id(clock: Clock, seed: int) -> str:
    """One approval id from the injected clock and seed."""
    return f"apr-{IdFactory(clock, make_rng(seed)).ulid()}"


async def flow_for_verdict(
    *,
    mint: str,
    verdict: str,
    endpoints: Sequence[str],
    api_key: Any,
    api_key_hosts: Sequence[str],
    clock: Clock,
    seed: int,
    thresholds: SafetyThresholds,
    program_id: str,
    sig_page_limit: int,
    sig_page_budget: int,
) -> tuple[str, int | None]:
    """Flow-check refusal and the reserve to store. Empty means the verdict may be written."""
    try:
        curve = bonding_curve_address(mint)
    except CurvePdaError:
        return "curve address unreadable", None
    async with httpx.AsyncClient() as client:
        rpc = RpcClient(
            list(endpoints),
            client,
            clock,
            make_rng(seed),
            api_key=api_key,
            api_key_hosts=api_key_hosts,
        )
        return await assess_verdict_flow(
            rpc,
            mint=mint,
            curve_account=curve,
            thresholds=thresholds,
            program_id=program_id,
            verdict=verdict,
            sig_page_limit=sig_page_limit,
            sig_page_budget=sig_page_budget,
        )


async def guard_approve_drawdown(
    store: LedgerStore,
    mint: str,
    *,
    endpoints: Sequence[str],
    api_key: Any,
    api_key_hosts: Sequence[str],
    clock: Clock,
    seed: int,
    thresholds: SafetyThresholds,
) -> None:
    """Re-read the curve before approve. FAIL, BLIND, or a post-verdict drain refuses."""
    async with httpx.AsyncClient() as client:
        rpc = RpcClient(
            list(endpoints),
            client,
            clock,
            make_rng(seed),
            api_key=api_key,
            api_key_hosts=api_key_hosts,
        )
        await enforce_curve_drawdown(store, mint, rpc, thresholds)


async def enforce_curve_drawdown(
    store: LedgerStore,
    mint: str,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> None:
    """Refuse when a fresh curve read is FAIL, BLIND, or down too far since the verdict."""
    try:
        curve = bonding_curve_address(mint)
    except CurvePdaError as exc:
        raise ApprovalError("curve_drawdown", "curve address unreadable") from exc
    verdict = latest_mint_verdict(store, mint)
    stored = verdict.reserve_lamports if verdict is not None else None
    problem = await fresh_drawdown_problem(
        rpc,
        mint=mint,
        curve_account=curve,
        thresholds=thresholds,
        stored_lamports=stored,
    )
    if problem:
        raise ApprovalError("curve_drawdown", problem)


async def creator_owner_for_mint(
    mint: str,
    *,
    endpoints: Sequence[str],
    api_key: Any,
    api_key_hosts: Sequence[str],
    clock: Clock,
    seed: int,
    program_id: str,
) -> str:
    """Read the curve creator's owner. getAccountInfo only. No key in the URL."""
    async with httpx.AsyncClient() as client:
        rpc = RpcClient(
            list(endpoints),
            client,
            clock,
            make_rng(seed),
            api_key=api_key,
            api_key_hosts=api_key_hosts,
        )
        return await read_curve_creator_owner(rpc, mint, program_id)


async def read_quoted_rate(quote_url: str) -> tuple[Decimal, str] | None:
    """One Jupiter Swap V2 order quote. No execute. None when the quote cannot be used."""
    async with httpx.AsyncClient() as client:
        price = await read_sol_price_usdc(client, quote_url=quote_url)
    if price is None:
        return None
    return price, "jupiter_swap_v2"


async def place_on_curve(
    store: LedgerStore,
    *,
    ticket_id: str,
    approval_id: str,
    seat: str,
    clock: Clock,
    budget: RiskBudget,
    limits: EngineLimits,
    endpoints: Sequence[str],
    api_key: Any,
    api_key_hosts: Sequence[str],
    session_kill_path: Path,
    seed: int,
    killswitch_path: Path,
    pump_fees_program_id: str = PUMP_FEES_PROGRAM_ID,
    thresholds: SafetyThresholds | None = None,
) -> dict[str, Any]:
    """Paper buy against a read-only curve account. getAccountInfo only.

    The live curve is read again here. A drawdown that is FAIL or BLIND, or a
    drop from the verdict reserve past the fail percent, refuses the place.
    """
    mint = _approval_mint(store, approval_id)
    async with httpx.AsyncClient() as client:
        rpc = RpcClient(
            list(endpoints),
            client,
            clock,
            make_rng(seed),
            api_key=api_key,
            api_key_hosts=api_key_hosts,
        )
        owner = "system"
        if mint:
            owner = await read_curve_creator_owner(rpc, mint, pump_fees_program_id)
            await enforce_curve_drawdown(store, mint, rpc, thresholds or SafetyThresholds())
        return await place_sniper_buy(
            store,
            ticket_id=ticket_id,
            approval_id=approval_id,
            seat=seat,
            clock=clock,
            budget=budget,
            limits=limits,
            price_source=RpcCurveSource(rpc),
            session_kill_path=session_kill_path,
            seed=seed,
            creator_owner=owner,
            mode="paper",
            killswitch_path=killswitch_path,
        )
