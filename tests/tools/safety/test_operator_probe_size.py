"""Operator composition resolves one USDC probe size and scores liquidity with it.

This is the same ``build_operator_registry`` call ``serve`` / ``run`` use.
"""

from __future__ import annotations

import base64
import json
import random
from decimal import Decimal
from pathlib import Path

import httpx

from pumpgrok.config.settings import load_settings
from pumpgrok.core.bankroll import trade_lamports_from_usdc
from pumpgrok.core.ids import CorrelationId, IdFactory, bind_correlation
from pumpgrok.core.side_effect import SideEffect
from pumpgrok.core.units import LAMPORTS_PER_SOL
from pumpgrok.replay.clock import WallClock
from pumpgrok.tools import build_operator_registry
from pumpgrok.tools.market.sol_price import USDC_MINT
from pumpgrok.tools.onchain.curve_layout import CURVE_ACCOUNT_SIZE, encode_curve_fixture
from pumpgrok.tools.safety.score_report import ScoreReportIn

ROOT = Path(__file__).resolve().parents[3]
MINT = "So11111111111111111111111111111111111111112"
CURVE = "8" * 44
SOL_PRICE_USDC = 100
REAL_SOL_LAMPORTS = 30_000_000_000


def _curve() -> str:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=REAL_SOL_LAMPORTS,
        virtual_token_reserves_units=1_000_000_000_000_000,
        real_sol_reserves_lamports=REAL_SOL_LAMPORTS,
        real_token_reserves_units=970_000_000_000_000,
        total_supply_units=1_000_000_000_000_000,
        complete=False,
    )
    assert len(raw) == CURVE_ACCOUNT_SIZE
    return base64.b64encode(raw).decode("ascii")


def _quote(out_amount: str) -> dict[str, object]:
    return {
        "outAmount": out_amount,
        "priceImpact": "0.1",
        "routePlan": [{"swapInfo": {"label": "mock-amm"}, "percent": 100}],
    }


async def test_operator_liquidity_uses_the_resolved_usdc_size(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("PUMPGROK_RPC__ENDPOINTS", '["https://rpc.invalid"]')
    monkeypatch.delenv("PUMPGROK_SAFETY__HONEYPOT_PROBE_SOL", raising=False)
    settings = load_settings()
    buy_amounts: list[str] = []
    curve = _curve()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            output = request.url.params.get("outputMint")
            amount = request.url.params.get("amount", "")
            if output == USDC_MINT:
                assert amount == str(LAMPORTS_PER_SOL)
                body = _quote(str(SOL_PRICE_USDC * 1_000_000))
            else:
                buy_amounts.append(amount)
                body = _quote("1000")
            return httpx.Response(200, json=body)
        payload = json.loads(request.content.decode("utf-8"))
        method, params = payload["method"], payload["params"]
        if method == "getAccountInfo" and params[1].get("encoding") == "jsonParsed":
            result: object = {
                "context": {"slot": 11},
                "value": {
                    "data": {
                        "parsed": {
                            "info": {
                                "decimals": 6,
                                "supply": "1000",
                                "isInitialized": True,
                                "mintAuthority": None,
                                "freezeAuthority": None,
                                "extensions": [],
                            }
                        }
                    }
                },
            }
        elif method == "getAccountInfo":
            result = {"context": {"slot": 7}, "value": {"data": [curve, "base64"]}}
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    original = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return original(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    reg, manifests, client = build_operator_registry(
        data_dir=tmp_path / "desk",
        repo_root=ROOT,
        settings=settings,
        ledger_path=tmp_path / "ledger.sqlite",
        seed=settings.replay.seed,
    )
    try:
        factory_ids = IdFactory(WallClock(), random.Random(1))
        with bind_correlation(CorrelationId.new(factory_ids)):
            tool = reg.find(
                "safety.score_report",
                max_side_effect=SideEffect.READ,
                bot=manifests["bot-05-rug"],
            )
            out = await tool(
                ScoreReportIn(
                    mint=MINT,
                    curve_account=CURVE,
                    checks=["liquidity_depth", "honeypot"],
                )
            )
    finally:
        await client.aclose()

    expected = trade_lamports_from_usdc(
        bankroll_usdc=settings.risk.paper_bankroll_usdc,
        fraction=settings.risk.max_trade_fraction,
        sol_price_usdc=Decimal(SOL_PRICE_USDC),
    )
    assert expected is not None
    liquidity = next(row for row in out.checks if row.id == "liquidity_depth")
    honeypot = next(row for row in out.checks if row.id == "honeypot")
    assert liquidity.status == "pass"
    assert "vacuous" not in liquidity.reason
    assert f"{expected} lamports" in liquidity.reason
    assert buy_amounts[0] == str(expected)
    assert f"buyIn={expected}" in honeypot.reason
