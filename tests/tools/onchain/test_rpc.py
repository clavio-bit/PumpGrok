"""RPC discipline for TOOL-002: retry predicate, policy values, decode, redaction.

httpx.MockTransport fixtures only (B13: no respx). WallClock with a tiny
policy keeps retry sleeps in the tens of milliseconds; no test asserts on
elapsed time.
"""

from __future__ import annotations

import asyncio
import logging
import random
import sys
import traceback
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))

import httpx
import pytest
from pydantic import SecretStr

from pumpgrok.core.errors import DataStale
from pumpgrok.core.tool import RetryPolicy
from pumpgrok.replay.clock import WallClock
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError, _BudgetedWait, _RateLimited, _SeededWait
from pumpgrok.tools.safety.score_report import ScoreReportIn, run_score_report

TINY = RetryPolicy(attempts=3, base_s=0.01, max_s=0.02)


def _rpc(
    handler: object,
    endpoints: tuple[str, ...] = ("https://rpc.invalid",),
    *,
    retry: RetryPolicy | None = TINY,
    api_key: SecretStr | None = None,
    api_key_hosts: list[str] | None = None,
    seed: int = 7,
    max_concurrency: int = 4,
) -> RpcClient:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.AsyncClient(transport=transport)
    return RpcClient(
        list(endpoints),
        client,
        WallClock(),
        rng=random.Random(seed),
        retry=retry,
        api_key=api_key,
        api_key_hosts=api_key_hosts,
        max_concurrency=max_concurrency,
    )


async def test_4xx_fails_over_without_retry_delay() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(400, json={"error": {"code": -32601, "message": "nope"}})

    rpc = _rpc(handler, endpoints=("https://rpc.invalid/a", "https://rpc.invalid/b"))
    with pytest.raises(RpcError, match="rpc failed method=getFoo endpoints=2"):
        await rpc.call("getFoo", [])
    assert len(calls) == 2  # one attempt per endpoint, no retries


async def test_single_4xx_endpoint_raises_typed_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": -32601, "message": "nope"}})

    rpc = _rpc(handler)
    with pytest.raises(RpcError) as excinfo:
        await rpc.call("getFoo", [])
    assert "rpc.invalid" not in str(excinfo.value)


async def test_500_retries_then_fails_over_in_order() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/a":
            return httpx.Response(500, json={"error": "boom"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": 42})

    rpc = _rpc(handler, endpoints=("https://rpc.invalid/a", "https://rpc.invalid/b"))
    assert await rpc.call("getFoo", []) == 42
    assert [u.rsplit("/", 1)[-1] for u in calls] == ["a", "a", "a", "b"]


async def test_429_retried_per_policy() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(429, json={"error": "slow down"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    rpc = _rpc(handler)
    assert await rpc.call("getFoo", []) == "ok"
    assert calls == 3


async def test_timeout_retried_then_typed_error() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("too slow")

    rpc = _rpc(handler, retry=RetryPolicy(attempts=2, base_s=0.01, max_s=0.02))
    with pytest.raises(RpcError, match="rpc failed"):
        await rpc.call("getFoo", [])
    assert calls == 2


async def test_rpc_error_object_fails_over_immediately() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if request.url.path == "/a":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "fine"})

    rpc = _rpc(handler, endpoints=("https://rpc.invalid/a", "https://rpc.invalid/b"))
    assert await rpc.call("getFoo", []) == "fine"
    assert [u.rsplit("/", 1)[-1] for u in calls] == ["a", "b"]


async def test_malformed_body_yields_data_stale() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    rpc = _rpc(handler)
    with pytest.raises(DataStale, match="rpc bad body"):
        await rpc.call("getFoo", [])


async def test_malformed_first_endpoint_fails_over_to_good() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/a":
            return httpx.Response(200, content=b"not json")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "recovered"})

    rpc = _rpc(handler, endpoints=("https://rpc.invalid/a", "https://rpc.invalid/b"))
    assert await rpc.call("getFoo", []) == "recovered"


async def test_http_429_honours_retry_after_then_succeeds() -> None:
    """A 429 waits on Retry-After inside one logical call. The key stays in the header."""
    calls = 0
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        seen.append(request.headers.get("x-api-key", ""))
        assert "api-key" not in str(request.url).lower()
        assert "s3cret" not in str(request.url)
        if calls < 3:
            return httpx.Response(429, headers={"Retry-After": "0.01"}, json={"error": "slow"})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "after-429"})

    policy = RetryPolicy(attempts=3, base_s=0.001, max_s=0.05)
    rpc = _rpc(handler, api_key=SecretStr("s3cret"), retry=policy)
    with rpc.request_budget(1):
        assert await rpc.call("getAccountInfo", ["mint"]) == "after-429"
    assert calls == 3
    assert seen == ["s3cret", "s3cret", "s3cret"]


def test_budgeted_wait_uses_retry_after_inside_the_cap() -> None:
    wait = _BudgetedWait(random.Random(0), base=0.001, cap=0.05)

    class _Outcome:
        def exception(self) -> _RateLimited:
            return _RateLimited(0.04)

    paused = wait(types.SimpleNamespace(attempt_number=1, outcome=_Outcome()))
    assert paused == 0.04
    capped = _BudgetedWait(random.Random(0), base=0.001, cap=0.02)
    limited = capped(types.SimpleNamespace(attempt_number=1, outcome=_Outcome()))
    assert limited <= 0.04


async def test_api_key_travels_in_header_only() -> None:
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["header"] = request.headers.get("x-api-key", "")
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    rpc = _rpc(handler, api_key=SecretStr("s3cret"))
    assert await rpc.call("getFoo", []) == "ok"
    assert seen["header"] == "s3cret"
    assert "s3cret" not in seen["url"]


async def test_no_key_sends_no_auth_header() -> None:
    seen: dict[str, bool] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["has_header"] = "x-api-key" in request.headers
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    rpc = _rpc(handler)
    assert await rpc.call("getFoo", []) == "ok"
    assert seen["has_header"] is False


HELIUS = "https://mainnet.helius-rpc.com"
PUBLIC = "https://api.mainnet-beta.solana.com"
PAID = "paid-key-should-not-leak"


async def test_empty_host_list_sends_the_key_only_to_the_first_endpoint() -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers.get("x-api-key")
        if request.url.host == "mainnet.helius-rpc.com":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    rpc = _rpc(handler, endpoints=(HELIUS, PUBLIC), api_key=SecretStr(PAID))
    assert await rpc.call("getFoo", []) == "ok"
    assert seen["mainnet.helius-rpc.com"] == PAID
    assert seen["api.mainnet-beta.solana.com"] is None
    assert PAID not in PUBLIC


async def test_allowlist_keeps_the_key_off_the_public_fallback() -> None:
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen[request.url.host] = request.headers.get("x-api-key")
        if request.url.host == "api.mainnet-beta.solana.com":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005}})
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": "ok"})

    rpc = _rpc(
        handler,
        endpoints=(PUBLIC, HELIUS),
        api_key=SecretStr(PAID),
        api_key_hosts=["Mainnet.Helius-RPC.com"],
    )
    assert await rpc.call("getFoo", []) == "ok"
    assert seen["api.mainnet-beta.solana.com"] is None
    assert seen["mainnet.helius-rpc.com"] == PAID


async def test_key_and_urls_stay_out_of_errors_and_logs(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "down"})

    rpc = _rpc(
        handler,
        endpoints=(HELIUS, PUBLIC),
        api_key=SecretStr(PAID),
        api_key_hosts=["mainnet.helius-rpc.com"],
        retry=RetryPolicy(attempts=1, base_s=0.01, max_s=0.02),
    )
    with caplog.at_level(logging.DEBUG), pytest.raises(RpcError) as excinfo:
        await rpc.call("getHealth", [])
    rendered = "".join(traceback.format_exception(excinfo.value))
    blob = rendered + caplog.text
    assert PAID not in blob
    assert "helius" not in blob.lower()
    assert "mainnet-beta" not in blob
    assert "x-api-key" not in blob.lower()
    assert excinfo.value.__cause__ is None


def _ok(result: object = "ok") -> dict[str, object]:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


async def test_jsonrpc_rate_limit_code_retries_then_succeeds() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32429, "message": "rate"}},
            )
        return httpx.Response(200, json=_ok("after-limit"))

    rpc = _rpc(handler)
    assert await rpc.call("getSlot", []) == "after-limit"
    assert calls == 3


async def test_request_budget_rejects_the_call_past_the_cap() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_ok(1))

    rpc = _rpc(handler)
    with rpc.request_budget(2):
        assert await rpc.call("getSlot", []) == 1
        assert await rpc.call("getSlot", []) == 1
        with pytest.raises(RpcError, match="budget exhausted"):
            await rpc.call("getSlot", [])


async def test_concurrency_limit_bounds_in_flight_posts() -> None:
    current = 0
    peak = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal current, peak
        current += 1
        peak = max(peak, current)
        await asyncio.sleep(0.02)
        current -= 1
        return httpx.Response(200, json=_ok(1))

    rpc = _rpc(
        handler,
        retry=RetryPolicy(attempts=1, base_s=0.0, max_s=0.0),
        max_concurrency=2,
    )
    await asyncio.gather(*[rpc.call("getSlot", []) for _ in range(6)])
    assert peak == 2


def _mint_account() -> dict[str, object]:
    return {
        "value": {
            "data": {
                "parsed": {
                    "info": {
                        "mintAuthority": None,
                        "freezeAuthority": None,
                        "decimals": 6,
                        "supply": "1",
                        "isInitialized": True,
                    }
                }
            }
        }
    }


async def test_429_then_success_is_not_a_blind_check() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls < 3:
            return httpx.Response(429, json={"error": "slow down"})
        return httpx.Response(200, json=_ok(_mint_account()))

    rpc = _rpc(handler)
    out = await run_score_report(
        ScoreReportIn(
            mint="So11111111111111111111111111111111111111112",
            curve_account="8" * 44,
            checks=["mint_authority"],
        ),
        rpc,
    )
    row = next(item for item in out["checks"] if item["id"] == "mint_authority")
    assert row["status"] == "pass"
    assert calls == 3


async def test_exhausted_429_blinds_the_check() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"error": "slow down"})

    rpc = _rpc(handler)
    out = await run_score_report(
        ScoreReportIn(
            mint="So11111111111111111111111111111111111111112",
            curve_account="8" * 44,
            checks=["mint_authority"],
        ),
        rpc,
    )
    row = next(item for item in out["checks"] if item["id"] == "mint_authority")
    assert row["status"] == "blind"


def test_seeded_wait_uses_policy_bounds() -> None:
    wait = _SeededWait(random.Random(0), base=0.5, cap=4.0)
    first = wait(types.SimpleNamespace(attempt_number=1))
    assert 0.5 <= first <= 1.0
    second = wait(types.SimpleNamespace(attempt_number=2))
    assert 1.0 <= second <= 2.0
    late = wait(types.SimpleNamespace(attempt_number=10))
    assert 4.0 <= late <= 8.0
