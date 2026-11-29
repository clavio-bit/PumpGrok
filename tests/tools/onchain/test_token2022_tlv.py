"""Token-2022 TLV: GATO's mint and synthetic fees. No network."""

from __future__ import annotations

import base64
import json
import random
import struct
from pathlib import Path

import httpx

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.replay.clock import FixtureClock
from pumpgrok.tools.onchain.rpc import RpcClient
from pumpgrok.tools.onchain.token2022_tlv import TlvDecodeError, parse_token2022_mint
from pumpgrok.tools.safety.checks.readers import check_token2022_extensions
from pumpgrok.tools.safety.checks.transfer_tax import TOKEN_2022_PROGRAM, run_transfer_tax_check

ROOT = Path(__file__).resolve().parents[2]
GATO = json.loads((ROOT / "fixtures/rpc/token2022/gato_mint.json").read_text(encoding="utf-8"))
START = 1_700_000_000.0


def _raw(name: str = "gato") -> bytes:
    payload = json.loads(
        (ROOT / f"fixtures/rpc/token2022/{name}_mint.json").read_text(encoding="utf-8")
    )
    return base64.b64decode(payload["account"]["value"]["data"][0])


def test_gato_mint_decodes_metadata_and_has_no_fee() -> None:
    mint = parse_token2022_mint(_raw("gato"))
    assert mint.decimals == 6
    assert mint.is_initialized is True
    assert mint.fee is None
    assert "metadataPointer" in mint.extensions
    assert "tokenMetadata" in mint.extensions
    assert "transferFeeConfig" not in mint.extensions


def test_every_captured_mint_decodes() -> None:
    for name in ("zentro", "aumeme", "wukong", "giant", "fusion", "togo", "gato"):
        mint = parse_token2022_mint(_raw(name))
        assert mint.decimals == 6
        assert mint.fee is None


def test_unknown_extension_is_skipped_and_a_fee_is_read() -> None:
    base = bytearray(_raw("gato")[:82])
    base.extend(b"\x00" * (165 - len(base)))
    base.append(1)
    unknown = struct.pack("<HH", 99, 4) + b"\x01\x02\x03\x04"
    older = struct.pack("<QQH", 0, 1_000, 0)
    newer = struct.pack("<QQH", 10, 9_000, 500)
    fee_payload = b"\x00" * 72 + older + newer
    fee = struct.pack("<HH", 1, len(fee_payload)) + fee_payload
    hook = struct.pack("<HH", 14, 4) + b"\x00\x00\x00\x00"
    mint = parse_token2022_mint(bytes(base) + unknown + fee + hook)
    assert "unknown_99" in mint.extensions
    assert "transferFeeConfig" in mint.extensions
    assert "transferHook" in mint.extensions
    assert mint.fee is not None
    assert mint.fee[1].bps == 500
    row = check_token2022_extensions({"extensions": mint.extensions})
    assert row.status == "fail"
    assert "transferHook" in row.reason


def test_truncated_tlv_is_malformed() -> None:
    raw = bytearray(_raw("gato"))
    del raw[-1:]
    try:
        parse_token2022_mint(bytes(raw))
        raise AssertionError("expected TlvDecodeError")
    except TlvDecodeError:
        pass


def _rpc(account: dict[str, object]) -> RpcClient:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        if body["method"] == "getAccountInfo":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": account})
        if body["method"] == "getEpochInfo":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"epoch": 1}})
        raise AssertionError(body["method"])

    return RpcClient(
        ["https://rpc.invalid"],
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        FixtureClock(start=START),
        random.Random(1),
    )


def _mint_account(raw: bytes, owner: str) -> dict[str, object]:
    return {
        "context": {"slot": 1},
        "value": {"owner": owner, "data": [base64.b64encode(raw).decode("ascii"), "base64"]},
    }


async def test_foreign_owner_on_an_82_byte_mint_is_blind() -> None:
    raw = bytearray(82)
    raw[44] = 6
    raw[45] = 1
    account = _mint_account(bytes(raw), "11111111111111111111111111111111")
    outcome = await run_transfer_tax_check(
        mint=GATO["mint"], rpc=_rpc(account), thresholds=SafetyThresholds()
    )
    assert outcome.result.status == "blind"
    assert "owner" in outcome.result.reason


async def test_unknown_extension_is_blind() -> None:
    base = bytearray(82)
    base[44] = 6
    base[45] = 1
    base.extend(b"\x00" * (165 - len(base)))
    base.append(1)
    unknown = struct.pack("<HH", 99, 4) + b"\x01\x02\x03\x04"
    raw = bytes(base) + unknown
    account = _mint_account(raw, TOKEN_2022_PROGRAM)
    outcome = await run_transfer_tax_check(
        mint=GATO["mint"], rpc=_rpc(account), thresholds=SafetyThresholds()
    )
    assert outcome.result.status == "blind"
    assert "unknown" in outcome.result.reason
    row = check_token2022_extensions({"extensions": ["unknown_99"]})
    assert row.status == "blind"


async def test_gato_base64_account_passes_transfer_tax_at_zero() -> None:
    account = GATO["account"]
    outcome = await run_transfer_tax_check(
        mint=GATO["mint"], rpc=_rpc(account), thresholds=SafetyThresholds()
    )
    assert outcome.result.status == "pass"
    assert outcome.result.value == 0
    assert outcome.result.reason
    assert TOKEN_2022_PROGRAM
