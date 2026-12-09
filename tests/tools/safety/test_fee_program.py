"""Paper fee-program creator rule. Mocked RPC only. The operator kill file is not read."""

from __future__ import annotations

import base64
import hashlib
import json
import random
from decimal import Decimal
from pathlib import Path

import httpx
from pydantic import SecretStr

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.errors import DataStale
from pumpgrok.replay.clock import FixtureClock
from pumpgrok.risk.session_kills import append_session_kill
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address
from pumpgrok.tools.onchain.curve_layout import decode_curve_account_base64
from pumpgrok.tools.onchain.fee_creator import (
    FEE_PROGRAM_FLAG,
    PUMP_FEES_PROGRAM_ID,
    SHARING_CONFIG_DISCRIMINATOR,
    SYSTEM_PROGRAM,
    classify_account,
    read_curve_creator_owner,
    resolve_launcher,
    sharing_config_discriminator,
)
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM, _encode
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.safety.checks import CheckResult
from pumpgrok.tools.safety.checks.readers import check_deployer_history
from pumpgrok.tools.safety.score_report import _apply_fee_program, _kill_facts

MINT = "7KUy5nbNhwfxJKMLZFJG9rKAkDR9T8M9UQTQHdAmpump"
CREATOR = "2nD59rYpNJF6XS42ad8feqzNiAh9uYczdiuuY7E1r5Ww"
LAUNCHER = _encode(bytes([4]) + bytes(31))
SYSTEM = SYSTEM_PROGRAM
START = 1_700_000_000.0


def _disc() -> str:
    return base64.b64encode(SHARING_CONFIG_DISCRIMINATOR + bytes(8)).decode("ascii")


def _account(owner: str, *, executable: bool = False, data: str | None = None) -> dict[str, object]:
    return {
        "value": {
            "owner": owner,
            "executable": executable,
            "lamports": 1,
            "data": [data if data is not None else "", "base64"],
        }
    }


def test_sharing_config_discriminator_matches_the_idl() -> None:
    assert sharing_config_discriminator() == SHARING_CONFIG_DISCRIMINATOR


def test_system_creator_is_unchanged() -> None:
    assert classify_account(_account(SYSTEM)["value"], PUMP_FEES_PROGRAM_ID) == "system"
    assert classify_account(None, PUMP_FEES_PROGRAM_ID) == "system"
    row = check_deployer_history({"tokens_seen": 1, "rugs": 0, "fail_window_launches": 0})
    assert row.status == "pass"
    assert "fee program" not in row.reason


def test_fees_program_account_is_recognized_and_other_owners_are_not() -> None:
    fees = _account(PUMP_FEES_PROGRAM_ID, data=_disc())["value"]
    assert classify_account(fees, PUMP_FEES_PROGRAM_ID) == "fees"
    other = _account("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA")["value"]
    assert classify_account(other, PUMP_FEES_PROGRAM_ID) == "other"
    executable = _account(PUMP_FEES_PROGRAM_ID, executable=True, data=_disc())["value"]
    assert classify_account(executable, PUMP_FEES_PROGRAM_ID) == "other"
    assert classify_account({"lamports": 1}, PUMP_FEES_PROGRAM_ID) == "unreadable"
    short = _account(PUMP_FEES_PROGRAM_ID, data=base64.b64encode(b"\x00").decode())["value"]
    assert classify_account(short, PUMP_FEES_PROGRAM_ID) == "unreadable"


def _row(status: str, check_id: str = "honeypot") -> CheckResult:
    return CheckResult(
        id=check_id,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        weight=Decimal("0.1"),
        reason=f"{check_id} {status}",
    )


def _gates(deployer: str = "fee_program_unresolved", **overrides: str) -> list[CheckResult]:
    statuses = {
        "mint_authority": "pass",
        "freeze_authority": "pass",
        "transfer_tax": "pass",
        "token2022_extensions": "pass",
        "honeypot": "pass",
        "liquidity_depth": "pass",
        "top10_concentration": "pass",
        "bundler_cluster": "pass",
        "creator_flow": "pass",
        "funder_cluster": "pass",
        "curve_drawdown": "pass",
        "deployer_history": deployer,
    }
    statuses.update(overrides)
    return [_row(status, check_id) for check_id, status in statuses.items()]


def test_unresolved_with_every_gate_passing_is_conditional(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    verdict = _apply_fee_program("CLEAR", _gates(), MINT, str(path), "paper")
    assert verdict == "CONDITIONAL"


def test_unresolved_top10_warn_is_kill(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    verdict = _apply_fee_program(
        "CLEAR", _gates(top10_concentration="warn"), MINT, str(path), "paper"
    )
    assert verdict == "KILL"


def test_unresolved_bundler_blind_does_not_stack_the_exception(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    verdict = _apply_fee_program(
        "CONDITIONAL", _gates(bundler_cluster="blind"), MINT, str(path), "paper"
    )
    assert verdict == "KILL"


def test_unresolved_bundler_warn_is_kill(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    verdict = _apply_fee_program("CLEAR", _gates(bundler_cluster="warn"), MINT, str(path), "paper")
    assert verdict == "KILL"


def test_other_owner_and_executable_and_unreadable_are_blind() -> None:
    other = check_deployer_history(
        {"tokens_seen": 0, "rugs": 0, "fail_window_launches": 0, "creator_owner": "other"}
    )
    assert other.status == "blind"
    assert other.reason == "non-system creator"
    unread = check_deployer_history(
        {"tokens_seen": 0, "rugs": 0, "fail_window_launches": 0, "creator_owner": "unreadable"}
    )
    assert unread.status == "blind"
    assert unread.reason == "creator account unreadable"


def test_owner_rows_force_kill_through_the_required_blind_rule() -> None:
    for reason_owner in ("other", "unreadable"):
        row = check_deployer_history(
            {
                "tokens_seen": 0,
                "rugs": 0,
                "fail_window_launches": 0,
                "creator_owner": reason_owner,
            }
        )
        _blind, _advisory, _failed = _kill_facts([row], advisory_active=False)
        assert row.id in _blind


def test_coke_pattern_is_kill(tmp_path) -> None:
    """$COKE: fees creator, top-10 WARN 24.89%, bundler BLIND. Must be KILL."""
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    rows = _gates(top10_concentration="warn", bundler_cluster="blind")
    rows = [
        row.model_copy(update={"reason": "top-10 holders own 24.89% of supply", "value": 24.89})
        if row.id == "top10_concentration"
        else row
        for row in rows
    ]
    assert _apply_fee_program("CLEAR", rows, MINT, str(path), "paper") == "KILL"
    assert CREATOR


def test_live_mode_does_not_apply_the_fallback(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    assert _apply_fee_program("CLEAR", _gates(), MINT, str(path), "live") == "CLEAR"


def test_registry_listing_blocks_the_conditional(tmp_path) -> None:
    path = tmp_path / "kills.jsonl"
    append_session_kill(path, MINT, "session")
    assert _apply_fee_program("CLEAR", _gates(), MINT, str(path), "paper") == "KILL"


def _create_tx(mint: str, payer: str) -> dict[str, object]:
    data = _encode(hashlib.sha256(b"global:create_v2").digest()[:8])
    return {
        "meta": {"err": None, "logMessages": [], "innerInstructions": []},
        "transaction": {
            "message": {
                "accountKeys": [
                    {"pubkey": payer, "signer": True},
                    {"pubkey": mint, "signer": False},
                ],
                "instructions": [
                    {
                        "programId": PUMP_PROGRAM,
                        "accounts": [mint, "auth", "curve", payer],
                        "data": data,
                    }
                ],
            }
        },
    }


def _rpc(handler) -> RpcClient:
    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
        api_key=SecretStr("fee-test-key"),
        api_key_hosts=["mainnet.helius-rpc.com"],
    )


async def test_not_a_create_and_non_system_signer_and_cap_are_unresolved() -> None:  # noqa: C901
    def not_create(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getAccountInfo":
            result = {"value": None}
        elif method == "getSignaturesForAddress":
            result = [{"signature": "oldest", "slot": 1}]
        elif method == "getTransaction":
            result = {
                "meta": {"err": None, "logMessages": []},
                "transaction": {"message": {"accountKeys": [{"pubkey": LAUNCHER, "signer": True}]}},
            }
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    missed = await resolve_launcher(
        _rpc(not_create),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert missed.resolved is False
    assert missed.reason == "earliest tx is not a CREATE"

    def non_system(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method, params = body["method"], body["params"]
        if method == "getSignaturesForAddress":
            result: object = [{"signature": "oldest", "slot": 1}]
        elif method == "getTransaction":
            result = _create_tx(MINT, LAUNCHER)
        elif method == "getAccountInfo":
            result = _account(PUMP_FEES_PROGRAM_ID, executable=True, data=_disc())
        else:
            raise AssertionError(method)
        assert params
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    signer = await resolve_launcher(
        _rpc(non_system),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert signer.resolved is False
    assert signer.reason == "non-System signer"

    def capped(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "getAccountInfo":
            result: object = {"value": None}
        elif body["method"] == "getSignaturesForAddress":
            result = [{"signature": f"s{i}", "slot": i} for i in range(2)]
        else:
            raise AssertionError(body["method"])
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    hit = await resolve_launcher(
        _rpc(capped),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=2,
        page_budget=1,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert hit.resolved is False
    assert hit.reason == "signature_cap"


async def test_resolved_launcher_is_judged_normally_and_is_deterministic() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        calls["n"] += 1
        if method == "getSignaturesForAddress":
            address = body["params"][0]
            if address == MINT:
                result: object = [{"signature": "oldest", "slot": 1}]
            else:
                result = []
        elif method == "getTransaction":
            result = _create_tx(MINT, LAUNCHER)
        elif method == "getAccountInfo":
            result = _account(SYSTEM)
        elif method == "getSlot":
            result = 10_000_000
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    async def once() -> object:
        found = await resolve_launcher(
            _rpc(handler),
            MINT,
            program_id=PUMP_FEES_PROGRAM_ID,
            index=None,
            page_limit=10,
            page_budget=2,
            fail_launches=10,
            fail_window_days=1,
            fail_rugs=1,
        )
        return found.resolved, found.launcher, found.reason, found.history

    first = await once()
    second = await once()
    assert first == second
    resolved, launcher, reason, history = first
    assert resolved is False
    assert reason == "subject CREATE missing"
    assert launcher == LAUNCHER
    assert history is not None
    assert FEE_PROGRAM_FLAG not in str(history.get("creator_flag"))


async def test_resolved_launcher_is_passed_with_the_flag(monkeypatch) -> None:
    async def _history(*_args, **_kwargs):
        return {
            "tokens_seen": 1,
            "rugs": 0,
            "fail_window_launches": 0,
            "mints": [MINT],
            "subject_create_seen": True,
            "truncated": False,
            "rpc_errors": 0,
            "unparsed_creates": 0,
        }

    monkeypatch.setattr("pumpgrok.tools.onchain.fee_creator.run_deployer_history", _history)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getSignaturesForAddress":
            result: object = [{"signature": "oldest", "slot": 1}]
        elif method == "getTransaction":
            result = _create_tx(MINT, LAUNCHER)
        elif method == "getAccountInfo":
            result = _account(SYSTEM)
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    first = await resolve_launcher(
        _rpc(handler),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    second = await resolve_launcher(
        _rpc(handler),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert first.resolved is True
    assert second.resolved is True
    assert first.launcher == second.launcher == LAUNCHER
    assert first.history is not None and second.history is not None
    assert first.history["creator_flag"] == f"{FEE_PROGRAM_FLAG}; launcher = {LAUNCHER}"
    assert first.history["creator_flag"] == second.history["creator_flag"]
    assert first.history["fee_program_creator"] is True
    assert first.history["fee_program_unresolved"] is False
    assert check_deployer_history(first.history).status == "pass"


def test_thresholds_object_is_unchanged_for_the_normal_path() -> None:
    assert SafetyThresholds().deployer_warn_launches == 3.0


COKE_LAUNCHER = "gVDXhoGbePACvSqN7CZBtQXFW9eyJwsgudPEwSydAkx"
COKE_FAILED_PAYER = "7sNoGcoS11111111111111111111111111111111"
_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "rpc" / "fee_program" / "coke.json"
_UNREAD = (
    Path(__file__).resolve().parents[2] / "fixtures" / "rpc" / "fee_program" / "history_unread.json"
)
_CURVE = (
    Path(__file__).resolve().parents[2] / "fixtures" / "rpc" / "bonding_curve" / "aumeme_curve.json"
)


def _coke_fixture() -> dict[str, object]:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def _curve_account() -> dict[str, object]:
    raw = json.loads(_CURVE.read_text(encoding="utf-8"))
    account = raw["account"]
    assert isinstance(account, dict)
    return account


def _failed_create(mint: str, payer: str) -> dict[str, object]:
    tx = _create_tx(mint, payer)
    meta = tx["meta"]
    assert isinstance(meta, dict)
    meta["err"] = {"InstructionError": [0, "Custom"]}
    return tx


async def test_coke_creation_slot_ignores_the_failed_fee_payer(monkeypatch, tmp_path) -> None:
    """The launcher is the successful CREATE fee payer, not the failed transaction."""
    spec = _coke_fixture()
    launcher = str(spec["launcher"])
    failed_payer = str(spec["failed_fee_payer"])
    assert launcher == COKE_LAUNCHER
    assert failed_payer.startswith("7sNoGcoS")
    account = _curve_account()
    value = account["value"]
    assert isinstance(value, dict)
    state = decode_curve_account_base64(value["data"])
    slot = state.created_at_slot
    assert slot > 0
    curve = bonding_curve_address(MINT)
    block = {"transactions": [_failed_create(MINT, failed_payer), _create_tx(MINT, launcher)]}

    async def _history(*_args, **_kwargs):
        return {
            "tokens_seen": 1,
            "rugs": 0,
            "fail_window_launches": 0,
            "mints": [MINT],
            "subject_create_seen": True,
            "truncated": False,
            "rpc_errors": 0,
            "unparsed_creates": 0,
        }

    monkeypatch.setattr("pumpgrok.tools.onchain.fee_creator.run_deployer_history", _history)

    def handler(request: httpx.Request) -> httpx.Response:
        assert "api-key=" not in str(request.url).lower()
        assert request.url.query == b""
        assert request.headers.get("x-api-key") == "fee-test-key"
        body = json.loads(request.content.decode("utf-8"))
        method, params = body["method"], body["params"]
        if method == "getAccountInfo" and params[0] == curve:
            result: object = account
        elif method == "getAccountInfo" and params[0] == launcher:
            result = _account(SYSTEM)
        elif method == "getBlock":
            assert params[0] == slot
            result = block
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    rpc = RpcClient(
        ["https://mainnet.helius-rpc.com"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
        api_key=SecretStr("fee-test-key"),
        api_key_hosts=["mainnet.helius-rpc.com"],
    )
    found = await resolve_launcher(
        rpc,
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert found.resolved is True
    assert found.launcher == launcher
    assert found.launcher != failed_payer
    assert found.history is not None
    assert found.history["fee_program_creator"] is True
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    rows = _gates(top10_concentration="warn", bundler_cluster="blind")
    assert _apply_fee_program("CLEAR", rows, MINT, str(path), "paper") == "KILL"


async def test_failed_signature_is_skipped_and_the_block_miss_falls_back() -> None:
    """No creation slot: the oldest failed signature is not the fee payer."""
    spec = _coke_fixture()
    launcher = str(spec["launcher"])
    failed_payer = str(spec["failed_fee_payer"])

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        if method == "getAccountInfo":
            address = body["params"][0]
            if address == launcher:
                result: object = _account(SYSTEM)
            else:
                result = {"value": None}
        elif method == "getSignaturesForAddress":
            address = body["params"][0]
            if address == MINT:
                result = [
                    {"signature": "newer-create", "slot": 2, "err": None},
                    {
                        "signature": "older-failed",
                        "slot": 1,
                        "err": {"InstructionError": [0, "Custom"]},
                    },
                ]
            else:
                result = []
        elif method == "getTransaction":
            assert body["params"][0] == "newer-create"
            result = _create_tx(MINT, launcher)
        elif method == "getSlot":
            result = 10_000_000
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    found = await resolve_launcher(
        _rpc(handler),
        MINT,
        program_id=PUMP_FEES_PROGRAM_ID,
        index=None,
        page_limit=10,
        page_budget=2,
        fail_launches=10,
        fail_window_days=1,
        fail_rugs=1,
    )
    assert found.launcher == launcher
    assert found.launcher != failed_payer
    assert found.reason == "subject CREATE missing"


def _launcher_handler(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content.decode("utf-8"))
    method = body["method"]
    if method == "getSignaturesForAddress":
        result: object = [{"signature": "oldest", "slot": 1}]
    elif method == "getTransaction":
        result = _create_tx(MINT, LAUNCHER)
    elif method == "getAccountInfo":
        result = _account(SYSTEM)
    else:
        raise AssertionError(method)
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def _unread_fixture() -> dict[str, object]:
    loaded = json.loads(_UNREAD.read_text(encoding="utf-8"))
    history = loaded["history"]
    assert isinstance(history, dict)
    return history


async def _resolve_twice(monkeypatch, history_fn):  # type: ignore[no-untyped-def]
    monkeypatch.setattr("pumpgrok.tools.onchain.fee_creator.run_deployer_history", history_fn)

    async def once() -> tuple[bool, str, str | None, dict[str, object] | None]:
        found = await resolve_launcher(
            _rpc(_launcher_handler),
            MINT,
            program_id=PUMP_FEES_PROGRAM_ID,
            index=None,
            page_limit=10,
            page_budget=2,
            fail_launches=10,
            fail_window_days=1,
            fail_rugs=1,
        )
        history = found.history if isinstance(found.history, dict) else None
        return found.resolved, found.reason, found.launcher, history

    first = await once()
    second = await once()
    assert first == second
    return first


async def test_history_read_failure_is_blind_and_kills(monkeypatch, tmp_path) -> None:
    """The launcher is known. A failed history read is BLIND, which is KILL."""
    payload = _unread_fixture()

    async def _history(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return dict(payload)

    resolved, reason, launcher, history = await _resolve_twice(monkeypatch, _history)
    assert resolved is True
    assert reason == "history_unreadable"
    assert launcher == LAUNCHER
    assert history is not None
    assert history["fee_program_creator"] is True
    assert history["fee_program_unresolved"] is False
    assert check_deployer_history(history).status == "blind"  # type: ignore[arg-type]
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    rows = _gates(deployer="blind")
    killed = _apply_fee_program("CLEAR", rows, MINT, str(path), "paper", fee_creator=True)
    assert killed == "KILL"
    assert _apply_fee_program("CLEAR", rows, MINT, str(path), "paper") == "CLEAR"


async def test_history_data_stale_is_the_same_blind_kill(monkeypatch, tmp_path) -> None:
    async def _history(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise DataStale("onchain.deployer_history upstream failed")

    resolved, reason, _launcher, history = await _resolve_twice(monkeypatch, _history)
    assert resolved is True
    assert reason == "history_unreadable"
    assert history is not None
    assert check_deployer_history(history).status == "blind"  # type: ignore[arg-type]
    path = tmp_path / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    verdict = _apply_fee_program(
        "CLEAR", _gates(deployer="blind"), MINT, str(path), "paper", fee_creator=True
    )
    assert verdict == "KILL"
    missing = tmp_path / "missing-kills.jsonl"
    assert _apply_fee_program("CLEAR", _gates(), MINT, str(missing), "paper") == "KILL"
    assert _apply_fee_program("CLEAR", _gates(deployer="blind"), MINT, str(path), "live") == "CLEAR"


async def test_truncated_history_without_other_gaps_is_still_blind(monkeypatch) -> None:
    async def _history(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "tokens_seen": 0,
            "rugs": 0,
            "fail_window_launches": 0,
            "mints": [],
            "subject_create_seen": False,
            "truncated": True,
            "undetermined": False,
            "rpc_errors": 0,
            "subject_unreadable": False,
        }

    resolved, reason, _launcher, history = await _resolve_twice(monkeypatch, _history)
    assert resolved is True
    assert reason == "history_unreadable"
    assert history is not None
    assert check_deployer_history(history).status == "blind"  # type: ignore[arg-type]


async def test_rpc_error_count_alone_blinds_the_launcher_history(monkeypatch) -> None:
    async def _history(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        return {
            "tokens_seen": 1,
            "rugs": 0,
            "fail_window_launches": 0,
            "mints": [],
            "subject_create_seen": False,
            "truncated": False,
            "undetermined": False,
            "rpc_errors": 2,
            "subject_unreadable": False,
        }

    resolved, reason, _launcher, history = await _resolve_twice(monkeypatch, _history)
    assert resolved is True
    assert reason == "history_unreadable"
    assert history is not None
    assert int(history["rpc_errors"]) >= 1


async def test_creator_owner_read_is_fees_system_or_unreadable() -> None:
    account = _curve_account()
    value = account["value"]
    assert isinstance(value, dict)
    state = decode_curve_account_base64(value["data"])
    curve = bonding_curve_address(MINT)

    def ok(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        assert body["method"] == "getAccountInfo"
        address = body["params"][0]
        if address == curve:
            result: object = account
        elif address == state.creator:
            result = _account(PUMP_FEES_PROGRAM_ID, data=_disc())
        else:
            result = _account(SYSTEM)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    fees = await read_curve_creator_owner(_rpc(ok), MINT, PUMP_FEES_PROGRAM_ID)
    assert fees == "fees"

    def down(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "down"}}
        )

    assert await read_curve_creator_owner(_rpc(down), MINT, PUMP_FEES_PROGRAM_ID) == "unreadable"
    assert (
        await read_curve_creator_owner(_rpc(ok), "not-a-pubkey", PUMP_FEES_PROGRAM_ID)
        == "unreadable"
    )
