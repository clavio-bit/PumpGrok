"""Creator sell, funder cluster, and curve drawdown. Fixtures only. No network.

The QCAT-like fixture is a sweep, a creator dump, a shared funder, and a
96.6 percent reserve drain. It must be KILL. The clean fixture stays CLEAR.
"""

from __future__ import annotations

import base64
import json
import random
import struct
from pathlib import Path

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.curve_drawdown import fresh_drawdown_problem
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.funder_cluster import run_funder_cluster_check
from pumpgrok.tools.onchain.pumpswap_pda import _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.score_report import ScoreReportIn, run_score_report

ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "rpc" / "flow"
MINT = _encode(bytes([4]) + bytes(31))
CURVE = _encode(bytes([5]) + bytes(31))
CREATOR = _encode(bytes([9]) + bytes(31))
FUNDER = _encode(bytes([8]) + bytes(31))
START = 1_700_000_000.0
SUPPLY = 1_000_000_000_000_000


def _wallet(index: int) -> str:
    return _encode(bytes([20 + index]) + bytes(31))


def _curve(real_sol: int) -> dict[str, object]:
    raw = encode_curve_fixture(
        virtual_sol_reserves_lamports=real_sol + 30_000_000_000,
        virtual_token_reserves_units=1_000_000_000_000_000,
        real_sol_reserves_lamports=real_sol,
        real_token_reserves_units=800_000_000_000_000,
        total_supply_units=SUPPLY,
        complete=False,
        creator=pubkey_bytes(CREATOR),
    )
    return {
        "context": {"slot": 9},
        "value": {
            "data": [base64.b64encode(raw).decode("ascii"), "base64"],
            "executable": False,
            "lamports": 1,
            "owner": "11111111111111111111111111111111",
        },
    }


def _system_account() -> dict[str, object]:
    return {
        "context": {"slot": 9},
        "value": {
            "data": ["", "base64"],
            "executable": False,
            "lamports": 1,
            "owner": "11111111111111111111111111111111",
        },
    }


def _trade(user: str, tokens: int, real_sol: int, *, buy: bool) -> str:
    body = b"".join(
        [
            pubkey_bytes(MINT),
            struct.pack("<Q", 1),
            struct.pack("<Q", tokens),
            b"\x01" if buy else b"\x00",
            pubkey_bytes(user),
            struct.pack("<q", 1),
            struct.pack("<Q", real_sol),
            struct.pack("<Q", 1),
            struct.pack("<Q", real_sol),
            struct.pack("<Q", 1),
            pubkey_bytes(user),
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
    raw = bytes.fromhex("bddb7fd34ee661ee") + body
    return "Program data: " + base64.b64encode(raw).decode("ascii")


def _sol_transfer(source: str, dest: str) -> dict[str, object]:
    return {
        "program": "system",
        "programId": "11111111111111111111111111111111",
        "parsed": {
            "type": "transfer",
            "info": {"source": source, "destination": dest, "lamports": 1_000_000},
        },
    }


def _balances(rows: list[tuple[str, int]]) -> list[dict[str, object]]:
    return [
        {"owner": owner, "mint": MINT, "uiTokenAmount": {"amount": str(amount)}}
        for owner, amount in rows
    ]


def _tx(
    *,
    slot: int,
    instructions: list[dict[str, object]] | None = None,
    pre: list[tuple[str, int]] | None = None,
    post: list[tuple[str, int]] | None = None,
    logs: list[str] | None = None,
) -> dict[str, object]:
    return {
        "slot": slot,
        "meta": {
            "err": None,
            "logMessages": logs or [],
            "innerInstructions": [],
            "preTokenBalances": _balances(pre or []),
            "postTokenBalances": _balances(post or []),
        },
        "transaction": {
            "message": {"accountKeys": [], "instructions": instructions or []},
        },
    }


def _world(spec: dict[str, object]) -> dict[str, dict[str, object]]:
    """Signature to transaction for one fixture. Addresses share a dispatcher."""
    peak = int(spec["peak_lamports"])
    sell = int(str(spec["sell_tokens"]))
    sweep = int(str(spec["sweep_tokens"]))
    sweep_n = int(spec["sweep_wallets"])
    cluster_n = int(spec["cluster_wallets"])
    cluster = int(str(spec["cluster_tokens"]))
    txs: dict[str, dict[str, object]] = {}
    by_address: dict[str, list[dict[str, object]]] = {
        MINT: [],
        CURVE: [],
        CREATOR: [],
    }
    fund = _tx(slot=1, instructions=[_sol_transfer(FUNDER, CREATOR)])
    txs["fund-creator"] = fund
    by_address[CREATOR].append({"signature": "fund-creator", "slot": 1, "err": None})
    each = cluster // cluster_n if cluster_n else 0
    for index in range(cluster_n):
        wallet = _wallet(index)
        sig = f"fund-{index}"
        txs[sig] = _tx(slot=2, instructions=[_sol_transfer(FUNDER, wallet)])
        by_address.setdefault(wallet, []).append({"signature": sig, "slot": 2, "err": None})
        buy = f"buy-{index}"
        txs[buy] = _tx(
            slot=3,
            logs=[_trade(wallet, each, peak, buy=True)],
            pre=[(wallet, 0)],
            post=[(wallet, each)],
        )
        by_address[MINT].append({"signature": buy, "slot": 3, "err": None})
        by_address[CURVE].append({"signature": buy, "slot": 3, "err": None})
        by_address[wallet].append({"signature": buy, "slot": 3, "err": None})
    if sweep_n and sweep:
        share = sweep // sweep_n
        pre = [(CREATOR, 0)]
        post = [(CREATOR, sweep)]
        for index in range(sweep_n):
            wallet = _wallet(index)
            pre.append((wallet, share))
            post.append((wallet, 0))
        sweep_tx = _tx(slot=4, pre=pre, post=post)
        txs["sweep"] = sweep_tx
        by_address[MINT].append({"signature": "sweep", "slot": 4, "err": None})
    if sell:
        sell_tx = _tx(
            slot=5,
            pre=[(CREATOR, sell)],
            post=[(CREATOR, 0)],
            logs=[_trade(CREATOR, sell, peak, buy=False)],
        )
        txs["sell"] = sell_tx
        by_address[MINT].append({"signature": "sell", "slot": 5, "err": None})
        by_address[CURVE].append({"signature": "sell", "slot": 5, "err": None})
    if not by_address[CURVE]:
        flat = _tx(slot=3, logs=[_trade(CREATOR, 1, peak, buy=True)])
        txs["flat"] = flat
        by_address[CURVE].append({"signature": "flat", "slot": 3, "err": None})
        by_address[MINT].append({"signature": "flat", "slot": 3, "err": None})
    return {"txs": txs, "sigs": by_address}  # type: ignore[return-value]


def _rpc(spec: dict[str, object]) -> RpcClient:
    world = _world(spec)
    txs = world["txs"]
    sigs = world["sigs"]
    curve = _curve(int(spec["current_lamports"]))
    supply = str(spec["supply"])

    def handler(request: httpx.Request) -> httpx.Response:
        assert "api-key" not in str(request.url).lower()
        body = json.loads(request.content.decode("utf-8"))
        method, params = body["method"], body["params"]
        if method == "getAccountInfo":
            result: object = curve if params[0] == CURVE else _system_account()
        elif method == "getSignaturesForAddress":
            result = sigs.get(params[0], [])
        elif method == "getTransaction":
            result = txs[params[0]]
        elif method == "getTokenSupply":
            result = {"value": {"amount": supply, "decimals": 6}}
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(3),
    )


def _spec(name: str) -> dict[str, object]:
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


async def _report(name: str) -> dict[str, object]:
    spec = _spec(name)
    out = await run_score_report(
        ScoreReportIn(
            mint=MINT,
            curve_account=CURVE,
            creator=CREATOR,
            checks=["creator_flow", "funder_cluster", "curve_drawdown"],
        ),
        _rpc(spec),
        thresholds=SafetyThresholds(),
    )
    return out


async def test_qcat_fixture_is_kill() -> None:
    spec = _spec("qcat.json")
    out = await _report("qcat.json")
    assert out["verdict_recommendation"] == "KILL"
    rows = {row["id"]: row for row in out["checks"]}  # type: ignore[index]
    assert rows["creator_flow"]["status"] == "fail"
    assert rows["funder_cluster"]["status"] == "fail"
    assert rows["curve_drawdown"]["status"] == "fail"
    peak = int(spec["peak_lamports"])
    current = int(spec["current_lamports"])
    assert abs((peak - current) / peak - 0.966) < 0.002
    assert "creator_flow" in out["failed_required_checks"]


async def test_clean_fixture_stays_clear() -> None:
    out = await _report("clean.json")
    assert out["verdict_recommendation"] == "CLEAR"
    assert out["failed_required_checks"] == []
    assert out["blind_checks"] == []
    for row in out["checks"]:  # type: ignore[union-attr]
        assert row["status"] == "pass"


async def test_drawdown_since_verdict_refuses_even_when_the_peak_scan_is_flat() -> None:
    """A drain after the verdict is refused from the stored reserve, not only the scanned peak."""
    spec = _spec("clean.json")
    spec["current_lamports"] = 1_400_000_000
    spec["peak_lamports"] = 1_400_000_000
    problem = await fresh_drawdown_problem(
        _rpc(spec),
        mint=MINT,
        curve_account=CURVE,
        thresholds=SafetyThresholds(),
        stored_lamports=41_270_000_000,
    )
    assert "since verdict" in problem
    assert problem


async def test_funder_buyer_cap_is_blind() -> None:
    row = await run_funder_cluster_check(
        mint=MINT,
        curve_account=CURVE,
        creator=CREATOR,
        launchers=[],
        unresolved=False,
        rpc=_rpc(_spec("qcat.json")),
        thresholds=SafetyThresholds(funder_wallet_cap=1),
    )
    assert row.status == "blind"
    assert "cap" in row.reason


async def test_unreadable_history_is_blind_and_kills() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32005, "message": "down"}}
        )

    rpc = RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(4),
    )
    out = await run_score_report(
        ScoreReportIn(mint=MINT, curve_account=CURVE, creator=CREATOR, checks=["creator_flow"]),
        rpc,
    )
    assert out["verdict_recommendation"] == "KILL"
    assert out["checks"][0]["status"] == "blind"
    assert out["verdict_recommendation"] != "CLEAR"
