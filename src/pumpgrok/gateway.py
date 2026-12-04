"""Paper exec grant. CHIEF records a human phrase. SNIPER places one paper buy.

No live adapter, no signer, no broadcast, no key. A live mode call is refused
before any ledger write. The SOL/USDC rate is read once at approval. SNIPER
places the recorded lamports and does not quote a new size. Curve reads for
the fill are getAccountInfo only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from pumpgrok.core.approvals import (
    ApprovalRecord,
    TradePhrase,
    format_trade_phrase,
    lamports_for_phrase,
    parse_trade_phrase,
    record_human_approval,
)
from pumpgrok.core.ids import IdFactory, bind_calling_seat
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.execution.paper_adapter.adapter import PaperAdapter
from pumpgrok.execution.paper_adapter.models import CurveSnapshot, PriceSource
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import Clock, FixtureClock, format_ts_utc, parse_ts_utc
from pumpgrok.replay.rng import make_rng
from pumpgrok.risk.engine import RiskEngine
from pumpgrok.risk.engine.constants import BUY_SEAT
from pumpgrok.risk.limits import EngineLimits
from pumpgrok.tools import ensure_paper_genesis
from pumpgrok.tools.exec.place import PlaceIn, run_place
from pumpgrok.tools.market.sol_price import read_sol_price_usdc
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.pumpswap_pda import PdaError
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

CHIEF_SEATS = frozenset({"chief", "desk", "bot-00-chief"})
SNIPER_SEATS = frozenset({"sniper", "bot-04-sniper"})
APPROVAL_TTL_S = 24 * 60 * 60
_LABELS = ("verb", "ticket", "mint", "size", "unit", "slippage")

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
    """``human`` or ``human:<name>``. A seat id is not a signature."""
    if by == "human":
        return "human:human"
    if by.startswith("human:") and len(by) > len("human:") and " " not in by:
        return by
    raise ApprovalError("not_human", "approved_by must be human or human:<name>, never a seat")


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
    expires_at: str = "",
    mode: str = "paper",
) -> str:
    """Append the ticket phrase. The first line is what the human must repeat."""
    _require_paper(mode)
    if unit not in ("USDC", "SOL"):
        raise ApprovalError("bad_unit", "unit must be USDC or SOL")
    phrase = format_trade_phrase(ticket_id, mint, size_text, unit, slippage_bps)
    try:
        parsed = parse_trade_phrase(phrase)
    except ValueError as exc:
        raise ApprovalError("bad_phrase", str(exc)) from exc
    if parsed.ticket_id != ticket_id:
        raise ApprovalError("bad_ticket", "ticket id does not match the phrase")
    if expires_at:
        _parse_deadline(expires_at)
    ensure_paper_genesis(store, budget)
    if _ticket_text(store, ticket_id) is not None:
        raise ApprovalError("ticket_taken", f"ticket already exists: {ticket_id}")
    text = phrase if not expires_at else f"{phrase}\nexpires {expires_at}"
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
) -> tuple[int, str, str, str]:
    if parsed.unit == "SOL":
        return lamports_for_phrase(parsed, None), "", "", ""
    quoted = None if price_reader is None else await price_reader()
    if quoted is None:
        raise ApprovalError("price_unread", "SOL/USDC price read failed")
    price, source = quoted
    try:
        lamports = lamports_for_phrase(parsed, price)
    except ValueError as exc:
        raise ApprovalError("price_unread", "SOL/USDC price read failed") from exc
    return lamports, format(price, "f"), source, format_ts_utc(clock.now())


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
    mode: str = "paper",
    source: str = "paper",
) -> ApprovalRecord:
    """Append one unconsumed human_buy. The phrase is the caller's text, not a generated one."""
    _require_paper(mode)
    if seat not in CHIEF_SEATS:
        raise ApprovalError("seat_refused", "ticket approve runs as CHIEF")
    signer = human_signer(by)
    ensure_paper_genesis(store, budget)
    text = _ticket_text(store, ticket_id)
    if text is None:
        raise ApprovalError("unknown_ticket", f"unknown ticket {ticket_id}")
    mismatch = phrase_mismatch(phrase, _drafted_phrase(text))
    if mismatch:
        raise ApprovalError("phrase_mismatch", mismatch)
    now = clock.now()
    _require_window(_verdict_deadline(text), now)
    if _human_buy_exists(store, ticket_id):
        raise ApprovalError("approval_used", "this ticket already has a human_buy approval")
    try:
        parsed = parse_trade_phrase(phrase)
    except ValueError as exc:
        raise ApprovalError("bad_phrase", str(exc)) from exc
    if parsed.ticket_id != ticket_id:
        raise ApprovalError("phrase_mismatch", "ticket mismatch")
    _slippage_cap(parsed.slippage_bps, max_slippage_bps)
    lamports, rate, rate_source, rate_at = await _quoted_lamports(parsed, price_reader, clock)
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
    mode: str = "paper",
    env: Mapping[str, str] | None = None,
    killswitch_path: Path | None = None,
) -> dict[str, Any]:
    """One paper BUY through PaperAdapter for an approved ticket. SNIPER only."""
    _require_paper(mode)
    acting = _require_sniper(seat)
    ensure_paper_genesis(store, budget)
    payload = _usable_approval(store, approval_id, ticket_id, clock.now(), limits.max_slippage_bps)
    mint = str(payload.get("mint") or "")
    size_lamports = int(payload.get("size_lamports") or 0)
    slippage = int(payload.get("max_slippage_bps") or 0)
    snap = await price_source.curve(mint)
    if snap is None or snap.s_lamports <= 0 or snap.t_units <= 0:
        raise ApprovalError("curve_unread", "curve reserves unread")
    outcome = await _fill(
        store,
        payload=payload,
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
) -> dict[str, Any]:
    ids = IdFactory(clock, make_rng(seed))
    reserves = (snap.s_lamports, snap.t_units)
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
        usdc_sizing=False,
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
        except (RpcError, PdaError, CurveDecodeError):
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
) -> dict[str, Any]:
    """Paper buy against a read-only curve account. getAccountInfo only."""
    async with httpx.AsyncClient() as client:
        rpc = RpcClient(
            list(endpoints),
            client,
            clock,
            make_rng(seed),
            api_key=api_key,
            api_key_hosts=api_key_hosts,
        )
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
            mode="paper",
            killswitch_path=killswitch_path,
        )
