"""Helius creator index. Mocked HTTP only. The key never appears in a result or repr."""

from __future__ import annotations

import base64
import json
import random

import httpx
import pytest
from pydantic import SecretStr

from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.deployer_history import DeployerHistoryIn, run_deployer_history
from pumpgrok.tools.onchain.helius_creates import (
    CreateIndexConfig,
    read_pump_creates,
)
from pumpgrok.tools.onchain.pumpswap_pda import _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks.readers import check_deployer_history

CREATOR = _encode(bytes([7]) + bytes(31))
KEY = "helius-test-key-not-a-secret"
UNTIL = 10_000_000
SLOT = 9_900_000
START = 1_700_000_000.0


def _config(*, limit: int = 2, budget: int = 2) -> CreateIndexConfig:
    return CreateIndexConfig(
        base_url="https://mainnet.helius-rpc.com",
        page_limit=limit,
        page_budget=budget,
        api_key=SecretStr(KEY),
    )


def _create(signature: str, mint: str, slot: int = SLOT) -> dict[str, object]:
    return {
        "type": "CREATE",
        "source": "PUMP_FUN",
        "signature": signature,
        "slot": slot,
        "timestamp": 1_700_000_000,
        "tokenTransfers": [{"mint": mint, "tokenAmount": 1}],
    }


def _curve() -> dict[str, object]:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=30_000_000_000,
        virtual_token_reserves_units=1_000_000_000_000_000,
        real_sol_reserves_lamports=1_000_000_000,
        real_token_reserves_units=1_000_000,
        total_supply_units=1_000_000,
        complete=False,
        creator=pubkey_bytes(CREATOR),
    )
    return {
        "context": {"slot": UNTIL},
        "value": {"data": [base64.b64encode(raw).decode("ascii"), "base64"]},
    }


def _client(pages: list[object], *, status: int = 200) -> tuple[RpcClient, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            seen.append("GET")
            url = str(request.url)
            assert "api-key" not in url.lower()
            assert KEY not in url
            assert request.headers["X-Api-Key"] == KEY
            page = pages[len(seen) - 1] if len(seen) <= len(pages) else []
            if status != 200:
                return httpx.Response(status, json={"error": "upstream"})
            if page == "bad-json":
                return httpx.Response(200, content=b"{")
            return httpx.Response(200, json=page)
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        seen.append(method)
        if method == "getSlot":
            result: object = UNTIL
        elif method == "getAccountInfo":
            result = _curve()
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
        api_key=SecretStr(KEY),
        api_key_hosts=["mainnet.helius-rpc.com"],
    )
    return rpc, seen


async def _history(
    pages: list[object], *, limit: int = 2, budget: int = 2, status: int = 200
) -> tuple[dict[str, object], list[str]]:
    rpc, seen = _client(pages, status=status)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        rpc,
        index=_config(limit=limit, budget=budget),
    )
    assert KEY not in json.dumps(out, default=str)
    assert KEY not in repr(_config(limit=limit, budget=budget))
    return out, seen


def test_config_repr_hides_the_key() -> None:
    assert KEY not in repr(_config())


async def test_short_last_page_is_complete_and_deterministic() -> None:
    mint_a = _encode(bytes([1]) + bytes(31))
    mint_b = _encode(bytes([2]) + bytes(31))
    pages = [[_create("sig-b", mint_b), _create("sig-a", mint_a)], [_create("sig-c", mint_a)]]
    config = _config(limit=2, budget=4)

    async def once() -> object:
        rpc, _seen = _client(pages)
        return await read_pump_creates(rpc.http, config, CREATOR)

    first = await once()
    second = await once()
    assert first == second
    assert first.truncated is False
    assert first.unparsed == 0
    assert [item.signature for item in first.creates] == ["sig-a", "sig-b", "sig-c"]


async def test_budget_below_the_fail_threshold_is_blind() -> None:
    mint = _encode(bytes([3]) + bytes(31))
    page = [_create("s1", mint), _create("s2", _encode(bytes([4]) + bytes(31)))]
    out, seen = await _history([page], limit=2, budget=1)
    assert check_deployer_history(out).status == "blind"
    assert out["truncated"] is True
    assert "getSignaturesForAddress" not in seen


async def test_budget_at_the_fail_threshold_may_fail() -> None:
    page = [_create(f"s{index}", _encode(bytes([index + 1]) + bytes(31))) for index in range(10)]
    out, _seen = await _history([page], limit=10, budget=1)
    assert out["fail_window_launches"] >= 10
    assert check_deployer_history(out).status == "fail"


async def test_api_429_and_500_are_blind() -> None:
    for status in (429, 500):
        out, _seen = await _history([], status=status)
        row = check_deployer_history(out)
        assert row.status == "blind"
        assert "rpc_error" in row.reason
        assert KEY not in row.reason


async def test_malformed_json_is_blind() -> None:
    out, _seen = await _history(["bad-json"])
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert KEY not in row.reason


async def test_unparsed_create_is_blind() -> None:
    mint = _encode(bytes([5]) + bytes(31))
    page = [_create("ok", mint), {"type": "SWAP", "source": "PUMP_FUN", "signature": "nope"}]
    out, _seen = await _history([page], limit=10, budget=2)
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert "unparsed=1" in row.reason


async def test_no_index_falls_back_without_calling_helius() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getSlot":
            result: object = UNTIL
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
    out = await run_deployer_history(DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc)
    assert check_deployer_history(out).status == "pass"


async def test_header_rejection_falls_back_to_the_rpc_scan() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            assert "api-key" not in str(request.url).lower()
            assert KEY not in str(request.url)
            assert request.headers["X-Api-Key"] == KEY
            return httpx.Response(401, json={"error": "unauthorized"})
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getSlot":
            result: object = UNTIL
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
        api_key=SecretStr(KEY),
    )
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        rpc,
        index=_config(),
    )
    assert check_deployer_history(out).status == "pass"
    assert KEY not in json.dumps(out, default=str)


async def test_empty_index_does_not_pass_on_the_seeded_subject() -> None:
    subject = _encode(bytes([21]) + bytes(31))
    rpc, _seen = _client([[]])
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL, subject_mint=subject),
        rpc,
        index=_config(limit=10, budget=2),
    )
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert "audited mint" in row.reason


async def test_index_without_the_subject_create_is_blind() -> None:
    subject = _encode(bytes([22]) + bytes(31))
    other = _encode(bytes([23]) + bytes(31))
    rpc, _seen = _client([[_create("other", other)]])
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL, subject_mint=subject),
        rpc,
        index=_config(limit=10, budget=2),
    )
    assert check_deployer_history(out).status == "blind"


async def test_index_that_contains_the_subject_create_can_pass() -> None:
    subject = _encode(bytes([24]) + bytes(31))
    rpc, _seen = _client([[_create("subj", subject)]])
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL, subject_mint=subject),
        rpc,
        index=_config(limit=10, budget=2),
    )
    row = check_deployer_history(out)
    assert row.status == "pass"
    assert subject in out["mints"]


async def test_key_does_not_appear_in_logs_or_errors(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("upstream failed")

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
        api_key=SecretStr(KEY),
    )
    with caplog.at_level("DEBUG"):
        result = await read_pump_creates(rpc.http, _config(), CREATOR)
    assert result.api_error is True
    blob = caplog.text + repr(result) + repr(_config())
    assert KEY not in blob


def test_key_for_a_different_host_is_withheld() -> None:
    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(lambda _request: httpx.Response(500))),
        FixtureClock(start=START),
        random.Random(1),
        api_key=SecretStr(KEY),
        api_key_hosts=["other.example"],
    )
    assert rpc.api_key_for("https://mainnet.helius-rpc.com") is None
    assert rpc.api_key_for("https://other.example") is not None
