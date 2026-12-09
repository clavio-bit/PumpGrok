"""Creator-owner reads retry HTTP 429 and still fail closed when the budget of tries is spent."""

from __future__ import annotations

import base64
import json
import random

import httpx
from pydantic import SecretStr

from pumpgrok.core.tool import RetryPolicy
from pumpgrok.replay.clock import WallClock
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.fee_creator import read_curve_creator_owner
from pumpgrok.tools.onchain.pumpswap_pda import _encode
from pumpgrok.tools.onchain.rpc import RpcClient

MINT = _encode(bytes([3]) + bytes(31))
CREATOR = bytes([9]) + bytes(31)
TINY = RetryPolicy(attempts=3, base_s=0.001, max_s=0.05)


def _curve() -> dict[str, object]:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=30_000_000_000,
        virtual_token_reserves_units=1_000_000_000_000_000,
        real_sol_reserves_lamports=5_000_000_000,
        real_token_reserves_units=1,
        total_supply_units=1_000_000_000_000_000,
        complete=False,
        creator=CREATOR,
    )
    return {
        "context": {"slot": 1},
        "value": {
            "data": [base64.b64encode(raw).decode("ascii"), "base64"],
            "executable": False,
            "lamports": 1,
            "owner": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
        },
    }


def _system() -> dict[str, object]:
    return {
        "context": {"slot": 1},
        "value": {
            "data": ["", "base64"],
            "executable": False,
            "lamports": 0,
            "owner": "11111111111111111111111111111111",
        },
    }


def _client(handler: object) -> RpcClient:
    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),  # type: ignore[arg-type]
        WallClock(),
        random.Random(1),
        api_key=SecretStr("s3cret"),
        retry=TINY,
    )


async def test_owner_read_retries_429_then_returns_system() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        assert request.headers.get("x-api-key") == "s3cret"
        assert "s3cret" not in str(request.url)
        assert "api-key" not in str(request.url).lower()
        body = json.loads(request.content.decode("utf-8"))
        if calls < 3:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "slow"})
        result = _curve() if body["params"][0] != _encode(CREATOR) else _system()
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    program = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
    assert await read_curve_creator_owner(_client(handler), MINT, program) == "system"
    assert calls >= 3


async def test_owner_read_stays_unreadable_after_retries() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "s3cret" not in str(request.url)
        return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "slow"})

    assert (
        await read_curve_creator_owner(
            _client(handler), MINT, "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
        )
        == "unreadable"
    )
