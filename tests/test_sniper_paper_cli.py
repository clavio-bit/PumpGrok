"""CLI path: risk verdict, ticket create, ticket approve, exec place.

The ledger and the session-kill file are under tmp. HYPERLIQUID_PRIVATE_KEY
is unset. The curve read is a fixture. No live path is opened.
"""

from __future__ import annotations

import json
import time
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path

import httpx
import pytest

from pumpgrok.cli import main
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address

MINT = "8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump"
MINT_B = "7KUy5nbNhwfxJKMLZFJG9rKAkDR9T8M9UQTQHdAmpump"
TICKET = "SOL-20261204-010"
TICKET_B = "SOL-20261204-011"
EXPIRES = "2099-01-01T00:00:00Z"
ROOT = Path(__file__).resolve().parents[1]
CURVE = ROOT / "tests" / "fixtures" / "rpc" / "bonding_curve" / "aumeme_curve.json"


def _curve() -> dict[str, object]:
    raw = json.loads(CURVE.read_text(encoding="utf-8"))
    account = raw["account"]
    assert isinstance(account, dict)
    return account


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HYPERLIQUID_PRIVATE_KEY", raising=False)
    kill = tmp_path / "kills.jsonl"
    kill.write_text("", encoding="utf-8")
    monkeypatch.setenv("PUMPGROK_SAFETY__SESSION_KILL_FILE", str(kill))
    return kill


async def _rate(_url: str) -> tuple[Decimal, str]:
    assert "api-key" not in _url.lower()
    return Decimal("100"), "fixture"


def _verdict(
    mint: str, *, flags: str = "none", verdict: str = "CLEAR", seat: str = "bot-02-risk"
) -> int:
    return main(
        [
            "risk",
            "verdict",
            "--mode",
            "paper",
            "--seat",
            seat,
            "--mint",
            mint,
            "--verdict",
            verdict,
            "--expires",
            EXPIRES,
            "--flags",
            flags,
        ]
    )


def _run(argv: list[str]) -> tuple[int, dict[str, object]]:
    out, err = StringIO(), StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(argv)
    text = out.getvalue().strip().splitlines()
    payload = json.loads(text[-1]) if text else {}
    return code, payload


def test_cli_fee_program_cap_and_human_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kill = _isolate(tmp_path, monkeypatch)
    monkeypatch.setattr("pumpgrok.cli.verbs_exec.read_quoted_rate", _rate)
    account = _curve()

    curves = {bonding_curve_address(MINT), bonding_curve_address(MINT_B)}

    def handler(request: httpx.Request) -> httpx.Response:
        assert "api-key" not in str(request.url).lower()
        assert "x-api-key" not in str(request.url).lower()
        body = json.loads(request.content.decode("utf-8"))
        method = body["method"]
        params = body["params"]
        if method == "getAccountInfo" and params[0] in curves:
            result: object = account
        elif method == "getAccountInfo":
            result = {"context": {"slot": 1}, "value": None}
        elif method == "getSignaturesForAddress":
            result = [{"signature": "flat1", "slot": 1, "err": None}]
        elif method == "getTransaction":
            result = {
                "slot": 1,
                "meta": {"err": None, "logMessages": [], "innerInstructions": []},
                "transaction": {"message": {"accountKeys": [], "instructions": []}},
            }
        elif method == "getTokenSupply":
            result = {"value": {"amount": "1000000000000000", "decimals": 6}}
        else:
            raise AssertionError(method)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    client_cls = httpx.AsyncClient

    def _client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return client_cls(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", _client)

    code, payload = _run(
        [
            "ticket",
            "create",
            "--mode",
            "paper",
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            "1",
            "--unit",
            "USDC",
            "--slippage-bps",
            "500",
        ]
    )
    assert code == 1
    assert payload["code"] == "verdict_missing"

    code, payload = _run(
        [
            "risk",
            "verdict",
            "--mode",
            "paper",
            "--seat",
            "chief",
            "--mint",
            MINT,
            "--verdict",
            "CLEAR",
            "--expires",
            EXPIRES,
            "--flags",
            "fee_program_creator",
        ]
    )
    assert code == 1
    assert payload["code"] == "seat_refused"

    assert _verdict(MINT, verdict="CONDITIONAL", flags="fee_program_creator") == 0
    code, payload = _run(
        [
            "ticket",
            "create",
            "--mode",
            "paper",
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            "2",
            "--unit",
            "USDC",
            "--slippage-bps",
            "500",
        ]
    )
    assert code == 1
    assert payload["code"] == "size_cap"

    code, created = _run(
        [
            "ticket",
            "create",
            "--mode",
            "paper",
            "--ticket",
            TICKET,
            "--mint",
            MINT,
            "--size",
            "1",
            "--unit",
            "USDC",
            "--slippage-bps",
            "500",
        ]
    )
    assert code == 0
    phrase = str(created["phrase"])
    assert phrase.endswith("1 USDC 500bps")

    code, refused = _run(
        [
            "ticket",
            "approve",
            "--mode",
            "paper",
            "--seat",
            "chief",
            "--ticket",
            TICKET,
            "--by",
            "bot-04-sniper",
            "--human-msg-ref",
            "operator-msg-1",
            "--phrase",
            phrase,
        ]
    )
    assert code == 1
    assert refused["code"] == "not_human"

    code, approved = _run(
        [
            "ticket",
            "approve",
            "--mode",
            "paper",
            "--seat",
            "chief",
            "--ticket",
            TICKET,
            "--by",
            "human",
            "--human-msg-ref",
            "operator-msg-1",
            "--phrase",
            phrase,
        ]
    )
    assert code == 0
    assert approved["human_msg_ref"] == "operator-msg-1"
    assert len(str(approved["phrase_hash"])) == 64
    assert len(str(approved["ticket_hash"])) == 64
    assert approved["fee_program_creator"] is True
    assert int(approved["size_lamports"]) == 10_000_000

    code, placed = _run(
        [
            "exec",
            "place",
            "--mode",
            "paper",
            "--seat",
            "sniper",
            "--ticket",
            TICKET,
            "--approval-id",
            str(approved["approval_id"]),
        ]
    )
    assert code == 0, placed
    assert placed["status"] == "filled"
    assert int(placed["size_lamports"]) == 10_000_000

    time.sleep(0.01)
    assert _verdict(MINT_B, verdict="CONDITIONAL", flags="fee_program_creator") == 0
    code, blocked = _run(
        [
            "ticket",
            "create",
            "--mode",
            "paper",
            "--ticket",
            TICKET_B,
            "--mint",
            MINT_B,
            "--size",
            "1",
            "--unit",
            "USDC",
            "--slippage-bps",
            "500",
        ]
    )
    assert code == 1
    assert blocked["code"] == "max_open_positions"
    assert kill.is_file()
    assert (tmp_path / "var" / "ledger.sqlite").is_file()


def test_verdict_refuses_when_the_creator_owner_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"value": None}})

    client_cls = httpx.AsyncClient

    def _client(*_args: object, **_kwargs: object) -> httpx.AsyncClient:
        return client_cls(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(httpx, "AsyncClient", _client)
    code, payload = _run(
        [
            "risk",
            "verdict",
            "--mode",
            "paper",
            "--seat",
            "bot-02-risk",
            "--mint",
            MINT,
            "--verdict",
            "CLEAR",
            "--expires",
            EXPIRES,
            "--flags",
            "none",
        ]
    )
    assert code == 1
    assert payload["code"] == "safety_report_missing"
