"""Required honeypot check: quote-only Jupiter round trip (amendment 2026-11-13).

Paper only. The probe asks Jupiter Swap V2 for two order quotes and never
sends a taker or user public key. It never calls a build, execute, submit,
or signing endpoint.

The size is the USDC bankroll times the per-trade fraction, converted to
lamports with a live SOL/USDC quote, unless ``safety.honeypot_probe_sol``
overrides it. A missing price is BLIND. An explicit ``probe_lamports`` on
the probe (tests, or the override already converted) is used only when no
bankroll is set.
Leg one buys the mint with that much WSOL. Leg two sells the token
``outAmount`` back to WSOL.

A blind result on this required check forces KILL in ``safety.score_report``.
No sell route, or a sell ``outAmount`` that is missing or 0, is a fail, which
also forces KILL. No buy route is blind (the position cannot be entered).
Sell price impact above ``max_slippage_bps`` is a warning and does not fail
the check.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from pumpgrok.core.bankroll import trade_lamports_from_usdc
from pumpgrok.core.units import sol_to_lamports
from pumpgrok.tools.market.jupiter import QUOTE_URL, get_quote
from pumpgrok.tools.market.sol_price import read_sol_price_usdc
from pumpgrok.tools.safety.checks import CheckResult

WSOL_MINT = "So11111111111111111111111111111111111111112"
ORDER_PATH = "/swap/v2/order"
_BANNED_URL_MARKERS: tuple[str, ...] = (
    "/execute",
    "/build",
    "/submit",
    "taker=",
    "userpublickey=",
    "publickey=",
)
MAX_MINT_DECIMALS = 18
DEFAULT_SLIPPAGE_BPS = 50
# Operator risk-limits note, 2026-11-19: max slippage 5 percent.
DEFAULT_MAX_SLIPPAGE_BPS = 500
_RETAINED_QUANTUM = Decimal("0.00000001")
_WEIGHT = Decimal("0.15")
_IMPACT_WARNING = "warning: position-size sell impact exceeds max slippage"


@dataclass(frozen=True, slots=True)
class HoneypotProbe:
    """Quote client and the intended-position size in lamports."""

    client: httpx.AsyncClient
    probe_lamports: int = 0
    bankroll_usdc: Decimal | None = None
    trade_fraction: Decimal | None = None
    sol_price_usdc: Decimal | None = None
    max_slippage_bps: int = DEFAULT_MAX_SLIPPAGE_BPS
    slippage_bps: int = DEFAULT_SLIPPAGE_BPS
    quote_url: str = QUOTE_URL
    timeout_seconds: float = 12.0


@dataclass(frozen=True, slots=True)
class HoneypotOutcome:
    """The check row plus the evidence source the report should record."""

    result: CheckResult
    source: str


def order_quote_url_ok(url: str) -> bool:
    """True only for the HTTPS order endpoint, with no extra query or banned path."""
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.query or parts.fragment:
        return False
    path = parts.path.rstrip("/") or "/"
    if path != ORDER_PATH:
        return False
    lowered = url.lower()
    return not any(marker in lowered for marker in _BANNED_URL_MARKERS)


def intended_probe_lamports(
    *,
    max_trade_fraction: Decimal,
    paper_equity_sol: Decimal | None = None,
    override_sol: Decimal | None = None,
    bankroll_usdc: Decimal | None = None,
    sol_price_usdc: Decimal | None = None,
) -> int:
    """Lamports for the honeypot buy.

    ``override_sol`` wins when it is set. A USDC bankroll is converted at
    ``sol_price_usdc``; a missing price returns 0 (BLIND), and does not fall
    back to ``paper_equity_sol``. ``paper_equity_sol`` is used only when no
    bankroll is passed, for a caller that already chose a SOL equity.
    """
    if override_sol is not None:
        if override_sol <= 0:
            return 0
        return sol_to_lamports(override_sol)
    if bankroll_usdc is not None:
        sized = trade_lamports_from_usdc(
            bankroll_usdc=bankroll_usdc,
            fraction=max_trade_fraction,
            sol_price_usdc=sol_price_usdc,
        )
        return 0 if sized is None else sized
    if paper_equity_sol is None or paper_equity_sol <= 0 or max_trade_fraction <= 0:
        return 0
    return sol_to_lamports(paper_equity_sol * max_trade_fraction)


def mint_decimals(metadata: dict[str, Any] | None) -> int | None:
    """Decimals from a mint-metadata payload, or ``None`` when they cannot be read."""
    if not metadata:
        return None
    decimals = metadata.get("decimals")
    if isinstance(decimals, bool) or not isinstance(decimals, int):
        return None
    if not 0 <= decimals <= MAX_MINT_DECIMALS:
        return None
    return decimals


def _row(
    status: Literal["pass", "warn", "fail", "blind"],
    *,
    value: str | None,
    reason: str,
) -> CheckResult:
    return CheckResult(
        id="honeypot",
        status=status,
        value=value,
        threshold="sell outAmount>0",
        weight=_WEIGHT,
        reason=reason,
    )


def _blind(reason: str) -> CheckResult:
    return _row("blind", value=None, reason=reason)


def _outcome(result: CheckResult, source: str) -> HoneypotOutcome:
    return HoneypotOutcome(result=result, source=source)


def _route_labels(route_plan: Any) -> str:
    labels: list[str] = []
    if isinstance(route_plan, list):
        for hop in route_plan:
            if not isinstance(hop, dict):
                continue
            info = hop.get("swapInfo")
            if isinstance(info, dict):
                label = info.get("label")
                if isinstance(label, str) and label:
                    labels.append(label)
    return ",".join(labels) if labels else "none"


def _parse_out_amount(value: Any) -> int | None:
    """Non-negative integer raw units, or ``None`` when the field is malformed."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


# Jupiter's Pump.fun Amm route has returned priceImpact -100 while the
# round trip retained about 0.97. Points outside this band are an anomaly.
_IMPACT_MIN_POINTS = Decimal(-90)
_IMPACT_MAX_POINTS = Decimal(90)


def _reported_points(quote: dict[str, Any]) -> Decimal | None:
    """v2 ``priceImpact`` in percentage points, or None when the field is absent."""
    if "priceImpactRatio" not in quote or quote.get("priceImpactRatio") is None:
        return None
    ratio = quote.get("priceImpactRatio")
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float, str)):
        return None
    try:
        return Decimal(str(ratio)) * Decimal(100)
    except (ArithmeticError, InvalidOperation, ValueError):
        return None


def _points_in_range(points: Decimal | None) -> bool:
    if points is None:
        return False
    return _IMPACT_MIN_POINTS < points < _IMPACT_MAX_POINTS


def _impact_view(quote: dict[str, Any]) -> tuple[str, Decimal | None]:
    """Percentage-point text and absolute impact in basis points.

    ``get_quote`` stores v2 ``priceImpact`` (percentage points) as
    ``priceImpactRatio = priceImpact / 100``. Basis points are that ratio
    times 10_000. An out-of-range field is replaced by ``impactComputedPoints``
    when the caller stored one.
    """
    reported = _reported_points(quote)
    points = reported
    if not _points_in_range(reported):
        computed = quote.get("impactComputedPoints")
        if isinstance(computed, str):
            try:
                points = Decimal(computed)
            except (ArithmeticError, InvalidOperation, ValueError):
                points = None
    if points is None:
        return "unknown", None
    try:
        bps = abs(points) * Decimal(100)
    except (ArithmeticError, InvalidOperation, ValueError):
        return "unknown", None
    return format(points, "f"), bps


def _retained(sell_out: int, buy_in: int) -> str:
    """``sell_out / buy_in``, quantized to 8 decimal places."""
    if buy_in <= 0:
        return "undefined"
    ratio = (Decimal(sell_out) / Decimal(buy_in)).quantize(
        _RETAINED_QUANTUM, rounding=ROUND_HALF_UP
    )
    return format(ratio, "f")


def _evidence(
    *,
    buy_out: int,
    sell_out: int,
    buy_in: int,
    buy_quote: dict[str, Any],
    sell_quote: dict[str, Any],
    max_slippage_bps: int,
) -> str:
    impact, bps = _impact_view(sell_quote)
    anomaly = sell_quote.get("impactAnomaly")
    anomaly_text = f" priceImpactAnomaly={anomaly}" if isinstance(anomaly, str) else ""
    text = (
        f"buyOut={buy_out} sellOut={sell_out} buyIn={buy_in} priceImpact={impact} "
        f"retained={_retained(sell_out, buy_in)}{anomaly_text} "
        f"buyRoutes={_route_labels(buy_quote.get('routePlan'))} "
        f"sellRoutes={_route_labels(sell_quote.get('routePlan'))}"
    )
    if bps is not None and bps > Decimal(max_slippage_bps):
        return f"{text} {_IMPACT_WARNING}"
    return text


def _buy_token_out(quote: dict[str, Any]) -> int | CheckResult:
    """Raw token units from the buy leg, or a blind row when the leg cannot size a sell."""
    if quote.get("ok") is not True:
        return _blind("jupiter buy quote unavailable; required check is blind")
    if quote.get("noRoute") is True:
        return _blind("no buy route")
    if "outAmount" not in quote or quote.get("outAmount") is None:
        return _blind("jupiter buy quote outAmount is missing; required check is blind")
    out = _parse_out_amount(quote.get("outAmount"))
    if out is None:
        return _blind("jupiter buy quote outAmount is malformed; required check is blind")
    if out <= 0:
        return _blind("jupiter buy quote outAmount is 0; required check is blind")
    return out


def _sell_row(
    quote: dict[str, Any],
    *,
    buy_out: int,
    buy_in: int,
    buy_quote: dict[str, Any],
    max_slippage_bps: int,
) -> CheckResult:
    """Map the sell leg onto pass, fail, or blind."""
    if quote.get("ok") is not True:
        return _blind("jupiter sell quote unavailable; required check is blind")
    if quote.get("noRoute") is True:
        return _row(
            "fail",
            value=None,
            reason="jupiter sell route not found; honeypot suspected",
        )
    if "outAmount" not in quote or quote.get("outAmount") is None:
        return _row(
            "fail",
            value=None,
            reason="jupiter sell outAmount missing; honeypot suspected",
        )
    out = _parse_out_amount(quote.get("outAmount"))
    if out is None:
        return _blind("jupiter sell quote outAmount is malformed; required check is blind")
    evidence = _evidence(
        buy_out=buy_out,
        sell_out=out,
        buy_in=buy_in,
        buy_quote=buy_quote,
        sell_quote=quote,
        max_slippage_bps=max_slippage_bps,
    )
    if out <= 0:
        return _row(
            "fail",
            value="0",
            reason=f"jupiter sell outAmount is 0; honeypot suspected {evidence}",
        )
    return _row("pass", value=str(out), reason=f"jupiter sell route outAmount={out} {evidence}")


def _blocked(
    metadata: dict[str, Any] | None, probe: HoneypotProbe | None
) -> HoneypotOutcome | None:
    """Blind rows that are known before either quote is sent."""
    if mint_decimals(metadata) is None:
        return _outcome(_blind("mint decimals unreadable"), "solana_rpc")
    if probe is None:
        return _outcome(_blind("jupiter quote client unwired"), "unwired")
    if not order_quote_url_ok(probe.quote_url):
        return _outcome(_blind("jupiter quote url is not the order endpoint"), "unwired")
    return None


async def resolve_probe_lamports(probe: HoneypotProbe) -> int | None:
    """Positive lamports, or ``None`` when a required price is missing."""
    if probe.bankroll_usdc is not None:
        price = probe.sol_price_usdc
        if price is None:
            price = await read_sol_price_usdc(
                probe.client,
                quote_url=probe.quote_url,
                slippage_bps=probe.slippage_bps,
            )
        return trade_lamports_from_usdc(
            bankroll_usdc=probe.bankroll_usdc,
            fraction=probe.trade_fraction if probe.trade_fraction is not None else Decimal(0),
            sol_price_usdc=price,
        )
    if probe.probe_lamports > 0:
        return probe.probe_lamports
    return None


def _round_trip_points(sell_out: int, buy_in: int) -> Decimal | None:
    """Loss versus the SOL spent, in percentage points. Positive means less came back."""
    if buy_in <= 0:
        return None
    retained = Decimal(sell_out) / Decimal(buy_in)
    return (Decimal(1) - retained) * Decimal(100)


async def _reference_points(
    probe: HoneypotProbe, mint: str, sell_in: int, sell_out: int
) -> Decimal | None:
    """Impact of the sized sell versus a much smaller sell of the same mint."""
    tiny = max(1, sell_in // 1000)
    if tiny >= sell_in:
        return None
    quote = await _quote(probe, mint, WSOL_MINT, tiny)
    if quote.get("ok") is not True or quote.get("noRoute") is True:
        return None
    tiny_out = _parse_out_amount(quote.get("outAmount"))
    if tiny_out is None or tiny_out <= 0 or sell_out <= 0:
        return None
    size_price = Decimal(sell_out) / Decimal(sell_in)
    tiny_price = Decimal(tiny_out) / Decimal(tiny)
    if tiny_price <= 0:
        return None
    return (Decimal(1) - (size_price / tiny_price)) * Decimal(100)


async def _annotate_impact(
    probe: HoneypotProbe,
    mint: str,
    *,
    buy_in: int,
    sell_in: int,
    sell_out: int,
    sell: dict[str, Any],
) -> None:
    """Replace an out-of-range Jupiter impact with one computed from amounts."""
    reported = _reported_points(sell)
    if _points_in_range(reported):
        return
    computed = await _reference_points(probe, mint, sell_in, sell_out)
    if computed is None:
        computed = _round_trip_points(sell_out, buy_in)
    if computed is None:
        return
    sell["impactAnomaly"] = "missing" if reported is None else format(reported, "f")
    sell["impactComputedPoints"] = format(computed, "f")


async def _quote(
    probe: HoneypotProbe,
    input_mint: str,
    output_mint: str,
    amount: int,
) -> dict[str, Any]:
    return await get_quote(
        input_mint,
        output_mint,
        amount,
        probe.slippage_bps,
        probe.client,
        quote_url=probe.quote_url,
        timeout_seconds=probe.timeout_seconds,
    )


async def run_honeypot_check(
    *,
    mint: str,
    metadata: dict[str, Any] | None,
    probe: HoneypotProbe | None,
    size_lamports: int | None = None,
) -> HoneypotOutcome:
    """Quote a buy of the intended position, then a sell of the tokens received."""
    blocked = _blocked(metadata, probe)
    if blocked is not None:
        return blocked
    assert probe is not None
    lamports = size_lamports if size_lamports is not None and size_lamports > 0 else None
    if lamports is None:
        lamports = await resolve_probe_lamports(probe)
    if lamports is None or lamports <= 0:
        if probe.bankroll_usdc is not None:
            reason = "SOL/USDC price unavailable; honeypot size not invented"
        else:
            reason = "honeypot probe size is not a positive lamport amount"
        return _outcome(_blind(reason), "jupiter")
    buy = await _quote(probe, WSOL_MINT, mint, lamports)
    sized = _buy_token_out(buy)
    if isinstance(sized, CheckResult):
        return _outcome(sized, probe.quote_url)
    sell = await _quote(probe, mint, WSOL_MINT, sized)
    sold = _parse_out_amount(sell.get("outAmount"))
    if sell.get("ok") is True and sell.get("noRoute") is not True and sold is not None and sold > 0:
        await _annotate_impact(
            probe, mint, buy_in=lamports, sell_in=sized, sell_out=sold, sell=sell
        )
    return _outcome(
        _sell_row(
            sell,
            buy_out=sized,
            buy_in=lamports,
            buy_quote=buy,
            max_slippage_bps=probe.max_slippage_bps,
        ),
        probe.quote_url,
    )
