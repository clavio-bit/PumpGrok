"""Budget-bounded signature walks for the creator, funder, and curve checks.

Read-only. Nothing here signs, sends, or puts a key in a URL or a log line.
A short page ends the walk. A full page at the budget, a failed read, or
truncated logs is an incomplete walk and the caller stays BLIND unless a
FAIL is already proven.
"""

from __future__ import annotations

from typing import Any

from pumpgrok.tools.onchain.pump_events import EventDecodeError, PumpEvent, decode_program_data
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

_SYSTEM = "11111111111111111111111111111111"
_PROGRAM_DATA = "Program data: "
_TX_ENCODING = {
    "encoding": "jsonParsed",
    "maxSupportedTransactionVersion": 1,
    "commitment": "confirmed",
}


def account_keys(tx: dict[str, Any]) -> list[str]:
    """Account pubkeys in message order. Parsed and legacy shapes both work."""
    message = tx.get("transaction", {})
    message = message.get("message", message) if isinstance(message, dict) else {}
    raw = message.get("accountKeys") if isinstance(message, dict) else None
    keys: list[str] = []
    if not isinstance(raw, list):
        return keys
    for item in raw:
        if isinstance(item, str):
            keys.append(item)
        elif isinstance(item, dict) and isinstance(item.get("pubkey"), str):
            keys.append(str(item["pubkey"]))
    return keys


def log_gap(tx: dict[str, Any]) -> str | None:
    """Why this transaction cannot be trusted, or None when the logs are complete."""
    meta = tx.get("meta")
    if not isinstance(meta, dict):
        return "transaction meta missing"
    logs = meta.get("logMessages")
    if not isinstance(logs, list):
        return "transaction logs missing"
    for line in logs:
        if isinstance(line, str) and "Log truncated" in line:
            return "logs truncated"
    return None


def _instructions(tx: dict[str, Any]) -> list[dict[str, Any]]:
    message = tx.get("transaction", {})
    message = message.get("message", {}) if isinstance(message, dict) else {}
    found: list[dict[str, Any]] = []
    raw = message.get("instructions") if isinstance(message, dict) else None
    if isinstance(raw, list):
        found.extend(item for item in raw if isinstance(item, dict))
    meta = tx.get("meta")
    groups = meta.get("innerInstructions") if isinstance(meta, dict) else None
    if not isinstance(groups, list):
        return found
    for group in groups:
        if not isinstance(group, dict):
            continue
        inner = group.get("instructions")
        if isinstance(inner, list):
            found.extend(item for item in inner if isinstance(item, dict))
    return found


def system_transfers(tx: dict[str, Any]) -> list[tuple[str, str]]:
    """SOL system transfers as ``(source, destination)``. Other programs are ignored."""
    found: list[tuple[str, str]] = []
    for ix in _instructions(tx):
        program = ix.get("programId") or ix.get("program")
        if program not in {_SYSTEM, "system"}:
            continue
        parsed = ix.get("parsed")
        if not isinstance(parsed, dict) or parsed.get("type") != "transfer":
            continue
        info = parsed.get("info")
        if not isinstance(info, dict):
            continue
        source = info.get("source")
        dest = info.get("destination")
        if isinstance(source, str) and isinstance(dest, str) and source != dest:
            found.append((source, dest))
    return found


def _token_amount(row: dict[str, Any]) -> int | None:
    ui = row.get("uiTokenAmount")
    if not isinstance(ui, dict):
        return None
    raw = ui.get("amount")
    if isinstance(raw, str) and raw.isdigit():
        return int(raw)
    return None


def _token_owner(row: dict[str, Any], keys: list[str]) -> str | None:
    owner = row.get("owner")
    if isinstance(owner, str) and owner:
        return owner
    index = row.get("accountIndex")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(keys):
        return keys[index]
    return None


def _balance_side(rows: object, mint: str, keys: list[str]) -> dict[str, int]:
    side: dict[str, int] = {}
    if not isinstance(rows, list):
        return side
    for row in rows:
        if not isinstance(row, dict) or row.get("mint") != mint:
            continue
        owner = _token_owner(row, keys)
        amount = _token_amount(row)
        if owner is None or amount is None:
            continue
        side[owner] = side.get(owner, 0) + amount
    return side


def token_deltas(tx: dict[str, Any], mint: str) -> dict[str, int]:
    """Owner to net raw-token change. Missing balance arrays are an empty move."""
    meta = tx.get("meta")
    if not isinstance(meta, dict):
        return {}
    keys = account_keys(tx)
    pre = _balance_side(meta.get("preTokenBalances"), mint, keys)
    post = _balance_side(meta.get("postTokenBalances"), mint, keys)
    deltas: dict[str, int] = {}
    for owner in set(pre) | set(post):
        delta = post.get(owner, 0) - pre.get(owner, 0)
        if delta != 0:
            deltas[owner] = delta
    return deltas


def program_events(tx: dict[str, Any]) -> tuple[list[PumpEvent], int]:
    """Decoded pump events and how many ``Program data`` lines did not decode."""
    meta = tx.get("meta")
    logs = meta.get("logMessages") if isinstance(meta, dict) else None
    events: list[PumpEvent] = []
    bad = 0
    if not isinstance(logs, list):
        return events, bad
    for line in logs:
        if not isinstance(line, str) or not line.startswith(_PROGRAM_DATA):
            continue
        try:
            events.append(decode_program_data(line[len(_PROGRAM_DATA) :].strip()))
        except EventDecodeError:
            bad += 1
    return events, bad


async def _signature_page(
    rpc: RpcClient, address: str, limit: int, before: str | None
) -> list[object] | None:
    options: dict[str, object] = {"limit": limit, "commitment": "confirmed"}
    if before is not None:
        options["before"] = before
    try:
        sigs = await rpc.call(
            "getSignaturesForAddress",
            [address, options],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    if not isinstance(sigs, list):
        return None
    return sigs


async def signature_entries(
    rpc: RpcClient, address: str, *, limit: int, budget: int
) -> tuple[list[dict[str, Any]], bool, str]:
    """Newest-first signature rows, whether the walk finished, and why it stopped."""
    before: str | None = None
    found: list[dict[str, Any]] = []
    for _page in range(max(1, budget)):
        page = await _signature_page(rpc, address, limit, before)
        if page is None:
            return found, False, "rpc_error"
        for entry in page:
            if isinstance(entry, dict) and isinstance(entry.get("signature"), str):
                found.append(entry)
        if len(page) < limit:
            return found, True, ""
        last = page[-1].get("signature") if isinstance(page[-1], dict) else None
        if not isinstance(last, str) or last == before:
            return found, False, "signature_cap"
        before = last
    return found, False, "signature_cap"


async def load_transactions(
    rpc: RpcClient, entries: list[dict[str, Any]]
) -> tuple[list[tuple[int, dict[str, Any]]], bool, str]:
    """Successful transactions as ``(slot, tx)``. A gap stops the walk."""
    loaded: list[tuple[int, dict[str, Any]]] = []
    for entry in entries:
        if entry.get("err") is not None:
            continue
        signature = entry.get("signature")
        if not isinstance(signature, str):
            return loaded, False, "rpc_error"
        try:
            tx = await rpc.call(
                "getTransaction",
                [signature, _TX_ENCODING],
                retry_rpc_errors=True,
            )
        except RpcError:
            return loaded, False, "rpc_error"
        if not isinstance(tx, dict):
            return loaded, False, "rpc_error"
        gap = log_gap(tx)
        if gap is not None:
            return loaded, False, gap
        if isinstance(tx.get("meta"), dict) and tx["meta"].get("err") is not None:
            continue
        slot = entry.get("slot")
        loaded.append((slot if isinstance(slot, int) and not isinstance(slot, bool) else 0, tx))
    return loaded, True, ""


async def read_supply(rpc: RpcClient, mint: str) -> int | None:
    """Raw token supply, or None when the read cannot be used."""
    try:
        result = await rpc.call("getTokenSupply", [mint], retry_rpc_errors=True)
    except RpcError:
        return None
    value = result.get("value") if isinstance(result, dict) else None
    amount = value.get("amount") if isinstance(value, dict) else None
    if isinstance(amount, str) and amount.isdigit() and int(amount) > 0:
        return int(amount)
    return None
