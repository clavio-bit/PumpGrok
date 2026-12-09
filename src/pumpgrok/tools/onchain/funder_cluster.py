"""Wallets funded by the creator's first SOL source. Read-only. No signing.

The funder is the earliest system-transfer source into the creator. Holders
and early buyers funded by that wallet form one cluster. Their bought share
of supply WARNs at ``funder_cluster_warn_supply_pct`` (5) and FAILS at
``funder_cluster_fail_supply_pct`` (10). A truncated walk, a wallet cap, or
an unreadable funder is BLIND and never a pass. No inbound SOL on a finished
walk is a pass at zero.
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
    system_transfers,
    token_deltas,
)
from pumpgrok.tools.onchain.pump_events import TradeEvent
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks import CheckResult

_WEIGHT = Decimal(0)


def _blind(reason: str, thresholds: SafetyThresholds) -> CheckResult:
    return CheckResult(
        id="funder_cluster",
        status="blind",
        value=None,
        threshold=_threshold(thresholds),
        weight=_WEIGHT,
        reason=reason,
    )


def _threshold(thresholds: SafetyThresholds) -> str:
    return (
        f"warn>={thresholds.funder_cluster_warn_supply_pct:g}% "
        f"fail>={thresholds.funder_cluster_fail_supply_pct:g}%"
    )


def _earliest_funder(loaded: list[tuple[int, dict[str, Any]]], creator: str) -> str | None:
    best: tuple[int, str] | None = None
    for slot, tx in loaded:
        for source, dest in system_transfers(tx):
            if dest != creator or source == creator:
                continue
            if best is None or slot < best[0]:
                best = (slot, source)
    return None if best is None else best[1]


def _bought(
    loaded: list[tuple[int, dict[str, Any]]],
    mint: str,
    watched: set[str],
    curve: str,
) -> tuple[dict[str, int], int]:
    """Wallet to tokens bought, plus undecodable event lines."""
    trades: dict[str, int] = {}
    deltas_in: dict[str, int] = {}
    bad = 0
    for _slot, tx in loaded:
        events, undecodable = program_events(tx)
        bad += undecodable
        for event in events:
            bought_here = (
                isinstance(event, TradeEvent)
                and event.is_buy
                and event.mint == mint
                and bool(event.user)
                and event.user not in watched
            )
            if bought_here and isinstance(event, TradeEvent):
                trades[event.user] = trades.get(event.user, 0) + event.token_amount
        for wallet, delta in token_deltas(tx, mint).items():
            if delta > 0 and wallet not in watched and wallet != curve:
                deltas_in[wallet] = deltas_in.get(wallet, 0) + delta
    bought = dict(trades)
    for wallet, amount in deltas_in.items():
        if wallet not in bought:
            bought[wallet] = amount
    return bought, bad


async def _funded_by(
    rpc: RpcClient,
    wallet: str,
    funder: str,
    *,
    limit: int,
    budget: int,
) -> bool | None:
    """True when ``funder`` paid ``wallet``. None when the lookback did not finish."""
    entries, complete, _reason = await signature_entries(rpc, wallet, limit=limit, budget=budget)
    loaded, load_ok, _gap = await load_transactions(rpc, entries)
    for _slot, tx in loaded:
        if isinstance(tx, dict) and (funder, wallet) in system_transfers(tx):
            return True
    if not complete or not load_ok:
        return None
    return False


def _status_row(
    share: Decimal, wallets: int, thresholds: SafetyThresholds, funder: str
) -> CheckResult:
    fail_at = Decimal(str(thresholds.funder_cluster_fail_supply_pct))
    warn_at = Decimal(str(thresholds.funder_cluster_warn_supply_pct))
    status = "pass"
    if share >= fail_at:
        status = "fail"
    elif share >= warn_at:
        status = "warn"
    return CheckResult(
        id="funder_cluster",
        status=status,  # type: ignore[arg-type]
        value=float(share),
        threshold=_threshold(thresholds),
        weight=_WEIGHT,
        reason=f"funder {funder} cluster bought {share:.2f}% across {wallets} wallets",
    )


async def _cluster_tokens(
    rpc: RpcClient,
    bought: dict[str, int],
    funder: str,
    *,
    limit: int,
    budget: int,
) -> tuple[int, int] | str:
    """Cluster tokens and member count, or a blind reason."""
    clustered = 0
    members = 0
    for wallet, tokens in bought.items():
        funded = await _funded_by(rpc, wallet, funder, limit=limit, budget=budget)
        if funded is None:
            return f"funder lookback for {wallet} was not exhausted"
        if funded:
            clustered += tokens
            members += 1
    return clustered, members


def _no_funder(thresholds: SafetyThresholds) -> CheckResult:
    return CheckResult(
        id="funder_cluster",
        status="pass",
        value=0.0,
        threshold=_threshold(thresholds),
        weight=_WEIGHT,
        reason="no SOL funder in the creator history",
    )


def _buyer_blind(
    bought: dict[str, int],
    *,
    bad: int,
    mint_done: bool,
    mint_ok: bool,
    mint_reason: str,
    mint_gap: str,
    cap: int,
    thresholds: SafetyThresholds,
) -> CheckResult | None:
    if len(bought) <= cap and not bad and mint_done and mint_ok:
        return None
    detail = mint_reason or mint_gap or "buyer window was truncated"
    if bad:
        detail = f"undecodable program events={bad}"
    if len(bought) > cap:
        detail = f"buyer cap {cap} reached before the cluster could be ruled out"
    return _blind(detail, thresholds)


async def _score_buyers(
    rpc: RpcClient,
    *,
    mint: str,
    bought: dict[str, int],
    funder: str,
    thresholds: SafetyThresholds,
) -> CheckResult:
    page_limit = max(1, int(thresholds.funder_page_limit))
    page_budget = max(1, int(thresholds.funder_page_budget))
    counted = await _cluster_tokens(rpc, bought, funder, limit=page_limit, budget=page_budget)
    if isinstance(counted, str):
        return _blind(counted, thresholds)
    clustered, members = counted
    if clustered <= 0:
        return _status_row(Decimal(0), 0, thresholds, funder)
    supply = await read_supply(rpc, mint)
    if supply is None:
        return _blind("token supply was not readable", thresholds)
    share = (Decimal(clustered) * Decimal(100)) / Decimal(supply)
    return _status_row(share, members, thresholds, funder)


async def run_funder_cluster_check(
    *,
    mint: str,
    curve_account: str,
    creator: str | None,
    launchers: list[str],
    unresolved: bool,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> CheckResult:
    """Score supply bought by wallets that share the creator's SOL funder."""
    if unresolved:
        return _blind("fee program launcher unresolved", thresholds)
    if not creator:
        return _blind("creator unreadable", thresholds)
    limit = max(1, int(thresholds.flow_sig_page_limit))
    budget = max(1, int(thresholds.flow_sig_page_budget))
    entries, complete, reason = await signature_entries(rpc, creator, limit=limit, budget=budget)
    loaded, load_ok, load_reason = await load_transactions(rpc, entries)
    if not complete or not load_ok:
        return _blind(reason or load_reason or "creator funding history truncated", thresholds)
    funder = _earliest_funder(loaded, creator)
    if funder is None:
        return _no_funder(thresholds)
    mint_entries, mint_done, mint_reason = await signature_entries(
        rpc, mint, limit=limit, budget=budget
    )
    mint_loaded, mint_ok, mint_gap = await load_transactions(rpc, mint_entries)
    watched = {creator, *launchers, funder}
    bought, bad = _bought(mint_loaded, mint, watched, curve_account)
    cap = max(1, int(thresholds.funder_wallet_cap))
    blocked = _buyer_blind(
        bought,
        bad=bad,
        mint_done=mint_done,
        mint_ok=mint_ok,
        mint_reason=mint_reason,
        mint_gap=mint_gap,
        cap=cap,
        thresholds=thresholds,
    )
    if blocked is not None:
        return blocked
    return await _score_buyers(rpc, mint=mint, bought=bought, funder=funder, thresholds=thresholds)
