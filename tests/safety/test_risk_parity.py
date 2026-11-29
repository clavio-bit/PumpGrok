"""Paper verdict caps and the operator risk-limits rows.

Source: ~/trading-desk/risk-limits.md, agreed 2026-11-13.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.adapter import OrderRequest
from pumpgrok.core.ids import IdFactory
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.risk.engine import STEP_IDS, RiskEngine
from pumpgrok.risk.limits import EngineLimits
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks import REQUIRED_IDS, CheckResult
from pumpgrok.tools.safety.checks.authority import check_freeze_authority, check_mint_authority
from pumpgrok.tools.safety.checks.honeypot import HoneypotProbe, run_honeypot_check
from pumpgrok.tools.safety.checks.readers import (
    check_liquidity_depth,
    check_token2022_extensions,
    check_top10_concentration,
)
from pumpgrok.tools.safety.checks.transfer_tax import TOKEN_2022_PROGRAM, run_transfer_tax_check
from pumpgrok.tools.safety.score_report import _apply_paper_caps, _kill_facts, _verdict


def _row(check_id: str, status: str) -> CheckResult:
    return CheckResult(
        id=check_id,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        weight=Decimal("0.1"),
        reason=f"{check_id} {status}",
    )


def _clean(
    bundler: str = "blind", deployer: str = "pass", extra: str = "pass"
) -> list[CheckResult]:
    return [
        _row("honeypot", extra),
        _row("lp_status", extra),
        _row("liquidity_depth", extra),
        _row("bundler_cluster", bundler),
        _row("deployer_history", deployer),
    ]


def test_bundler_blind_with_live_passes_is_conditional() -> None:
    assert _apply_paper_caps("CLEAR", _clean()) == "CONDITIONAL"


def test_bundler_blind_without_the_live_passes_is_kill() -> None:
    assert _apply_paper_caps("CLEAR", _clean(extra="blind")) == "KILL"
    assert _apply_paper_caps("CONDITIONAL", _clean(extra="fail")) == "KILL"


def test_bundler_fail_caps_clear_and_does_not_lift_kill() -> None:
    rows = _clean(bundler="fail")
    assert _apply_paper_caps("CLEAR", rows) == "CONDITIONAL"
    assert _apply_paper_caps("CONDITIONAL", rows) == "CONDITIONAL"
    assert _apply_paper_caps("KILL", rows) == "KILL"


def test_bundler_warn_does_not_cap() -> None:
    rows = _clean(bundler="warn")
    assert _apply_paper_caps("CLEAR", rows) == "CLEAR"
    assert _apply_paper_caps("KILL", rows) == "KILL"


def test_deployer_warn_blocks_clear() -> None:
    rows = _clean(bundler="pass", deployer="warn")
    assert _apply_paper_caps("CLEAR", rows) == "CONDITIONAL"
    assert _apply_paper_caps("KILL", rows) == "KILL"


def test_paid_provider_record_names_helius() -> None:
    text = Path(".planning/STATE.md").read_text(encoding="utf-8")
    assert "paid_rpc_provider: helius" in text


def test_liquidity_10x_fails_20x_warns_and_missing_size_is_blind() -> None:
    thresholds = SafetyThresholds()
    size = 1_000_000
    assert (
        check_liquidity_depth({"liquidity_lamports": 9 * size}, size, thresholds).status == "fail"
    )
    assert (
        check_liquidity_depth({"liquidity_lamports": 15 * size}, size, thresholds).status == "warn"
    )
    passed = check_liquidity_depth({"liquidity_lamports": 20 * size}, size, thresholds)
    assert passed.status == "pass"
    missing = check_liquidity_depth({"liquidity_lamports": 100 * size}, 0, thresholds)
    assert missing.status == "blind"
    assert "vacuous" not in missing.reason


def test_top10_20_warns_and_25_fails() -> None:
    thresholds = SafetyThresholds()
    assert check_top10_concentration({"top10_share": "0.19"}, thresholds).status == "pass"
    assert check_top10_concentration({"top10_share": "0.20"}, thresholds).status == "warn"
    assert check_top10_concentration({"top10_share": "0.25"}, thresholds).status == "fail"
    assert check_top10_concentration({}, thresholds).status == "blind"


def test_missing_authority_is_blind_and_a_live_one_kills() -> None:
    assert check_mint_authority({}).status == "blind"
    assert check_freeze_authority({}).status == "blind"
    assert check_mint_authority({"has_mint_authority": False}).status == "pass"
    frozen = check_freeze_authority({"has_freeze_authority": True})
    assert frozen.status == "fail"
    assert frozen.id in REQUIRED_IDS
    _unused, _advisory, failed = _kill_facts([frozen], advisory_active=False)
    assert _verdict(Decimal(100), bool(failed), SafetyThresholds()) == "KILL"


def test_dangerous_token2022_extension_fails_and_kills() -> None:
    row = check_token2022_extensions({"extensions": ["transferHook"]})
    assert row.status == "fail"
    assert row.id in REQUIRED_IDS
    _unused, _advisory, failed = _kill_facts([row], advisory_active=False)
    assert failed == ["token2022_extensions"]
    assert _verdict(Decimal(100), True, SafetyThresholds()) == "KILL"
    assert check_token2022_extensions({}).status == "blind"
    assert check_token2022_extensions({"extensions": []}).status == "pass"
    benign = check_token2022_extensions({"extensions": [{"extension": "metadataPointer"}]})
    assert benign.status == "pass"
    malformed = check_token2022_extensions({"extensions": [{"extension": "metadataPointer"}, 5]})
    assert malformed.status == "blind"
    unknown = check_token2022_extensions({"extensions": ["unknown_99"]})
    assert unknown.status == "blind"


def test_unscored_liquidity_is_blind() -> None:
    row = check_liquidity_depth({"unscored": True, "detail": "no pool"}, 1, SafetyThresholds())
    assert row.status == "blind"
    assert "no pool" in row.reason


def _tax_rpc(bps: int) -> RpcClient:
    account: dict[str, Any] = {
        "context": {"slot": 1},
        "value": {
            "owner": TOKEN_2022_PROGRAM,
            "data": {
                "program": "spl-token-2022",
                "parsed": {
                    "type": "mint",
                    "info": {
                        "decimals": 6,
                        "extensions": [
                            {
                                "extension": "transferFeeConfig",
                                "state": {
                                    "olderTransferFee": {
                                        "epoch": "0",
                                        "maximumFee": "1",
                                        "transferFeeBasisPoints": 0,
                                    },
                                    "newerTransferFee": {
                                        "epoch": "1",
                                        "maximumFee": "1",
                                        "transferFeeBasisPoints": bps,
                                    },
                                },
                            }
                        ],
                    },
                },
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        result: object = {"epoch": 10} if body["method"] == "getEpochInfo" else account
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=1_700_000_000),
        random.Random(1),
    )


async def test_transfer_tax_5_warns_and_10_fails() -> None:
    mint = "So11111111111111111111111111111111111111112"
    limits = SafetyThresholds()
    warn = await run_transfer_tax_check(mint=mint, rpc=_tax_rpc(500), thresholds=limits)
    fail = await run_transfer_tax_check(mint=mint, rpc=_tax_rpc(1000), thresholds=limits)
    ok = await run_transfer_tax_check(mint=mint, rpc=_tax_rpc(400), thresholds=limits)
    assert warn.result.status == "warn"
    assert fail.result.status == "fail"
    assert ok.result.status == "pass"
    assert fail.result.id in REQUIRED_IDS


async def test_honeypot_sell_impact_above_5_percent_warns_and_does_not_fail() -> None:
    assert EngineLimits().max_slippage_bps == 500
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        impact = "5.01" if calls["n"] == 2 else "0.1"
        return httpx.Response(
            200,
            json={
                "outAmount": "1000",
                "priceImpact": impact,
                "routePlan": [{"swapInfo": {"label": "amm"}, "percent": 100}],
            },
        )

    probe = HoneypotProbe(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        probe_lamports=20_000_000,
    )
    assert probe.max_slippage_bps == 500
    outcome = await run_honeypot_check(
        mint="So11111111111111111111111111111111111111112",
        metadata={"decimals": 6},
        probe=probe,
    )
    assert outcome.result.status == "pass"
    assert "position-size sell impact exceeds max slippage" in outcome.result.reason


_START = datetime(2026, 10, 21, tzinfo=UTC).timestamp()
_MINTS = tuple(f"So{i}{'1' * 40}"[:44] for i in range(1, 5))
_TICKET = "SOL-20260201-001"


def test_max_three_open_positions(tmp_path: Path) -> None:
    assert RiskBudget().max_open_positions == 3
    clock = FixtureClock(start=_START)
    store = LedgerStore(str(tmp_path / "ledger.sqlite"))
    store.set_meta("initial_equity_lamports", "10000000000")
    store.set_meta("source", "paper")
    ids = IdFactory(clock, random.Random(1))
    try:
        for mint in _MINTS[:3]:
            store.append(
                ts_utc=format_ts_utc(clock.now()),
                source="paper",
                correlation_id="parity",
                idempotency_key=f"pos-{mint}",
                type="PositionOpened",
                payload={
                    "source": "paper",
                    "mint": mint,
                    "price_entry": "0.00001",
                    "token_units": 1_000_000,
                    "cost_basis_lamports": 1_000_000,
                    "opened_ts_utc": format_ts_utc(clock.now()),
                    "symbol": "TST",
                    "creator": "Creator1111111111111111111111111111111111",
                    "ticket_id": _TICKET,
                    "score": "0.8",
                },
            )
        engine = RiskEngine(
            store=store,
            budget=RiskBudget(),
            ids=ids,
            clock=clock,
            autonomy="autonomous-paper",
            get_reserves=lambda _mint: (42_000_000_000, 1),
        )
        decision = engine.check(
            OrderRequest(
                ticket_id=_TICKET,
                mint=_MINTS[3],
                side="buy",
                decision_id=ids.ulid(),
                size_lamports=200_000_000,
                max_slippage_bps=50,
                approval_id=f"apr-{ids.ulid()}",
                correlation_id="parity",
            ),
            seat="bot-04-sniper",
        )
        assert decision.passed is False
        assert decision.reason == "max_open_positions"
        assert [row["id"] for row in decision.evaluated] == list(STEP_IDS)
    finally:
        store.close()
