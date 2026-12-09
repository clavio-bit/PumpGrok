"""Real SOL reserve drawdown from the peak since creation. Read-only.

The peak is the highest ``real_sol_reserves`` on a pump trade in the curve's
signature walk, or the current reserve when that is higher. Drawdown of at
least ``curve_drawdown_fail_pct`` (50) FAILS. From ``curve_drawdown_warn_pct``
(25) up to that FAILS line is a WARN. An unfinished walk is BLIND unless the
observed drop is already a FAIL. A drop from the reserve stored on the RISK
verdict uses the same fail percent and refuses approve and place.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.flow_scan import load_transactions, program_events, signature_entries
from pumpgrok.tools.onchain.pump_events import TradeEvent
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.safety.checks import CheckResult

_WEIGHT = Decimal(0)


@dataclass(frozen=True, slots=True)
class DrawdownRead:
    """The scored row plus the lamport reserves that produced it."""

    result: CheckResult
    current_lamports: int | None
    peak_lamports: int | None


def _threshold(thresholds: SafetyThresholds) -> str:
    return (
        f"warn>={thresholds.curve_drawdown_warn_pct:g}% "
        f"fail>={thresholds.curve_drawdown_fail_pct:g}%"
    )


def _blind(reason: str, thresholds: SafetyThresholds) -> DrawdownRead:
    return DrawdownRead(
        CheckResult(
            id="curve_drawdown",
            status="blind",
            value=None,
            threshold=_threshold(thresholds),
            weight=_WEIGHT,
            reason=reason,
        ),
        None,
        None,
    )


def _row(drop: Decimal, current: int, peak: int, thresholds: SafetyThresholds) -> DrawdownRead:
    fail_at = Decimal(str(thresholds.curve_drawdown_fail_pct))
    warn_at = Decimal(str(thresholds.curve_drawdown_warn_pct))
    status = "pass"
    if drop >= fail_at:
        status = "fail"
    elif drop >= warn_at:
        status = "warn"
    return DrawdownRead(
        CheckResult(
            id="curve_drawdown",
            status=status,  # type: ignore[arg-type]
            value=float(drop),
            threshold=_threshold(thresholds),
            weight=_WEIGHT,
            reason=f"curve drawdown {drop:.2f}% from peak {peak} to {current} lamports",
        ),
        current,
        peak,
    )


async def _current_reserve(rpc: RpcClient, curve_account: str) -> int | None:
    try:
        result = await rpc.call(
            "getAccountInfo",
            [curve_account, {"encoding": "base64"}],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    value = result.get("value") if isinstance(result, dict) else None
    data = value.get("data") if isinstance(value, dict) else None
    try:
        state = decode_curve_account_base64(data)
    except CurveDecodeError:
        return None
    if not state.quote_is_sol or state.real_sol_reserves_lamports <= 0:
        return None
    return state.real_sol_reserves_lamports


def _peak_from(
    loaded: list[tuple[int, dict[str, Any]]], mint: str, current: int
) -> tuple[int, int]:
    peak = current
    bad = 0
    for _slot, tx in loaded:
        events, undecodable = program_events(tx)
        bad += undecodable
        for event in events:
            higher = (
                isinstance(event, TradeEvent)
                and event.mint == mint
                and event.real_sol_reserves > peak
            )
            if higher and isinstance(event, TradeEvent):
                peak = event.real_sol_reserves
    return peak, bad


async def run_curve_drawdown_check(
    *,
    mint: str,
    curve_account: str,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> DrawdownRead:
    """Score the drop from the peak real SOL reserve to the live reserve."""
    current = await _current_reserve(rpc, curve_account)
    if current is None:
        return _blind("curve reserve unreadable", thresholds)
    limit = max(1, int(thresholds.flow_sig_page_limit))
    budget = max(1, int(thresholds.flow_sig_page_budget))
    entries, complete, reason = await signature_entries(
        rpc, curve_account, limit=limit, budget=budget
    )
    loaded, load_ok, load_reason = await load_transactions(rpc, entries)
    peak, bad = _peak_from(loaded, mint, current)
    drop = (Decimal(peak - current) * Decimal(100)) / Decimal(peak)
    scored = _row(drop, current, peak, thresholds)
    if scored.result.status == "fail":
        return scored
    if not complete or not load_ok or bad:
        detail = (
            reason
            or load_reason
            or (f"undecodable program events={bad}" if bad else "curve history truncated")
        )
        return _blind(detail, thresholds)
    return scored


def since_verdict_drop(stored: int | None, current: int | None) -> Decimal | None:
    """Percent drop from the reserve stored on the verdict. None when it cannot be scored."""
    if stored is None or current is None or stored <= 0 or current >= stored:
        return None
    return (Decimal(stored - current) * Decimal(100)) / Decimal(stored)


async def fresh_drawdown_problem(
    rpc: RpcClient,
    *,
    mint: str,
    curve_account: str,
    thresholds: SafetyThresholds,
    stored_lamports: int | None,
) -> str:
    """Empty when approve or place may proceed. Otherwise the refusal detail.

    A FAIL or BLIND on the fresh peak check refuses. A drop from the verdict
    reserve of at least the fail percent refuses even when the fresh peak
    check is only a WARN or a PASS.
    """
    read = await run_curve_drawdown_check(
        mint=mint, curve_account=curve_account, rpc=rpc, thresholds=thresholds
    )
    if read.result.status in ("fail", "blind"):
        return read.result.reason
    drop = since_verdict_drop(stored_lamports, read.current_lamports)
    fail_at = Decimal(str(thresholds.curve_drawdown_fail_pct))
    if drop is not None and drop >= fail_at:
        return f"drawdown since verdict {drop:.2f}% >= {fail_at:g}%"
    return ""
