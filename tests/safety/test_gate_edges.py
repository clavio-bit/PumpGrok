"""Branch coverage for the paper safety gates. Fixtures only. No live path."""

from __future__ import annotations

import asyncio
import base64
import json
import random
import struct
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.errors import DataStale
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.risk.safety_reports import record_safety_report
from pumpgrok.risk.verdicts import (
    VerdictError,
    parse_flags,
    parse_verdict_line,
    record_risk_verdict,
    verdict_line,
)
from pumpgrok.tools.onchain import flow_gate
from pumpgrok.tools.onchain.creator_flow import run_creator_flow_check
from pumpgrok.tools.onchain.curve_drawdown import run_curve_drawdown_check, since_verdict_drop
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.fee_creator import (
    LauncherResolution,
    _b64_data,
    _create_in_block,
    _fee_payer,
    _load_transaction,
    _oldest_signature,
    _scan_failed,
    classify_account,
    creator_kind,
    tx_creates_mint,
)
from pumpgrok.tools.onchain.flow_gate import _creator_of, assess_verdict_flow, flow_blocks
from pumpgrok.tools.onchain.funder_cluster import run_funder_cluster_check
from pumpgrok.tools.onchain.pumpswap_pda import _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety import score_report as score_report_mod
from pumpgrok.tools.safety.checks import CheckResult
from pumpgrok.tools.safety.checks.honeypot import (
    HoneypotProbe,
    _round_trip_points,
    resolve_probe_lamports,
)
from pumpgrok.tools.safety.checks.readers import check_lp_status
from pumpgrok.tools.safety.checks.transfer_tax import (
    _kind,
    _parse_fee,
    _parse_u64,
    _slot_of,
    _Undecodable,
    _view,
    run_transfer_tax_check,
)
from pumpgrok.tools.safety.score_report import (
    ScoreReportIn,
    _creator_on,
    _curve_state,
    _deployer_reading,
    _owner_history,
    _resolve_creator,
    _usable_creator,
    creator_wallets,
    run_score_report,
)

MINT = _encode(bytes([4]) + bytes(31))
CURVE = _encode(bytes([5]) + bytes(31))
CREATOR = _encode(bytes([9]) + bytes(31))
START = 1_700_000_000.0
BURN = "1nc1nerator11111111111111111111111111111111"
_GATO = json.loads(
    (
        Path(__file__).resolve().parents[1] / "fixtures" / "rpc" / "token2022" / "gato_mint.json"
    ).read_text(encoding="utf-8")
)["account"]


def _rpc(result_for: object) -> RpcClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        result = result_for(body) if callable(result_for) else result_for
        if result is Ellipsis:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )


def test_lp_status_covers_burn_creator_pool_and_unknown() -> None:
    non_sol = check_lp_status({"stage": "bonding_curve", "quote_is_sol": False})
    assert non_sol.value == "not_migrated"
    assert "unread" in check_lp_status({"stage": "bonding_curve"}).reason
    assert check_lp_status({"stage": "mystery"}).status == "blind"
    assert check_lp_status({"stage": "mystery", "detail": "down"}).reason == "down"
    burned = check_lp_status(
        {
            "stage": "pumpswap",
            "lp_mint_supply": 10,
            "pool_lp_supply": 10,
            "holders": [{"owner": BURN, "amount": 10}],
            "detail": "pool",
        }
    )
    assert burned.status == "pass" and burned.value == "burned"
    creator = check_lp_status(
        {
            "stage": "pumpswap",
            "lp_mint_supply": 10,
            "pool_lp_supply": 10,
            "creator": CREATOR,
            "holders": [{"owner": CREATOR, "amount": 10}],
        }
    )
    assert creator.status == "fail"
    other = check_lp_status(
        {
            "stage": "pumpswap",
            "lp_mint_supply": 10,
            "pool_lp_supply": 10,
            "holders": [{"owner": MINT, "amount": 10}],
        }
    )
    assert other.status == "blind"
    pool = check_lp_status(
        {
            "stage": "pumpswap",
            "lp_mint_supply": 4,
            "pool_lp_supply": 4,
            "pool": "pool-wallet",
            "holders": [{"owner": "pool-wallet", "amount": 4}],
        }
    )
    assert pool.status == "blind"
    assert check_lp_status({"stage": "pumpswap", "lp_mint_supply": True}).status == "blind"
    assert (
        check_lp_status({"stage": "pumpswap", "lp_mint_supply": 1, "pool_lp_supply": True}).status
        == "blind"
    )
    zero = check_lp_status(
        {"stage": "pumpswap", "lp_mint_supply": 0, "pool_lp_supply": 3, "detail": "gone"}
    )
    assert zero.value == "burned"
    empty = check_lp_status(
        {"stage": "pumpswap", "lp_mint_supply": 0, "pool_lp_supply": 0, "detail": "gone"}
    )
    assert empty.status == "blind"


def test_flow_blocks_and_verdict_reserve_round_trip(tmp_path: Path) -> None:
    warn = CheckResult(
        id="curve_drawdown", status="warn", weight=0, reason="drawdown 30%", value=30.0
    )
    failed = CheckResult(id="creator_flow", status="fail", weight=0, reason="sold", value=9.0)
    assert "caps CLEAR" in flow_blocks([warn], "CLEAR")
    assert flow_blocks([warn], "CONDITIONAL") == ""
    assert flow_blocks([failed], "CONDITIONAL").startswith("creator_flow")
    line = verdict_line(
        verdict="CONDITIONAL",
        mint=MINT,
        at="2026-12-09T00:00:00Z",
        expires="2026-12-10T00:00:00Z",
        flags=frozenset(),
        reserve_lamports=5_000_000_000,
    )
    parsed = parse_verdict_line(line)
    assert parsed is not None and parsed.reserve_lamports == 5_000_000_000
    assert parse_verdict_line(line + " extra") is None
    with pytest.raises(ValueError):
        parse_flags("fee_program_unresolved")
    with pytest.raises(ValueError):
        parse_flags("not-a-flag")
    clock = FixtureClock(START)
    store = LedgerStore(str(tmp_path / "ledger.sqlite"))
    try:
        with pytest.raises(VerdictError) as live:
            record_risk_verdict(
                store,
                mint=MINT,
                verdict="CLEAR",
                flags=frozenset(),
                at=clock.utc_iso(),
                expires=format_ts_utc(START + 10),
                seat="bot-02-risk",
                budget=RiskBudget(),
                mode="live",
            )
        assert live.value.reason == "live_refused"
        with pytest.raises(VerdictError) as short:
            record_risk_verdict(
                store,
                mint="short",
                verdict="KILL",
                flags=frozenset(),
                at=clock.utc_iso(),
                expires=format_ts_utc(START + 10),
                seat="bot-02-risk",
                budget=RiskBudget(),
            )
        assert short.value.reason == "bad_mint"
        record_safety_report(
            store,
            mint=MINT,
            at=clock.utc_iso(),
            fee_program_creator=False,
            fee_program_unresolved=False,
            creator_owner="system",
            budget=RiskBudget(),
        )
        stored = record_risk_verdict(
            store,
            mint=MINT,
            verdict="CLEAR",
            flags=frozenset(),
            at=clock.utc_iso(),
            expires=format_ts_utc(START + 10),
            seat="risk",
            budget=RiskBudget(),
            reserve_lamports=1_000,
        )
        assert "reserve_lamports=1000" in stored
    finally:
        store.close()


def test_since_verdict_drop_edges() -> None:
    assert since_verdict_drop(None, 1) is None
    assert since_verdict_drop(10, None) is None
    assert since_verdict_drop(0, 0) is None
    assert since_verdict_drop(5, 9) is None
    drop = since_verdict_drop(10, 4)
    assert drop is not None and drop == 60


async def test_small_creator_sell_warns_and_missing_creator_is_blind() -> None:
    supply = 1_000_000
    sold = supply // 50

    def answer(body: dict[str, object]) -> object:
        method = body["method"]
        if method == "getSignaturesForAddress":
            return [{"signature": "s", "slot": 1, "err": None}]
        if method == "getTransaction":
            return {
                "slot": 1,
                "meta": {
                    "err": None,
                    "logMessages": [],
                    "preTokenBalances": [
                        {"mint": MINT, "owner": CREATOR, "uiTokenAmount": {"amount": str(sold)}}
                    ],
                    "postTokenBalances": [
                        {"mint": MINT, "owner": CREATOR, "uiTokenAmount": {"amount": "0"}}
                    ],
                },
                "transaction": {"message": {"accountKeys": [], "instructions": []}},
            }
        if method == "getTokenSupply":
            return {"value": {"amount": str(supply), "decimals": 6}}
        return {"value": None}

    row = await run_creator_flow_check(
        mint=MINT,
        curve_account=CURVE,
        creator=CREATOR,
        launchers=[],
        unresolved=False,
        rpc=_rpc(answer),
        thresholds=SafetyThresholds(),
    )
    assert row.status == "warn"
    blind = await run_creator_flow_check(
        mint=MINT,
        curve_account=CURVE,
        creator=None,
        launchers=[],
        unresolved=False,
        rpc=_rpc({"value": None}),
        thresholds=SafetyThresholds(),
    )
    assert blind.status == "blind"
    unresolved = await run_creator_flow_check(
        mint=MINT,
        curve_account=CURVE,
        creator=CREATOR,
        launchers=[],
        unresolved=True,
        rpc=_rpc({"value": None}),
        thresholds=SafetyThresholds(),
    )
    assert "unresolved" in unresolved.reason


async def test_funder_with_no_inbound_passes_and_a_cap_is_blind() -> None:
    def empty(body: dict[str, object]) -> object:
        if body["method"] == "getSignaturesForAddress":
            return []
        return {"value": None}

    quiet = await run_funder_cluster_check(
        mint=MINT,
        curve_account=CURVE,
        creator=CREATOR,
        launchers=[],
        unresolved=False,
        rpc=_rpc(empty),
        thresholds=SafetyThresholds(),
    )
    assert quiet.status == "pass" and quiet.value == 0
    missing = await run_funder_cluster_check(
        mint=MINT,
        curve_account=CURVE,
        creator=None,
        launchers=[],
        unresolved=False,
        rpc=_rpc(empty),
        thresholds=SafetyThresholds(),
    )
    assert missing.status == "blind"


async def test_drawdown_warn_band_and_unreadable_curve() -> None:
    current = 7_000_000_000
    peak = 10_000_000_000
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=current + 30_000_000_000,
        virtual_token_reserves_units=1,
        real_sol_reserves_lamports=current,
        real_token_reserves_units=1,
        total_supply_units=1,
        complete=False,
        creator=pubkey_bytes(CREATOR),
    )
    curve = {
        "value": {
            "data": [base64.b64encode(raw).decode(), "base64"],
            "executable": False,
            "owner": "11111111111111111111111111111111",
        }
    }
    body = b"".join(
        [
            pubkey_bytes(MINT),
            struct.pack("<Q", 1),
            struct.pack("<Q", 1),
            b"\x01",
            pubkey_bytes(CREATOR),
            struct.pack("<q", 1),
            struct.pack("<Q", peak),
            struct.pack("<Q", 1),
            struct.pack("<Q", peak),
            struct.pack("<Q", 1),
            pubkey_bytes(CREATOR),
            struct.pack("<Q", 1) * 2,
            pubkey_bytes(CREATOR),
            struct.pack("<Q", 1) * 2,
            b"\x00",
            struct.pack("<Q", 0) * 3,
            struct.pack("<q", 1),
            struct.pack("<I", 3) + b"buy",
            b"\x00",
        ]
    )
    log = "Program data: " + base64.b64encode(bytes.fromhex("bddb7fd34ee661ee") + body).decode()

    def answer(payload: dict[str, object]) -> object:
        method = payload["method"]
        if method == "getAccountInfo":
            return curve
        if method == "getSignaturesForAddress":
            return [{"signature": "t", "slot": 1, "err": None}]
        if method == "getTransaction":
            return {"slot": 1, "meta": {"err": None, "logMessages": [log]}}
        return None

    read = await run_curve_drawdown_check(
        mint=MINT, curve_account=CURVE, rpc=_rpc(answer), thresholds=SafetyThresholds()
    )
    assert read.result.status == "warn"
    blind = await run_curve_drawdown_check(
        mint=MINT, curve_account=CURVE, rpc=_rpc(Ellipsis), thresholds=SafetyThresholds()
    )
    assert blind.result.status == "blind"


async def test_raw_token2022_account_without_a_fee_passes() -> None:
    def answer(body: dict[str, object]) -> object:
        if body["method"] == "getAccountInfo":
            return _GATO
        return {"value": None}

    out = await run_transfer_tax_check(mint=MINT, rpc=_rpc(answer), thresholds=SafetyThresholds())
    assert out.result.status == "pass"


async def test_verdict_flow_blinds_when_the_curve_cannot_be_read() -> None:
    problem, reserve = await assess_verdict_flow(
        _rpc(Ellipsis),
        mint=MINT,
        curve_account=CURVE,
        thresholds=SafetyThresholds(),
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        verdict="CLEAR",
        sig_page_limit=2,
        sig_page_budget=1,
    )
    assert problem
    assert reserve is None
    assert await _creator_of(_rpc(Ellipsis), CURVE) is None
    assert await _creator_of(_rpc({"value": {"data": ["AAAA", "base64"]}}), CURVE) is None


def test_transfer_fee_parser_rejects_bad_values() -> None:
    assert _parse_u64(True) is None
    assert _parse_u64(-1) is None
    assert _parse_u64("4") == 4
    assert _parse_u64("nope") is None
    with pytest.raises(_Undecodable):
        _parse_fee(["nope"])
    with pytest.raises(_Undecodable):
        _parse_fee({"epoch": 1, "maximumFee": 1, "transferFeeBasisPoints": 20_000})
    assert _slot_of({}) is None
    assert _slot_of({"context": {"slot": True}}) is None
    assert _slot_of({"context": {"slot": 7}}) == 7
    assert _kind(None, None) == "unknown"
    with pytest.raises(_Undecodable):
        _view({"value": None})
    with pytest.raises(_Undecodable):
        _view({"value": {"data": {"parsed": {"type": "account", "info": {"decimals": 6}}}}})
    with pytest.raises(_Undecodable):
        _view({"value": []})
    with pytest.raises(_Undecodable):
        _view({"value": {"data": []}})
    with pytest.raises(_Undecodable):
        _view({"value": {"data": {"parsed": []}}})
    with pytest.raises(_Undecodable):
        _view({"value": {"data": {"parsed": {"info": {}}}}})


def test_score_report_creator_helpers() -> None:
    assert _usable_creator("") is None
    assert _usable_creator("short") is None
    assert _creator_on(None, "creator") is None
    assert _creator_on({"creator": CREATOR, "coin_creator": "short"}, "nope", "creator") == CREATOR
    fees = _owner_history("fees")
    assert fees["fee_program_creator"] is True
    unresolved = _owner_history("fees", unresolved="rpc_error")
    assert unresolved["fee_program_unresolved"] is True
    assert creator_wallets(CREATOR, None, CREATOR, "") == [CREATOR]


async def test_fee_creator_walk_stops_on_bad_blocks_and_signature_pages() -> None:
    missing_tx, missing_why = await _create_in_block(_rpc(Ellipsis), 1, MINT)
    assert missing_tx is None and missing_why == "rpc_error"
    blank_tx, blank_why = await _create_in_block(_rpc(None), 1, MINT)
    assert blank_tx is None and blank_why == "rpc_error"
    empty_tx, empty_why = await _create_in_block(_rpc({"transactions": None}), 1, MINT)
    assert empty_tx is None and empty_why == "rpc_error"
    none_tx, none_why = await _create_in_block(_rpc({"transactions": []}), 1, MINT)
    assert none_tx is None and none_why == "missing"
    no_sig, no_why = await _oldest_signature(_rpc([]), MINT, page_limit=4, page_budget=1)
    assert no_sig is None and no_why == "no_signatures"
    bad_sig, bad_why = await _oldest_signature(_rpc(["nope"]), MINT, page_limit=4, page_budget=1)
    assert bad_sig is None and bad_why == "rpc_error"
    failed, failed_why = await _oldest_signature(
        _rpc([{"signature": "abc", "err": {"InstructionError": []}}]),
        MINT,
        page_limit=4,
        page_budget=1,
    )
    assert failed is None and failed_why == "no successful signature"
    found, found_why = await _oldest_signature(
        _rpc([{"signature": "abc", "slot": 1}]), MINT, page_limit=4, page_budget=1
    )
    assert found == "abc" and found_why == ""
    capped, cap_why = await _oldest_signature(
        _rpc([{"signature": "abc"}, {"signature": "def"}]),
        MINT,
        page_limit=1,
        page_budget=1,
    )
    assert capped is None and cap_why == "signature_cap"
    assert await _load_transaction(_rpc(None), "abc") is None
    assert await _load_transaction(_rpc(Ellipsis), "abc") is None
    program = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
    assert await creator_kind(_rpc(Ellipsis), CREATOR, program) == "unreadable"
    assert await creator_kind(_rpc("nope"), CREATOR, program) == "unreadable"


def test_fee_creator_account_shapes() -> None:
    assert classify_account("nope", "prog") == "unreadable"
    assert classify_account({"owner": "prog", "executable": "yes"}, "prog") == "unreadable"
    assert _fee_payer({}) is None
    assert _fee_payer({"transaction": {"message": {"accountKeys": []}}}) is None
    assert (
        _fee_payer({"transaction": {"message": {"accountKeys": [{"pubkey": CREATOR}]}}}) == CREATOR
    )
    assert _scan_failed({"rpc_errors": 1}) is True
    assert _scan_failed({"rpc_errors": 0, "truncated": False}) is False
    assert _b64_data({"data": ["!!!!", "base64"]}) is None
    assert _b64_data({"data": ""}) is None
    program = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
    raw = base64.b64encode(b"\x00" * 16).decode("ascii")
    other = classify_account(
        {"owner": program, "executable": False, "data": [raw, "base64"]}, program
    )
    assert other == "other"
    assert _fee_payer({"transaction": {"message": {"accountKeys": [CREATOR]}}}) == CREATOR
    assert _fee_payer({"transaction": {"message": {"accountKeys": [{"pubkey": ""}]}}}) is None
    assert tx_creates_mint({}, MINT) is False


async def test_paper_deployer_refuses_other_and_unresolved_fee_creators(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=30_000_000_000,
        virtual_token_reserves_units=1,
        real_sol_reserves_lamports=5_000_000_000,
        real_token_reserves_units=1,
        total_supply_units=1,
        complete=False,
        creator=pubkey_bytes(CREATOR),
    )
    curve = {
        "value": {
            "data": [base64.b64encode(raw).decode(), "base64"],
            "executable": False,
            "owner": "11111111111111111111111111111111",
        }
    }

    def answer(body: dict[str, object]) -> object:
        if body["method"] == "getAccountInfo":
            return curve
        if body["method"] == "getSignaturesForAddress":
            return []
        return {"value": None}

    async def other(*_args: object, **_kwargs: object) -> str:
        return "other"

    monkeypatch.setattr(score_report_mod, "creator_kind", other)
    payload = ScoreReportIn(mint=MINT, curve_account=CURVE, creator=CREATOR)
    other_row = await _deployer_reading(
        payload,
        _rpc(answer),
        SafetyThresholds(),
        CREATOR,
        index_base_url="https://mainnet.helius-rpc.com",
        mode="paper",
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        sig_page_limit=1,
        sig_page_budget=1,
    )
    assert other_row["creator_owner"] == "other"

    async def fees(*_args: object, **_kwargs: object) -> str:
        return "fees"

    async def unresolved(*_args: object, **_kwargs: object) -> LauncherResolution:
        return LauncherResolution(False, None, None, "rpc_error")

    monkeypatch.setattr(score_report_mod, "creator_kind", fees)
    monkeypatch.setattr(score_report_mod, "resolve_launcher", unresolved)
    fee_row = await _deployer_reading(
        payload,
        _rpc(answer),
        SafetyThresholds(),
        CREATOR,
        index_base_url="https://mainnet.helius-rpc.com",
        mode="paper",
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        sig_page_limit=1,
        sig_page_budget=1,
    )
    assert fee_row["fee_program_unresolved"] is True

    async def named(*_args: object, **_kwargs: object) -> str:
        return CREATOR

    monkeypatch.setattr(flow_gate, "_creator_of", named)
    monkeypatch.setattr(flow_gate, "creator_kind", fees)
    monkeypatch.setattr(flow_gate, "resolve_launcher", unresolved)
    problem, _reserve = await assess_verdict_flow(
        _rpc(answer),
        mint=MINT,
        curve_account=CURVE,
        thresholds=SafetyThresholds(),
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        verdict="CONDITIONAL",
        sig_page_limit=1,
        sig_page_budget=1,
    )
    assert "unresolved" in problem

    async def unread(*_args: object, **_kwargs: object) -> str:
        return "unreadable"

    monkeypatch.setattr(score_report_mod, "creator_kind", unread)
    unread_row = await _deployer_reading(
        payload,
        _rpc(answer),
        SafetyThresholds(),
        CREATOR,
        index_base_url="https://mainnet.helius-rpc.com",
        mode="paper",
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        sig_page_limit=1,
        sig_page_budget=1,
    )
    assert unread_row["creator_owner"] == "unreadable"
    assert await _curve_state(_rpc(Ellipsis), CURVE) is None
    assert (
        await _resolve_creator(ScoreReportIn(mint=MINT, curve_account=CURVE), _rpc(Ellipsis), None)
        is None
    )

    async def boom(*_args: object, **_kwargs: object) -> object:
        raise DataStale("flow history unreadable")

    monkeypatch.setattr(score_report_mod, "run_creator_flow_check", boom)
    killed = await run_score_report(
        ScoreReportIn(mint=MINT, curve_account=CURVE, creator=CREATOR, checks=["creator_flow"]),
        _rpc(Ellipsis),
    )
    assert killed["checks"][0]["status"] == "blind"
    assert killed["verdict_recommendation"] == "KILL"


async def test_resolved_fee_launcher_is_watched(monkeypatch: pytest.MonkeyPatch) -> None:
    async def named(*_args: object, **_kwargs: object) -> str:
        return CREATOR

    async def fees(*_args: object, **_kwargs: object) -> str:
        return "fees"

    async def resolved(*_args: object, **_kwargs: object) -> LauncherResolution:
        return LauncherResolution(True, CREATOR, {"fee_program_creator": True}, "")

    monkeypatch.setattr(flow_gate, "_creator_of", named)
    monkeypatch.setattr(flow_gate, "creator_kind", fees)
    monkeypatch.setattr(flow_gate, "resolve_launcher", resolved)

    def answer(body: dict[str, object]) -> object:
        if body["method"] == "getSignaturesForAddress":
            return []
        return {"value": None}

    problem, _reserve = await assess_verdict_flow(
        _rpc(answer),
        mint=MINT,
        curve_account=CURVE,
        thresholds=SafetyThresholds(),
        program_id="pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ",
        verdict="CONDITIONAL",
        sig_page_limit=1,
        sig_page_budget=1,
    )
    assert "unresolved" not in problem


def test_honeypot_size_and_impact_edges() -> None:
    assert _round_trip_points(0, 0) is None
    assert _round_trip_points(50, 100) == Decimal(50)
    priced = HoneypotProbe(
        client=httpx.AsyncClient(),
        bankroll_usdc=Decimal("100"),
        trade_fraction=Decimal("0.02"),
        sol_price_usdc=Decimal("100"),
    )
    assert asyncio.run(resolve_probe_lamports(priced)) == 20_000_000
    bare = HoneypotProbe(client=priced.client)
    assert asyncio.run(resolve_probe_lamports(bare)) is None
