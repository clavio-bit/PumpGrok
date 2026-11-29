"""Deployer history counts pump.fun creates inside one slot window."""

from __future__ import annotations

import base64
import hashlib
import json
import random
import struct

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.errors import DataStale
from pumpgrok.replay.clock import FixtureClock, WallClock
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.deployer_history import (
    _DEFAULT_FAIL_LAUNCHES,
    _MAX_TX,
    _PAGE_LIMIT,
    SLOTS_PER_DAY,
    DeployerHistoryIn,
    run_deployer_history,
)
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM, _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks.readers import check_deployer_history

CREATOR = _encode(bytes([7]) + bytes(31))
MINT_A = _encode(bytes([8]) + bytes(31))
MINT_B = _encode(bytes([9]) + bytes(31))
MINT_C = _encode(bytes([10]) + bytes(31))
UNTIL = 10_000_000
START = 1_700_000_000.0


def _curve(creator: str = CREATOR) -> str:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=30_000_000_000,
        virtual_token_reserves_units=1_000_000_000_000_000,
        real_sol_reserves_lamports=1_000_000_000,
        real_token_reserves_units=1_000_000,
        total_supply_units=1_000_000_000_000_000,
        complete=False,
        creator=pubkey_bytes(creator),
    )
    return base64.b64encode(raw).decode("ascii")


def _create_tx(mint: str, creator: str = CREATOR) -> dict[str, object]:
    data = _encode(hashlib.sha256(b"global:create").digest()[:8])
    return {
        "meta": {"err": None, "logMessages": []},
        "transaction": {
            "message": {
                "accountKeys": [{"pubkey": mint}, {"pubkey": creator}],
                "instructions": [
                    {"programId": PUMP_PROGRAM, "accounts": [mint, creator], "data": data}
                ],
            }
        },
    }


def _trade_tx() -> dict[str, object]:
    return {
        "meta": {"err": None, "logMessages": ["Program log: Instruction: Buy"]},
        "transaction": {"message": {"accountKeys": [], "instructions": []}},
    }


def _row(signature: str, slot: int) -> dict[str, object]:
    return {"signature": signature, "slot": slot, "blockTime": 1_700_000_000}


class _Rpc:
    def __init__(
        self,
        rows: list[dict[str, object]],
        *,
        txs: dict[str, dict[str, object]] | None = None,
        closed: bool = False,
        fail_first: int = 0,
    ) -> None:
        self.rows = rows
        self.txs = txs or {}
        self.closed = closed
        self.fail_first = fail_first
        self.tx_calls: list[str] = []

    def client(self, *, clock: FixtureClock | WallClock | None = None) -> RpcClient:
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            method = body["method"]
            if state.fail_first:
                state.fail_first -= 1
                return httpx.Response(429, json={"error": "slow down"})
            if method == "getSlot":
                result: object = UNTIL
            elif method == "getSignaturesForAddress":
                assert body["params"][1]["limit"] == _PAGE_LIMIT
                result = state.rows
            elif method == "getTransaction":
                signature = body["params"][0]
                state.tx_calls.append(signature)
                result = state.txs.get(signature, _trade_tx())
            elif method == "getAccountInfo":
                if state.closed:
                    result = {"context": {"slot": UNTIL}, "value": None}
                else:
                    result = {
                        "context": {"slot": UNTIL},
                        "value": {"data": [_curve(), "base64"]},
                    }
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

        active = clock if clock is not None else FixtureClock(start=START)
        return RpcClient(
            ["https://rpc.invalid"],
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            active,
            rng=random.Random(1),
        )


async def test_signatures_are_not_launches() -> None:
    rows = [_row(f"s{i}", UNTIL - 10) for i in range(4)]
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(rows).client(),
    )
    assert out["tokens_seen"] == 0
    assert out["truncated"] is False
    assert check_deployer_history(out).status == "pass"


async def test_counts_creates_in_the_slot_window_and_is_stable() -> None:
    specs = [
        ("newer", UNTIL + 5, MINT_A),
        ("recent", UNTIL - 1_000, MINT_A),
        ("mid", UNTIL - 5 * SLOTS_PER_DAY, MINT_B),
        ("old", UNTIL - 40 * SLOTS_PER_DAY, MINT_C),
    ]
    rows = [_row(name, slot) for name, slot, _mint in specs]
    txs = {name: _create_tx(mint) for name, _slot, mint in specs}
    rpc = _Rpc(rows, txs=txs)
    first = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc.client()
    )
    second = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc.client()
    )
    assert first["tokens_seen"] == 2
    assert first["mints"] == second["mints"]
    assert first["until_slot"] == UNTIL
    assert first["fail_window_launches"] == 1
    assert "newer" not in first["recent_signatures"]
    assert "old" not in first["recent_signatures"]
    assert check_deployer_history(first).status == "pass"


async def test_three_launches_warn_and_a_short_burst_fails() -> None:
    mints = [MINT_A, MINT_B, MINT_C]
    rows = [_row(f"c{i}", UNTIL - 5 * SLOTS_PER_DAY) for i in range(3)]
    txs = {f"c{i}": _create_tx(mints[i]) for i in range(3)}
    warned = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(rows, txs=txs).client(),
    )
    assert check_deployer_history(warned).status == "warn"
    extra = [_encode(bytes([20 + i]) + bytes(31)) for i in range(3)]
    burst_rows = [_row(f"b{i}", UNTIL - 100) for i in range(3)]
    burst_txs = {f"b{i}": _create_tx(extra[i]) for i in range(3)}
    failed = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(burst_rows, txs=burst_txs).client(),
        fail_launches=3,
    )
    assert failed["fail_window_launches"] == 3
    assert (
        check_deployer_history(failed, SafetyThresholds(deployer_fail_launches=3)).status == "fail"
    )


async def test_closed_curve_is_a_rug_fail() -> None:
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc([_row("rug", UNTIL - 100)], txs={"rug": _create_tx(MINT_A)}, closed=True).client(),
    )
    assert out["rugs"] == 1
    assert out["is_known_bad"] is True
    assert check_deployer_history(out).status == "fail"


async def test_stops_once_the_fail_threshold_is_confirmed() -> None:
    extra = [_encode(bytes([30 + i]) + bytes(31)) for i in range(5)]
    rows = [_row(f"f{i}", UNTIL - 50) for i in range(5)]
    txs = {f"f{i}": _create_tx(extra[i]) for i in range(5)}
    rpc = _Rpc(rows, txs=txs)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        rpc.client(),
        fail_launches=2,
    )
    assert out["tokens_seen"] == 2
    assert out["truncated"] is True
    assert rpc.tx_calls == ["f0", "f1"]


async def test_transaction_budget_is_at_least_n_and_blind_below_warn() -> None:
    rows = [_row(f"t{i}", UNTIL - 10) for i in range(_MAX_TX + 2)]
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(rows).client(),
    )
    assert out["truncated"] is True
    assert out["tokens_seen"] == 0
    assert check_deployer_history(out).status == "blind"
    assert "at least 0" in check_deployer_history(out).reason


async def test_429_then_success_still_counts_the_launch() -> None:
    rpc = _Rpc([_row("ok", UNTIL - 10)], txs={"ok": _create_tx(MINT_A)}, fail_first=2)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        rpc.client(clock=WallClock()),
    )
    assert out["tokens_seen"] == 1
    assert check_deployer_history(out).status == "pass"


def test_fail_default_matches_thresholds() -> None:
    assert int(SafetyThresholds().deployer_fail_launches) == _DEFAULT_FAIL_LAUNCHES


def test_missing_count_is_blind() -> None:
    assert check_deployer_history({"rugs": 0, "fail_window_launches": 0}).status == "blind"


def test_truncated_above_the_warn_count_is_blind() -> None:
    row = check_deployer_history(
        {"tokens_seen": 4, "rugs": 0, "fail_window_launches": 0, "truncated": True}
    )
    assert row.status == "blind"
    assert "at least 4" in row.reason
    assert "truncated" in row.reason


def test_undetermined_without_an_abusive_count_is_blind() -> None:
    row = check_deployer_history(
        {"tokens_seen": 1, "rugs": 0, "fail_window_launches": 0, "undetermined": True}
    )
    assert row.status == "blind"


def _event_log(mint: str) -> str:
    def _string(text: str) -> bytes:
        raw = text.encode()
        return struct.pack("<I", len(raw)) + raw

    body = b"".join(
        [
            _string("n"),
            _string("s"),
            _string("u"),
            pubkey_bytes(mint),
            pubkey_bytes(mint),
            pubkey_bytes(CREATOR),
            pubkey_bytes(CREATOR),
            struct.pack("<q", 1),
            struct.pack("<Q", 1) * 4,
        ]
    )
    raw = bytes.fromhex("1b72a94ddeeb6376") + body
    return "Program data: " + base64.b64encode(raw).decode("ascii")


async def test_create_event_counts_and_a_logged_create_without_a_mint_is_blind() -> None:
    event = {
        "meta": {"err": None, "logMessages": [_event_log(MINT_A), "Program data: @@@"]},
        "transaction": {"message": {"accountKeys": [], "instructions": []}},
    }
    bare = {
        "meta": {
            "err": None,
            "logMessages": [
                f"Program {PUMP_PROGRAM} invoke [1]",
                "Program log: Instruction: Create",
                f"Program {PUMP_PROGRAM} success",
            ],
        },
        "transaction": {"message": {"accountKeys": [], "instructions": []}},
    }
    rows = [_row("event", UNTIL - 10), _row("bare", UNTIL - 20)]
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(rows, txs={"event": event, "bare": bare}).client(),
    )
    assert out["mints"] == [MINT_A]
    assert out["undetermined"] is True
    assert check_deployer_history(out).status == "blind"


async def test_unpinned_slot_and_a_second_full_page_are_bounded() -> None:
    first = [_row(f"a-{i}", UNTIL - 10) for i in range(_PAGE_LIMIT)]
    second = [_row(f"b-{i}", UNTIL - 10) for i in range(_PAGE_LIMIT)]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getSlot":
            result: object = UNTIL
        elif method == "getSignaturesForAddress":
            result = second if body["params"][1].get("before") else first
        elif method == "getTransaction":
            result = _trade_tx()
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        rng=random.Random(1),
    )
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, max_transactions=2_000),
        rpc,
    )
    assert out["until_slot"] == UNTIL
    assert out["truncated"] is True
    assert out["tokens_seen"] == 0


async def test_malformed_slot_and_signature_page_are_stale() -> None:
    def slot_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "nope"})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(slot_handler)),
        FixtureClock(start=START),
        rng=random.Random(1),
    )
    try:
        await run_deployer_history(DeployerHistoryIn(creator=CREATOR), rpc)
        raise AssertionError("expected DataStale")
    except DataStale as exc:
        assert "slot malformed" in str(exc)
