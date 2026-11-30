"""Create parsing, retries, and the audited-mint invariant. No network."""

from __future__ import annotations

import base64
import hashlib
import json
import random

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.replay.clock import FixtureClock, WallClock
from pumpgrok.tools.onchain.curve_layout import encode_curve_fixture
from pumpgrok.tools.onchain.deployer_history import (
    _TX_VERSION,
    DeployerHistoryIn,
    run_deployer_history,
)
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM, _encode, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks.readers import check_deployer_history
from pumpgrok.tools.safety.score_report import _worst_history, creator_wallets

CREATOR = _encode(bytes([7]) + bytes(31))
OTHER = _encode(bytes([8]) + bytes(31))
MINT = _encode(bytes([9]) + bytes(31))
EXEMPT = _encode(bytes([11]) + bytes(31))
UNTIL = 10_000_000
START = 1_700_000_000.0


def _curve(creator: str, *, exempt: bytes | None = None, closed: bool = False) -> dict[str, object]:
    if closed:
        return {"context": {"slot": UNTIL}, "value": None}
    raw = bytearray(
        encode_curve_fixture(
            virtual_sol_reserves_lamports=30_000_000_000,
            virtual_token_reserves_units=1_000_000_000_000_000,
            real_sol_reserves_lamports=1_000_000_000,
            real_token_reserves_units=1_000_000,
            total_supply_units=1_000_000_000_000_000,
            complete=False,
            creator=pubkey_bytes(creator),
        )
    )
    if exempt is not None:
        raw.extend((123).to_bytes(8, "little"))
        raw.extend(exempt)
    return {
        "context": {"slot": UNTIL},
        "value": {"data": [_encode_b64(bytes(raw)), "base64"]},
    }


def _encode_b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("ascii")


def _create_ix(mint: str, creator: str) -> dict[str, object]:
    data = _encode(hashlib.sha256(b"global:create_v2").digest()[:8])
    return {
        "programId": PUMP_PROGRAM,
        "accounts": [mint, "auth", "curve", "ata", "global", creator],
        "data": data,
    }


def _tx(mint: str, creator: str) -> dict[str, object]:
    return {
        "meta": {"err": None, "logMessages": [], "innerInstructions": []},
        "transaction": {
            "message": {
                "accountKeys": [{"pubkey": mint}, {"pubkey": creator}],
                "instructions": [_create_ix(mint, creator)],
            }
        },
    }


class _Rpc:
    def __init__(
        self,
        *,
        rows: list[dict[str, object]],
        txs: dict[str, dict[str, object]],
        curve_creator: str = CREATOR,
        exempt: bytes | None = None,
        tx_errors: int = 0,
        sig_errors: int = 0,
    ) -> None:
        self.rows = rows
        self.txs = txs
        self.curve_creator = curve_creator
        self.exempt = exempt
        self.tx_errors = tx_errors
        self.sig_errors = sig_errors
        self.versions: list[object] = []

    def client(self) -> RpcClient:
        state = self

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode("utf-8"))
            method = body["method"]
            if method == "getSlot":
                result: object = UNTIL
            elif method == "getSignaturesForAddress":
                if state.sig_errors:
                    state.sig_errors -= 1
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {"code": -32000, "message": "sig"},
                        },
                    )
                result = state.rows
            elif method == "getTransaction":
                state.versions.append(body["params"][1]["maxSupportedTransactionVersion"])
                if state.tx_errors:
                    state.tx_errors -= 1
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {"code": -32015, "message": "version"},
                        },
                    )
                result = state.txs.get(
                    body["params"][0], {"meta": {"err": None, "logMessages": []}}
                )
            elif method == "getAccountInfo":
                result = _curve(state.curve_creator, exempt=state.exempt)
            else:
                raise AssertionError(method)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

        return RpcClient(
            ["https://rpc.invalid"],
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            WallClock(),
            rng=random.Random(1),
        )


def _row(signature: str, slot: int) -> dict[str, object]:
    return {"signature": signature, "slot": slot, "blockTime": 1_700_000_000}


async def test_create_v2_counts_and_requests_version_one() -> None:
    rpc = _Rpc(rows=[_row("c", UNTIL - 10)], txs={"c": _tx(MINT, CREATOR)})
    client = rpc.client()
    out = await run_deployer_history(DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), client)
    assert out["tokens_seen"] == 1
    assert out["mints"] == [MINT]
    assert rpc.versions == [_TX_VERSION]
    assert check_deployer_history(out).status == "pass"


async def test_audited_mint_is_counted_even_without_its_transaction() -> None:
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL, subject_mint=MINT),
        _Rpc(rows=[], txs={}).client(),
    )
    assert out["tokens_seen"] == 1
    assert MINT in out["mints"]
    assert check_deployer_history(out).status == "pass"


async def test_unreadable_audited_mint_is_an_explicit_blind() -> None:
    class _Blind(_Rpc):
        def client(self) -> RpcClient:
            def handler(request: httpx.Request) -> httpx.Response:
                body = json.loads(request.content.decode("utf-8"))
                method = body["method"]
                if method == "getSlot":
                    result: object = UNTIL
                elif method == "getSignaturesForAddress":
                    result = []
                elif method == "getAccountInfo":
                    return httpx.Response(
                        200,
                        json={
                            "jsonrpc": "2.0",
                            "id": 1,
                            "error": {"code": -32000, "message": "acct"},
                        },
                    )
                else:
                    result = None
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

            return RpcClient(
                ["https://rpc.invalid"],
                httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                FixtureClock(start=START),
                rng=random.Random(1),
            )

    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL, subject_mint=MINT),
        _Blind(rows=[], txs={}).client(),
    )
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert "audited mint create was not counted" in row.reason


async def test_tax_exempt_creator_counts_as_a_launch() -> None:
    out = await run_deployer_history(
        DeployerHistoryIn(creator=EXEMPT, until_slot=UNTIL, subject_mint=MINT),
        _Rpc(rows=[], txs={}, curve_creator=OTHER, exempt=pubkey_bytes(EXEMPT)).client(),
    )
    assert out["tokens_seen"] == 1
    assert check_deployer_history(out).status == "pass"


async def test_get_transaction_errors_retry_then_record_rpc_error() -> None:
    # Three attempts then the error sticks. The scan stays BLIND and names rpc_error.
    rpc = _Rpc(rows=[_row("bad", UNTIL - 5)], txs={}, tx_errors=9)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc.client()
    )
    assert out["rpc_errors"] >= 1
    assert out["tokens_seen"] == 0
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert "rpc_error=" in row.reason


async def test_intermittent_get_transaction_error_still_counts() -> None:
    rpc = _Rpc(rows=[_row("ok", UNTIL - 5)], txs={"ok": _tx(MINT, CREATOR)}, tx_errors=2)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc.client()
    )
    assert out["tokens_seen"] == 1
    assert out["rpc_errors"] == 0


async def test_signature_page_error_is_rpc_error_not_a_raise() -> None:
    rpc = _Rpc(rows=[_row("s", UNTIL - 5)], txs={}, sig_errors=9)
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL), rpc.client()
    )
    row = check_deployer_history(out)
    assert row.status == "blind"
    assert "rpc_error=" in row.reason


def test_three_launches_with_rpc_error_is_blind_and_a_proven_rug_still_fails() -> None:
    blind = check_deployer_history(
        {
            "tokens_seen": 3,
            "rugs": 0,
            "fail_window_launches": 0,
            "rpc_errors": 1,
            "unparsed_creates": 0,
        }
    )
    assert blind.status == "blind"
    assert "rpc_error=1" in blind.reason
    failed = check_deployer_history(
        {
            "tokens_seen": 3,
            "rugs": 1,
            "fail_window_launches": 0,
            "rpc_errors": 4,
            "truncated": True,
        }
    )
    assert failed.status == "fail"


def test_worst_history_uses_the_active_fail_threshold() -> None:
    active = SafetyThresholds(deployer_fail_launches=2)
    burst = {"tokens_seen": 2, "rugs": 0, "fail_window_launches": 2, "mints": ["burst"]}
    serial = {"tokens_seen": 4, "rugs": 0, "fail_window_launches": 0, "mints": ["serial"]}
    assert check_deployer_history(burst).status == "pass"
    assert check_deployer_history(burst, active).status == "fail"
    chosen = _worst_history([serial, burst], active)
    assert chosen["mints"] == ["burst"]
    assert check_deployer_history(chosen, active).status == "fail"


def test_equal_creator_wallets_are_scanned_once() -> None:
    assert creator_wallets("WalletA", "WalletA", "WalletA") == ["WalletA"]
    assert creator_wallets("WalletA", "WalletB", "WalletA") == ["WalletA", "WalletB"]


def test_differing_tax_exempt_keeps_the_worst_status() -> None:
    curve = {"tokens_seen": 1, "rugs": 0, "fail_window_launches": 0, "mints": ["curve-mint"]}
    exempt = {
        "tokens_seen": 4,
        "rugs": 0,
        "fail_window_launches": 0,
        "truncated": True,
        "rpc_errors": 2,
        "mints": ["other-mint"],
    }
    merged = _worst_history([curve, exempt])
    assert check_deployer_history(merged).status == "blind"
    proven = {"tokens_seen": 1, "rugs": 1, "fail_window_launches": 0, "rpc_errors": 3}
    assert check_deployer_history(_worst_history([proven, exempt])).status == "fail"


def test_warn_requires_a_complete_scan() -> None:
    row = check_deployer_history({"tokens_seen": 3, "rugs": 0, "fail_window_launches": 0})
    assert row.status == "warn"


async def test_warn_and_fail_win_over_truncation() -> None:
    warned = check_deployer_history(
        {
            "tokens_seen": 3,
            "rugs": 0,
            "fail_window_launches": 0,
            "truncated": True,
            "rpc_errors": 4,
            "unparsed_creates": 2,
        }
    )
    assert warned.status == "blind"
    assert "rpc_error=4" in warned.reason
    assert "unparsed=2" in warned.reason
    failed = check_deployer_history(
        {
            "tokens_seen": 1,
            "rugs": 1,
            "fail_window_launches": 0,
            "truncated": True,
            "undetermined": True,
        },
        SafetyThresholds(),
    )
    assert failed.status == "fail"


async def test_inner_create_with_loaded_addresses_counts() -> None:
    data = _encode(hashlib.sha256(b"global:create_v2").digest()[:8])
    # Static keys are the program and the creator. The mint arrives via the
    # address lookup table, which json indexes after the static keys.
    tx = {
        "meta": {
            "err": None,
            "logMessages": [],
            "loadedAddresses": {"writable": [MINT], "readonly": []},
            "innerInstructions": [
                {"instructions": [{"programIdIndex": 0, "accounts": [2, 1], "data": data}]}
            ],
        },
        "transaction": {
            "message": {
                "accountKeys": [PUMP_PROGRAM, CREATOR],
                "instructions": [],
            }
        },
    }
    out = await run_deployer_history(
        DeployerHistoryIn(creator=CREATOR, until_slot=UNTIL),
        _Rpc(rows=[_row("inner", UNTIL - 3)], txs={"inner": tx}).client(),
    )
    assert out["mints"] == [MINT]
    assert out["unparsed_creates"] == 0
