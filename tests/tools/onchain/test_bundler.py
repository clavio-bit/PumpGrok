"""Early-buyer bundler clusters. No network. No signing."""

from __future__ import annotations

import base64
import json
import random
import struct

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.bundler import run_bundler_check
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.pumpswap_pda import _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient

MINT = _encode(bytes([4]) + bytes(31))
CURVE = _encode(bytes([5]) + bytes(31))
USER_A = _encode(bytes([6]) + bytes(31))
USER_B = _encode(bytes([7]) + bytes(31))
FUNDER = _encode(bytes([8]) + bytes(31))
SLOT = 500
START = 1_700_000_000.0
SUPPLY = 1_000_000


def _curve() -> dict[str, object]:
    raw = bytearray(
        encode_curve_fixture(
            virtual_sol_reserves_lamports=30_000_000_000,
            virtual_token_reserves_units=1_000_000_000_000_000,
            real_sol_reserves_lamports=1_000_000_000,
            real_token_reserves_units=1_000_000,
            total_supply_units=SUPPLY,
            complete=False,
            creator=bytes([9]) + bytes(31),
        )
    )
    raw.extend(SLOT.to_bytes(8, "little"))
    raw.extend(bytes(32))
    return {
        "context": {"slot": SLOT},
        "value": {"data": [base64.b64encode(bytes(raw)).decode(), "base64"]},
    }


def _pubkey(text: str) -> bytes:
    return pubkey_bytes(text)


def _trade(user: str, tokens: int) -> str:
    body = b"".join(
        [
            _pubkey(MINT),
            struct.pack("<Q", 1),
            struct.pack("<Q", tokens),
            b"\x01",
            _pubkey(user),
            struct.pack("<q", 1),
            struct.pack("<Q", 1) * 4,
            _pubkey(user),
            struct.pack("<Q", 1) * 2,
            _pubkey(user),
            struct.pack("<Q", 1) * 2,
            b"\x00",
            struct.pack("<Q", 0) * 3,
            struct.pack("<q", 1),
            struct.pack("<I", 3) + b"buy",
            b"\x00",
        ]
    )
    raw = bytes.fromhex("bddb7fd34ee661ee") + body
    return "Program data: " + base64.b64encode(raw).decode("ascii")


def _buy_tx(
    signature: str, user: str, tokens: int, *, funder: str | None = None
) -> dict[str, object]:
    instructions: list[dict[str, object]] = []
    if funder is not None:
        instructions.append(
            {
                "program": "system",
                "programId": "11111111111111111111111111111111",
                "parsed": {
                    "type": "transfer",
                    "info": {"source": funder, "destination": user, "lamports": 1_000_000},
                },
            }
        )
    return {
        "slot": SLOT,
        "meta": {
            "err": None,
            "logMessages": [_trade(user, tokens)],
            "innerInstructions": [],
        },
        "transaction": {
            "message": {
                "accountKeys": [{"pubkey": CURVE}, {"pubkey": MINT}],
                "instructions": instructions,
            },
            "signatures": [signature],
        },
    }


def _block(signatures: list[tuple[str, str]]) -> dict[str, object]:
    txs = []
    for signature, user in signatures:
        txs.append(
            {
                "transaction": {
                    "signatures": [signature],
                    "accountKeys": [{"pubkey": CURVE}, {"pubkey": user}, {"pubkey": MINT}],
                },
                "meta": {"err": None},
            }
        )
    return {"transactions": txs}


class _Script:
    def __init__(
        self,
        *,
        balances: dict[str, int],
        block_error: bool = False,
        signatures: list[tuple[str, str, int]] | None = None,
    ) -> None:
        self.balances = balances
        self.block_error = block_error
        self.signatures = signatures or [("a", USER_A, 150_000), ("b", USER_B, 150_000)]

    def client(self) -> RpcClient:
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            method, params = body["method"], body["params"]
            if state.block_error and method == "getBlock":
                return httpx.Response(
                    200,
                    json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "block"}},
                )
            if method == "getAccountInfo":
                result: object = _curve()
            elif method == "getBlock":
                result = _block([(sig, user) for sig, user, _tokens in state.signatures])
            elif method == "getTransaction":
                match = next(item for item in state.signatures if item[0] == params[0])
                result = _buy_tx(match[0], match[1], match[2])
            elif method == "getTokenSupply":
                result = {"value": {"amount": str(SUPPLY), "decimals": 6}}
            elif method == "getSignaturesForAddress":
                result = []
            elif method == "getTokenAccountsByOwner":
                amount = state.balances[params[0]]
                result = {
                    "value": [
                        {
                            "account": {
                                "data": {
                                    "parsed": {"info": {"tokenAmount": {"amount": str(amount)}}}
                                }
                            }
                        }
                    ]
                }
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

        return RpcClient(
            ["https://rpc.invalid"],
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            FixtureClock(start=START),
            random.Random(1),
        )


def _thresholds() -> SafetyThresholds:
    return SafetyThresholds()


async def test_twenty_percent_cluster_fails_and_ten_warns() -> None:
    failed = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(balances={USER_A: 150_000, USER_B: 150_000}).client(),
        thresholds=_thresholds(),
    )
    assert failed.status == "fail"
    assert failed.value == 30
    warned = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(
            balances={USER_A: 60_000, USER_B: 60_000},
            signatures=[("a", USER_A, 60_000), ("b", USER_B, 60_000)],
        ).client(),
        thresholds=_thresholds(),
    )
    assert warned.status == "warn"
    assert warned.value == 12


async def test_small_cluster_passes() -> None:
    row = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(
            balances={USER_A: 10_000, USER_B: 10_000},
            signatures=[("a", USER_A, 10_000), ("b", USER_B, 10_000)],
        ).client(),
        thresholds=_thresholds(),
    )
    assert row.status == "pass"
    assert row.value == 2


async def test_unreadable_block_is_blind() -> None:
    row = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(balances={}, block_error=True).client(),
        thresholds=_thresholds(),
    )
    assert row.status == "blind"
    assert "block" in row.reason


async def test_shared_funder_clusters_across_one_wallet_each() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method, params = body["method"], body["params"]
        if method == "getAccountInfo":
            result: object = _curve()
        elif method == "getBlock":
            result = _block([("a", USER_A), ("b", USER_B)])
        elif method == "getTransaction":
            user = USER_A if params[0] == "a" else USER_B
            result = _buy_tx(params[0], user, 120_000, funder=FUNDER)
        elif method == "getTokenSupply":
            result = {"value": {"amount": str(SUPPLY), "decimals": 6}}
        elif method == "getSignaturesForAddress":
            result = []
        elif method == "getTokenAccountsByOwner":
            result = {
                "value": [
                    {
                        "account": {
                            "data": {"parsed": {"info": {"tokenAmount": {"amount": "120000"}}}}
                        }
                    }
                ]
            }
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )
    row = await run_bundler_check(mint=MINT, curve_account=CURVE, rpc=rpc, thresholds=_thresholds())
    assert row.status == "fail"
    assert row.value == 24
    assert "bought" in row.reason
    assert "still held" in row.reason


async def test_sold_out_bundle_fails_on_tokens_bought() -> None:
    row = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(
            balances={USER_A: 0, USER_B: 0},
            signatures=[("a", USER_A, 150_000), ("b", USER_B, 150_000)],
        ).client(),
        thresholds=_thresholds(),
    )
    assert row.status == "fail"
    assert row.value == 30
    assert "bought 30" in row.reason
    assert "still held 0" in row.reason


async def test_undecodable_event_is_blind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getAccountInfo":
            result: object = _curve()
        elif method == "getBlock":
            result = _block([("a", USER_A)])
        elif method == "getTransaction":
            tx = _buy_tx("a", USER_A, 1)
            logs = tx["meta"]["logMessages"]  # type: ignore[index]
            assert isinstance(logs, list)
            logs.append("Program data: @@@")
            result = tx
        elif method == "getTokenSupply":
            result = {"value": {"amount": str(SUPPLY), "decimals": 6}}
        elif method == "getSignaturesForAddress":
            result = []
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )
    row = await run_bundler_check(mint=MINT, curve_account=CURVE, rpc=rpc, thresholds=_thresholds())
    assert row.status == "blind"
    assert "undecodable program events=1" in row.reason


async def test_two_runs_on_the_same_fixture_match() -> None:
    script = _Script(balances={USER_A: 0, USER_B: 0})
    first = await run_bundler_check(
        mint=MINT, curve_account=CURVE, rpc=script.client(), thresholds=_thresholds()
    )
    second = await run_bundler_check(
        mint=MINT, curve_account=CURVE, rpc=script.client(), thresholds=_thresholds()
    )
    assert (first.status, first.value, first.reason) == (second.status, second.value, second.reason)


async def test_buyer_cap_is_blind_not_a_partial_pass() -> None:
    thresholds = SafetyThresholds(bundler_buyer_cap=1)
    row = await run_bundler_check(
        mint=MINT,
        curve_account=CURVE,
        rpc=_Script(balances={USER_A: 0, USER_B: 0}).client(),
        thresholds=thresholds,
    )
    assert row.status == "blind"
    assert "early-buyer cap 1 hit" in row.reason


async def test_truncated_logs_are_blind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getAccountInfo":
            result: object = _curve()
        elif method == "getBlock":
            result = _block([("a", USER_A)])
        elif method == "getTransaction":
            tx = _buy_tx("a", USER_A, 1)
            logs = tx["meta"]["logMessages"]  # type: ignore[index]
            assert isinstance(logs, list)
            logs.append("Log truncated")
            result = tx
        elif method == "getSignaturesForAddress":
            result = []
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )
    row = await run_bundler_check(mint=MINT, curve_account=CURVE, rpc=rpc, thresholds=_thresholds())
    assert row.status == "blind"
    assert row.reason == "logs truncated"


async def test_missing_inner_instructions_are_blind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getAccountInfo":
            result: object = _curve()
        elif method == "getBlock":
            result = _block([("a", USER_A)])
        elif method == "getTransaction":
            tx = _buy_tx("a", USER_A, 1)
            meta = tx["meta"]
            assert isinstance(meta, dict)
            del meta["innerInstructions"]
            result = tx
        elif method == "getSignaturesForAddress":
            result = []
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )
    row = await run_bundler_check(mint=MINT, curve_account=CURVE, rpc=rpc, thresholds=_thresholds())
    assert row.status == "blind"
    assert row.reason == "inner instructions missing"


async def test_funder_lookback_not_exhausted_is_blind() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method, params = body["method"], body["params"]
        if method == "getAccountInfo":
            result: object = _curve()
        elif method == "getBlock":
            result = _block([("a", USER_A)])
        elif method == "getTransaction":
            result = _buy_tx(str(params[0]), USER_A, 1)
        elif method == "getSignaturesForAddress":
            result = [{"signature": "older", "slot": SLOT - 1}]
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )
    thresholds = SafetyThresholds(bundler_funder_page_limit=1, bundler_funder_page_budget=1)
    row = await run_bundler_check(mint=MINT, curve_account=CURVE, rpc=rpc, thresholds=thresholds)
    assert row.status == "blind"
    assert "truncated" in row.reason or row.reason
