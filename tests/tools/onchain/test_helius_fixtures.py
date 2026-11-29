"""Offline checks against the seven captured mainnet accounts. No network."""

from __future__ import annotations

import base64
import json
import random
from pathlib import Path

import httpx

from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.curve_layout import decode_curve_account
from pumpgrok.tools.onchain.deployer_history import DeployerHistoryIn, run_deployer_history
from pumpgrok.tools.onchain.pumpswap_layout import decode_pool_account
from pumpgrok.tools.onchain.pumpswap_pda import canonical_pool_address
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.onchain.token2022_tlv import parse_token2022_mint
from pumpgrok.tools.safety.checks.readers import check_deployer_history

ROOT = Path(__file__).resolve().parents[2] / "fixtures" / "rpc"
NAMES = ("zentro", "aumeme", "wukong", "giant", "fusion", "togo", "gato")
START = 1_700_000_000.0


def _account_bytes(payload: dict[str, object]) -> bytes:
    account = payload["account"]
    assert isinstance(account, dict)
    value = account["value"]
    assert isinstance(value, dict)
    data = value["data"]
    assert isinstance(data, list)
    return base64.b64decode(str(data[0]))


def test_captured_curves_decode_by_prefix() -> None:
    for name in NAMES:
        payload = json.loads((ROOT / "bonding_curve" / f"{name}_curve.json").read_text())
        raw = _account_bytes(payload)
        state = decode_curve_account(raw)
        assert state.data_len in {166, 206}
        assert state.creator
        if state.data_len == 206:
            assert state.created_at_slot >= 0


def test_captured_mints_decode_tlv() -> None:
    for name in NAMES:
        payload = json.loads((ROOT / "token2022" / f"{name}_mint.json").read_text())
        mint = parse_token2022_mint(_account_bytes(payload))
        assert mint.decimals == 6
        assert mint.fee is None


def test_graduated_pools_match_the_canonical_pda() -> None:
    for name in ("togo", "gato"):
        payload = json.loads((ROOT / "pumpswap" / f"{name}_pool_live.json").read_text())
        raw = _account_bytes(payload)
        pool = decode_pool_account(raw, address=str(payload["pool"]))
        assert pool.address == canonical_pool_address(str(payload["mint"]))
        assert pool.base_mint == payload["mint"]
        assert pool.quote_mint == "So11111111111111111111111111111111111111112"


async def test_each_creator_counts_the_audited_mint() -> None:
    for name in NAMES:
        payload = json.loads((ROOT / "bonding_curve" / f"{name}_curve.json").read_text())
        state = decode_curve_account(_account_bytes(payload))
        creator = state.creator
        mint = str(payload["mint"])

        def handler(request: httpx.Request, curve: dict[str, object] = payload) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            method = body["method"]
            if method == "getSlot":
                result: object = 1_000_000
            elif method == "getSignaturesForAddress":
                result = []
            elif method == "getAccountInfo":
                result = curve["account"]
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

        rpc = RpcClient(
            ["https://rpc.invalid"],
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            FixtureClock(start=START),
            random.Random(1),
        )
        out = await run_deployer_history(
            DeployerHistoryIn(creator=creator, until_slot=1_000_000, subject_mint=mint),
            rpc,
        )
        row = check_deployer_history(out)
        assert out["tokens_seen"] >= 1, name
        assert row.status != "blind", row.reason
