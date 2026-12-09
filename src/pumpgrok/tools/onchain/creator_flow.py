"""Creator sell and sweep since creation. Read-only. No signing.

A creator sell of at least ``creator_sell_fail_supply_pct`` (5) of supply
FAILS. Any smaller sell WARNs. Inbound transfers from at least
``creator_sweep_fail_wallets`` (10) wallets totalling at least
``creator_sweep_fail_supply_pct`` (5) of supply FAIL. A smaller consolidation
(``creator_sweep_warn_wallets`` or ``creator_sweep_warn_supply_pct``) WARNs.
An unfinished walk is BLIND unless a FAIL is already proven. Fee-program
creators are watched together with the resolved launcher. An unresolved
launcher is BLIND.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.onchain.flow_scan import (
    load_transactions,
    program_events,
    read_supply,
    signature_entries,
    token_deltas,
)
from pumpgrok.tools.onchain.pump_events import TradeEvent
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks import CheckResult

_WEIGHT = Decimal(0)


def _blind(reason: str, thresholds: SafetyThresholds) -> CheckResult:
    return CheckResult(
        id="creator_flow",
        status="blind",
        value=None,
        threshold=_threshold(thresholds),
        weight=_WEIGHT,
        reason=reason,
    )


def _threshold(thresholds: SafetyThresholds) -> str:
    return (
        f"sell_fail>={thresholds.creator_sell_fail_supply_pct:g}% "
        f"sweep_fail>={thresholds.creator_sweep_fail_wallets:g} wallets "
        f"and >={thresholds.creator_sweep_fail_supply_pct:g}%"
    )


def _pct(part: int, supply: int) -> Decimal:
    return (Decimal(part) * Decimal(100)) / Decimal(supply)


def _measure(
    loaded: list[tuple[int, dict[str, Any]]],
    mint: str,
    watched: set[str],
    curve: str,
) -> tuple[int, set[str], int, int]:
    """Sell tokens, sweep sources, swept tokens, and undecodable event lines."""
    sold = 0
    event_sold = 0
    sources: set[str] = set()
    swept = 0
    bad = 0
    for _slot, tx in loaded:
        deltas = token_deltas(tx, mint)
        sold += sum(-delta for wallet, delta in deltas.items() if wallet in watched and delta < 0)
        inbound = sum(delta for wallet, delta in deltas.items() if wallet in watched and delta > 0)
        senders = [
            wallet
            for wallet, delta in deltas.items()
            if delta < 0 and wallet not in watched and wallet != curve
        ]
        if inbound > 0 and senders:
            sources.update(senders)
            swept += inbound
        events, undecodable = program_events(tx)
        bad += undecodable
        for event in events:
            if (
                isinstance(event, TradeEvent)
                and not event.is_buy
                and event.mint == mint
                and event.user in watched
            ):
                event_sold += event.token_amount
    return max(sold, event_sold), sources, swept, bad


def _sell_status(tokens: int, supply: int, thresholds: SafetyThresholds) -> str:
    if tokens <= 0:
        return "pass"
    share = _pct(tokens, supply)
    if share >= Decimal(str(thresholds.creator_sell_fail_supply_pct)):
        return "fail"
    return "warn"


def _sweep_status(wallets: int, tokens: int, supply: int, thresholds: SafetyThresholds) -> str:
    if wallets <= 0 or tokens <= 0:
        return "pass"
    share = _pct(tokens, supply)
    kill = wallets >= int(thresholds.creator_sweep_fail_wallets) and share >= Decimal(
        str(thresholds.creator_sweep_fail_supply_pct)
    )
    if kill:
        return "fail"
    warn = wallets >= int(thresholds.creator_sweep_warn_wallets) or share >= Decimal(
        str(thresholds.creator_sweep_warn_supply_pct)
    )
    if warn:
        return "warn"
    return "pass"


def _worst(left: str, right: str) -> str:
    rank = {"pass": 0, "warn": 1, "fail": 2}
    return left if rank[left] >= rank[right] else right


def _row(
    status: str,
    *,
    sold: int,
    sources: int,
    swept: int,
    supply: int,
    thresholds: SafetyThresholds,
) -> CheckResult:
    sell_pct = _pct(sold, supply) if supply else Decimal(0)
    sweep_pct = _pct(swept, supply) if supply else Decimal(0)
    return CheckResult(
        id="creator_flow",
        status=status,  # type: ignore[arg-type]
        value=float(max(sell_pct, sweep_pct)),
        threshold=_threshold(thresholds),
        weight=_WEIGHT,
        reason=(
            f"creator sold {sell_pct:.2f}% of supply; "
            f"sweep from {sources} wallets totalling {sweep_pct:.2f}%"
        ),
    )


def _score_creator(
    *,
    sold: int,
    sources: set[str],
    swept: int,
    bad: int,
    complete: bool,
    reason: str,
    supply: int,
    thresholds: SafetyThresholds,
) -> CheckResult:
    base = supply or 1
    sell_state = _sell_status(sold, base, thresholds) if supply or sold == 0 else "pass"
    sweep_state = (
        _sweep_status(len(sources), swept, base, thresholds) if supply or swept == 0 else "pass"
    )
    status = _worst(sell_state, sweep_state)
    if status != "fail" and (not complete or bad):
        fallback = reason or "creator history truncated"
        detail = f"undecodable program events={bad}" if bad else fallback
        return _blind(detail, thresholds)
    if sold == 0 and swept == 0:
        return CheckResult(
            id="creator_flow",
            status="pass",
            value=0.0,
            threshold=_threshold(thresholds),
            weight=_WEIGHT,
            reason="no creator sell and no consolidation since creation",
        )
    return _row(
        status,
        sold=sold,
        sources=len(sources),
        swept=swept,
        supply=supply,
        thresholds=thresholds,
    )


async def run_creator_flow_check(
    *,
    mint: str,
    curve_account: str,
    creator: str | None,
    launchers: list[str],
    unresolved: bool,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> CheckResult:
    """Score creator and launcher sells and inbound consolidation."""
    if unresolved:
        return _blind("fee program launcher unresolved", thresholds)
    if not creator:
        return _blind("creator unreadable", thresholds)
    watched = {creator, *launchers}
    limit = max(1, int(thresholds.flow_sig_page_limit))
    budget = max(1, int(thresholds.flow_sig_page_budget))
    entries, complete, reason = await signature_entries(rpc, mint, limit=limit, budget=budget)
    loaded: list[tuple[int, dict[str, object]]] = []
    if complete:
        loaded, complete, reason = await load_transactions(rpc, entries)
    sold, sources, swept, bad = _measure(loaded, mint, watched, curve_account)
    supply = 0
    if sold > 0 or swept > 0:
        found = await read_supply(rpc, mint)
        if found is None:
            return _blind("token supply was not readable", thresholds)
        supply = found
    return _score_creator(
        sold=sold,
        sources=sources,
        swept=swept,
        bad=bad,
        complete=complete,
        reason=reason,
        supply=supply,
        thresholds=thresholds,
    )
