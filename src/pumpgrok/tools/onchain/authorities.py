"""Mint authority check over :class:`RpcClient` (STRUCT-002).

Port of the retired ``authority_check`` root oracle ``check_mint``. Output keys are
byte-identical to the oracle except the ``rpc`` URL echo is dropped: the
endpoint URL must never leave the client boundary (T-02-01).
"""

from __future__ import annotations

import base64
from typing import Any

from pumpgrok.core.errors import DataStale
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.onchain.token2022_tlv import TlvDecodeError, parse_token2022_mint

# Payload shapes the mint parser cannot walk; each becomes a failed check.
_MALFORMED = (ArithmeticError, AttributeError, KeyError, TypeError, ValueError)


def _mint_from_base64(mint: str, value: dict[str, Any]) -> dict[str, Any] | None:
    """Decode a raw mint when the RPC did not return ``jsonParsed``."""
    data = value.get("data")
    if not isinstance(data, list) or len(data) != 2 or data[1] != "base64":
        return None
    if not isinstance(data[0], str):
        return None
    try:
        raw = base64.b64decode(data[0], validate=True)
        owner = value.get("owner") if isinstance(value.get("owner"), str) else None
        parsed = parse_token2022_mint(raw, owner=owner)
    except (ValueError, TlvDecodeError):
        return None
    return {
        "ok": True,
        "mint": mint,
        "mintAuthority": parsed.mint_authority,
        "freezeAuthority": parsed.freeze_authority,
        "decimals": parsed.decimals,
        "supply": str(parsed.supply),
        "isInitialized": parsed.is_initialized,
        "extensions": parsed.extensions,
        "hasMintAuthority": parsed.mint_authority is not None,
        "hasFreezeAuthority": parsed.freeze_authority is not None,
    }


async def check_mint(mint: str, rpc: RpcClient) -> dict[str, Any]:
    """Return authority flags for ``mint``; ``ok: False`` when absent or on error."""
    try:
        result = await rpc.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        if result is None or result.get("value") is None:
            return {"ok": False, "error": "Mint account not found or not a token mint"}

        value = result["value"]
        data = value.get("data", {})
        if not isinstance(data, dict):
            raw_mint = _mint_from_base64(mint, value)
            return raw_mint or {
                "ok": False,
                "error": "Mint account not found or not a token mint",
            }
        parsed = data.get("parsed", {})
        info = parsed.get("info", {})

        mint_authority = info.get("mintAuthority")
        freeze_authority = info.get("freezeAuthority")
        decimals = info.get("decimals")
        supply = info.get("supply")
        is_initialized = info.get("isInitialized")
        if decimals is None or is_initialized is None:
            return {"ok": False, "error": "Mint account not found or not a token mint"}
        extensions = info.get("extensions") or []

        return {
            "ok": True,
            "mint": mint,
            "mintAuthority": mint_authority,
            "freezeAuthority": freeze_authority,
            "decimals": decimals,
            "supply": supply,
            "isInitialized": is_initialized,
            "extensions": extensions,
            "hasMintAuthority": mint_authority is not None,
            "hasFreezeAuthority": freeze_authority is not None,
        }
    except (RpcError, DataStale) as exc:
        return {"ok": False, "error": str(exc), "mint": mint}
    except _MALFORMED:
        return {"ok": False, "error": "authority check failed", "mint": mint}
