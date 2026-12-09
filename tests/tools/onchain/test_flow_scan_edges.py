"""Parser edges for the budget-bounded flow walk. No network."""

from __future__ import annotations

import random

import httpx

from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.flow_scan import (
    account_keys,
    load_transactions,
    log_gap,
    program_events,
    read_supply,
    signature_entries,
    system_transfers,
    token_deltas,
)
from pumpgrok.tools.onchain.rpc import RpcClient

START = 1_700_000_000.0


def _rpc(handler: object) -> RpcClient:
    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),  # type: ignore[arg-type]
        FixtureClock(start=START),
        random.Random(1),
    )


def test_account_keys_and_logs_and_transfers_cover_the_malformed_shapes() -> None:
    assert account_keys({}) == []
    assert account_keys({"transaction": {"message": {"accountKeys": "nope"}}}) == []
    assert account_keys(
        {"transaction": {"message": {"accountKeys": ["A", {"pubkey": "B"}, {"no": 1}]}}}
    ) == ["A", "B"]
    assert log_gap({}) == "transaction meta missing"
    assert log_gap({"meta": {}}) == "transaction logs missing"
    assert log_gap({"meta": {"logMessages": ["Log truncated"]}}) == "logs truncated"
    assert log_gap({"meta": {"logMessages": ["ok"]}}) is None
    assert system_transfers({}) == []
    moved = system_transfers(
        {
            "transaction": {
                "message": {
                    "instructions": [
                        {"program": "system", "parsed": "nope"},
                        {"program": "system", "parsed": {"type": "transfer", "info": "nope"}},
                        {
                            "programId": "11111111111111111111111111111111",
                            "parsed": {
                                "type": "transfer",
                                "info": {"source": "A", "destination": "B"},
                            },
                        },
                        {"program": "token", "parsed": {"type": "transfer", "info": {}}},
                    ]
                }
            },
            "meta": {
                "innerInstructions": [
                    "skip",
                    {"instructions": [{"program": "system", "parsed": {"type": "other"}}]},
                ]
            },
        }
    )
    assert moved == [("A", "B")]
    assert token_deltas({}, "mint") == {}
    deltas = token_deltas(
        {
            "transaction": {"message": {"accountKeys": ["owner-by-index"]}},
            "meta": {
                "preTokenBalances": [
                    {"mint": "other", "owner": "Z", "uiTokenAmount": {"amount": "1"}},
                    {"mint": "mint", "uiTokenAmount": {"amount": "3"}, "accountIndex": 0},
                    {"mint": "mint", "owner": "bad", "uiTokenAmount": {"amount": "nope"}},
                    "skip",
                ],
                "postTokenBalances": [
                    {"mint": "mint", "owner": "owner-by-index", "uiTokenAmount": {"amount": "1"}},
                ],
            },
        },
        "mint",
    )
    assert deltas["owner-by-index"] == -2
    events, bad = program_events({"meta": {"logMessages": ["note", "Program data: @@@", 7]}})
    assert events == []
    assert bad == 1
    assert program_events({}) == ([], 0)


async def test_signature_walk_stops_on_errors_caps_and_gaps() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = __import__("json").loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getSignaturesForAddress" and calls["n"] == 1:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}})
        if method == "getSignaturesForAddress":
            page = [
                {"signature": "s1", "slot": 2},
                {"signature": "s1", "slot": 1},
                "skip",
            ]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": page})
        if method == "getTransaction" and body["params"][0] == "s1":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "result": {"meta": {"err": {"x": 1}, "logMessages": []}},
                },
            )
        if method == "getTokenSupply":
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": {"amount": "0"}}}
            )
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": None})

    rpc = _rpc(handler)
    empty, done, reason = await signature_entries(rpc, "addr", limit=2, budget=1)
    assert empty == [] and done is False and reason == "rpc_error"
    found, finished, why = await signature_entries(rpc, "addr", limit=2, budget=1)
    assert finished is False and why == "signature_cap"
    assert found
    loaded, ok, gap = await load_transactions(rpc, [{"signature": "s1", "slot": 2, "err": None}])
    assert loaded == [] and ok is True and gap == ""
    missing, bad, detail = await load_transactions(rpc, [{"signature": "missing", "slot": False}])
    assert missing == [] and bad is False and detail == "rpc_error"
    assert await read_supply(rpc, "mint") is None


async def test_load_stops_on_a_truncated_log() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "result": {"slot": 1, "meta": {"err": None, "logMessages": ["Log truncated"]}},
            },
        )

    loaded, ok, gap = await load_transactions(
        _rpc(handler), [{"signature": "s", "slot": 1, "err": None}]
    )
    assert loaded == [] and ok is False and gap == "logs truncated"
