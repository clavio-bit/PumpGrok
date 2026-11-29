"""Bundler cluster from early buyers. Read-only RPC. No signing.

The creation slot comes from the curve account's ``created_at_slot`` when
the 206-byte tail has one, otherwise from the oldest signature on the
bonding curve. Buyers are wallets with a pump ``TradeEvent`` buy in that
slot through the next two slots. Two buyers cluster when they bought in
the same slot or were funded with SOL by the same wallet in that window.
The figure is their current token balance over supply.

``bundler_warn_supply_pct`` (10) warns and ``bundler_fail_supply_pct`` (20)
fails. A missing slot, a short page cap, a failed block, or a balance that
cannot be read is BLIND. A FAIL or WARN already proven by the buyers in
hand is kept when the read is truncated. This module never sends a
transaction and never handles a key.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.pump_events import EventDecodeError, TradeEvent, decode_program_data
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.safety.checks import CheckResult

_SYSTEM = "11111111111111111111111111111111"
_PAGE = 1000
_MAX_SIG_PAGES = 4
_SLOT_SPAN = 2
_MAX_TX = 24
_MAX_FUNDING = 16
_MAX_BALANCES = 16
_PROGRAM_DATA = "Program data: "
_WEIGHT = Decimal(0)
_HUNDRED = Decimal(100)


@dataclass(frozen=True, slots=True)
class _Buyer:
    wallet: str
    slot: int
    tokens: int


@dataclass(slots=True)
class _Early:
    buyers: list[_Buyer]
    funder_of: dict[str, str]
    incomplete: bool
    reason: str


def _blind(reason: str, thresholds: SafetyThresholds) -> CheckResult:
    return CheckResult(
        id="bundler_cluster",
        status="blind",
        value=None,
        threshold=_threshold_text(thresholds),
        weight=_WEIGHT,
        reason=reason,
    )


def _threshold_text(thresholds: SafetyThresholds) -> str:
    return (
        f"warn>={thresholds.bundler_warn_supply_pct:g}% "
        f"fail>={thresholds.bundler_fail_supply_pct:g}%"
    )


def _pubkeys(tx: dict[str, Any]) -> list[str]:
    message = tx.get("transaction", {})
    message = message.get("message", message) if isinstance(message, dict) else {}
    if not isinstance(message, dict):
        return []
    raw = message.get("accountKeys")
    if not isinstance(raw, list):
        raw = (
            tx.get("transaction", {}).get("accountKeys")
            if isinstance(tx.get("transaction"), dict)
            else []
        )
    keys: list[str] = []
    if not isinstance(raw, list):
        return keys
    for item in raw:
        if isinstance(item, str):
            keys.append(item)
        elif isinstance(item, dict) and isinstance(item.get("pubkey"), str):
            keys.append(item["pubkey"])
    return keys


def _signature(tx: dict[str, Any]) -> str | None:
    body = tx.get("transaction")
    if not isinstance(body, dict):
        return None
    sigs = body.get("signatures")
    if isinstance(sigs, list) and sigs and isinstance(sigs[0], str):
        return sigs[0]
    return None


def _creation_from_curve(result: object) -> int | None:
    if not isinstance(result, dict):
        return None
    value = result.get("value")
    if not isinstance(value, dict):
        return None
    try:
        state = decode_curve_account_base64(value.get("data"))
    except CurveDecodeError:
        return None
    if state.created_at_slot > 0:
        return state.created_at_slot
    return None


async def _oldest_slot(rpc: RpcClient, address: str) -> int | None:
    """Oldest signature slot, or None when the page cap ends on a full page."""
    before: str | None = None
    oldest: int | None = None
    for _page in range(_MAX_SIG_PAGES):
        options: dict[str, object] = {"limit": _PAGE, "commitment": "confirmed"}
        if before is not None:
            options["before"] = before
        try:
            sigs = await rpc.call(
                "getSignaturesForAddress", [address, options], retry_rpc_errors=True
            )
        except RpcError:
            return None
        if not isinstance(sigs, list) or not sigs:
            return oldest
        last = sigs[-1]
        slot = last.get("slot") if isinstance(last, dict) else None
        if isinstance(slot, int) and not isinstance(slot, bool):
            oldest = slot
        signature = last.get("signature") if isinstance(last, dict) else None
        if not isinstance(signature, str) or signature == before or len(sigs) < _PAGE:
            return oldest
        before = signature
    return None


async def _creation_slot(rpc: RpcClient, curve_account: str) -> int | None:
    try:
        result = await rpc.call(
            "getAccountInfo",
            [curve_account, {"encoding": "base64"}],
            retry_rpc_errors=True,
        )
    except RpcError:
        result = None
    slotted = _creation_from_curve(result)
    if slotted is not None:
        return slotted
    return await _oldest_slot(rpc, curve_account)


def _block_transactions(result: object) -> list[dict[str, Any]] | None:
    if not isinstance(result, dict):
        return None
    txs = result.get("transactions")
    if not isinstance(txs, list):
        return None
    return [tx for tx in txs if isinstance(tx, dict)]


def _touches(tx: dict[str, Any], wanted: set[str]) -> bool:
    return bool(wanted.intersection(_pubkeys(tx)))


async def _blocks(rpc: RpcClient, start: int) -> tuple[list[dict[str, Any]] | None, str]:
    collected: list[dict[str, Any]] = []
    for offset in range(_SLOT_SPAN + 1):
        try:
            result = await rpc.call(
                "getBlock",
                [
                    start + offset,
                    {
                        "encoding": "json",
                        "transactionDetails": "accounts",
                        "rewards": False,
                        "maxSupportedTransactionVersion": 1,
                        "commitment": "confirmed",
                    },
                ],
            )
        except RpcError:
            return None, "creation-window block was not readable"
        txs = _block_transactions(result)
        if txs is None:
            return None, "creation-window block was malformed"
        for tx in txs:
            tx["_slot"] = start + offset
        collected.extend(txs)
    return collected, ""


def _candidate_signatures(txs: list[dict[str, Any]], wanted: set[str]) -> list[str]:
    found: list[str] = []
    for tx in txs:
        if not _touches(tx, wanted):
            continue
        signature = _signature(tx)
        if signature and signature not in found:
            found.append(signature)
    return found


async def _load_tx(rpc: RpcClient, signature: str) -> dict[str, Any] | None:
    try:
        result = await rpc.call(
            "getTransaction",
            [
                signature,
                {
                    "encoding": "jsonParsed",
                    "maxSupportedTransactionVersion": 1,
                    "commitment": "confirmed",
                },
            ],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    if isinstance(result, dict):
        return result
    return None


def _failed(tx: dict[str, Any]) -> bool:
    meta = tx.get("meta")
    return isinstance(meta, dict) and meta.get("err") is not None


def _log_lines(tx: dict[str, Any]) -> list[str]:
    meta = tx.get("meta")
    if not isinstance(meta, dict):
        return []
    logs = meta.get("logMessages")
    if not isinstance(logs, list):
        return []
    return [line for line in logs if isinstance(line, str)]


def _buyers_in(tx: dict[str, Any], mint: str, slot: int) -> list[_Buyer]:
    found: list[_Buyer] = []
    for line in _log_lines(tx):
        if not line.startswith(_PROGRAM_DATA):
            continue
        try:
            event = decode_program_data(line[len(_PROGRAM_DATA) :].strip())
        except EventDecodeError:
            continue
        if not isinstance(event, TradeEvent) or not event.is_buy or event.mint != mint:
            continue
        if event.user and event.token_amount > 0:
            found.append(_Buyer(event.user, slot, event.token_amount))
    return found


def _transfer(ix: dict[str, Any]) -> tuple[str, str] | None:
    parsed = ix.get("parsed")
    if isinstance(parsed, dict) and parsed.get("type") == "transfer":
        info = parsed.get("info")
        if not isinstance(info, dict):
            return None
        source = info.get("source")
        dest = info.get("destination")
        if isinstance(source, str) and isinstance(dest, str) and source != dest:
            return source, dest
    return None


def _each_ix(tx: dict[str, Any]) -> list[dict[str, Any]]:
    message = tx.get("transaction", {})
    message = message.get("message", {}) if isinstance(message, dict) else {}
    found: list[dict[str, Any]] = []
    raw = message.get("instructions") if isinstance(message, dict) else None
    if isinstance(raw, list):
        found.extend(ix for ix in raw if isinstance(ix, dict))
    meta = tx.get("meta")
    groups = meta.get("innerInstructions") if isinstance(meta, dict) else None
    if not isinstance(groups, list):
        return found
    for group in groups:
        if not isinstance(group, dict):
            continue
        inner = group.get("instructions")
        if isinstance(inner, list):
            found.extend(ix for ix in inner if isinstance(ix, dict))
    return found


def _funders(tx: dict[str, Any], buyers: set[str]) -> dict[str, str]:
    """Buyer wallet to the SOL source that funded it in this transaction."""
    found: dict[str, str] = {}
    for ix in _each_ix(tx):
        program = ix.get("programId") or ix.get("program")
        if program not in {_SYSTEM, "system"}:
            continue
        moved = _transfer(ix)
        if moved is None:
            continue
        source, dest = moved
        if dest in buyers and source not in buyers:
            found[dest] = source
    return found


class _Union:
    """Disjoint sets of buyer wallets."""

    def __init__(self) -> None:
        self._parent: dict[str, str] = {}

    def find(self, wallet: str) -> str:
        self._parent.setdefault(wallet, wallet)
        while self._parent[wallet] != wallet:
            self._parent[wallet] = self._parent[self._parent[wallet]]
            wallet = self._parent[wallet]
        return wallet

    def link(self, group: list[str]) -> None:
        unique = list(dict.fromkeys(group))
        if len(unique) < 2:
            return
        root = self.find(unique[0])
        for other in unique[1:]:
            self._parent[self.find(other)] = root


def _components(buyers: list[_Buyer], funder_of: dict[str, str]) -> list[list[str]]:
    joined = _Union()
    by_slot: dict[int, list[str]] = defaultdict(list)
    for buyer in buyers:
        by_slot[buyer.slot].append(buyer.wallet)
    for group in by_slot.values():
        joined.link(group)
    by_source: dict[str, list[str]] = defaultdict(list)
    for wallet, source in funder_of.items():
        by_source[source].append(wallet)
    for group in by_source.values():
        joined.link(group)
    grouped: dict[str, list[str]] = defaultdict(list)
    seen: set[str] = set()
    for buyer in buyers:
        if buyer.wallet in seen:
            continue
        seen.add(buyer.wallet)
        grouped[joined.find(buyer.wallet)].append(buyer.wallet)
    return [members for members in grouped.values() if len(members) >= 2]


async def _balance(rpc: RpcClient, wallet: str, mint: str) -> int | None:
    try:
        result = await rpc.call(
            "getTokenAccountsByOwner",
            [wallet, {"mint": mint}, {"encoding": "jsonParsed"}],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    if not isinstance(result, dict):
        return None
    accounts = result.get("value")
    if not isinstance(accounts, list):
        return None
    total = 0
    for item in accounts:
        if not isinstance(item, dict):
            return None
        data = (
            item.get("account", {}).get("data") if isinstance(item.get("account"), dict) else None
        )
        parsed = data.get("parsed") if isinstance(data, dict) else None
        info = parsed.get("info") if isinstance(parsed, dict) else None
        amount = info.get("tokenAmount", {}).get("amount") if isinstance(info, dict) else None
        if not isinstance(amount, str) or not amount.isdecimal():
            return None
        total += int(amount)
    return total


async def _supply(rpc: RpcClient, mint: str) -> int | None:
    try:
        result = await rpc.call("getTokenSupply", [mint], retry_rpc_errors=True)
    except RpcError:
        return None
    value = result.get("value") if isinstance(result, dict) else None
    amount = value.get("amount") if isinstance(value, dict) else None
    if isinstance(amount, str) and amount.isdecimal() and int(amount) > 0:
        return int(amount)
    return None


def _ranked(buyers: list[_Buyer], members: set[str]) -> list[str]:
    totals: dict[str, int] = defaultdict(int)
    for buyer in buyers:
        if buyer.wallet in members:
            totals[buyer.wallet] += buyer.tokens
    return sorted(totals, key=lambda wallet: (-totals[wallet], wallet))


async def _share(
    rpc: RpcClient, buyers: list[_Buyer], members: list[str], mint: str
) -> tuple[Decimal | None, bool]:
    """Percent of supply held, and whether some clustered wallets were not read."""
    supply = await _supply(rpc, mint)
    if supply is None:
        return None, True
    ranked = _ranked(buyers, set(members))
    truncated = len(ranked) > _MAX_BALANCES
    held = 0
    for wallet in ranked[:_MAX_BALANCES]:
        balance = await _balance(rpc, wallet, mint)
        if balance is None:
            return None, True
        held += balance
    return (Decimal(held) * _HUNDRED) / Decimal(supply), truncated


def _status_row(
    pct: Decimal, *, truncated: bool, thresholds: SafetyThresholds, wallets: int
) -> CheckResult:
    fail_at = Decimal(str(thresholds.bundler_fail_supply_pct))
    warn_at = Decimal(str(thresholds.bundler_warn_supply_pct))
    text = _threshold_text(thresholds)
    shown = format(pct, "f")
    if pct >= fail_at:
        return CheckResult(
            id="bundler_cluster",
            status="fail",
            value=float(pct),
            threshold=text,
            weight=_WEIGHT,
            reason=f"clustered early buyers hold {shown}% of supply across {wallets} wallets",
        )
    if pct >= warn_at:
        return CheckResult(
            id="bundler_cluster",
            status="warn",
            value=float(pct),
            threshold=text,
            weight=_WEIGHT,
            reason=(
                f"clustered early buyers hold {shown}% of supply across {wallets} wallets"
                + ("; balance read truncated" if truncated else "")
            ),
        )
    if truncated:
        return _blind(
            f"clustered supply is at least {shown}% but the balance read was truncated",
            thresholds,
        )
    return CheckResult(
        id="bundler_cluster",
        status="pass",
        value=float(pct),
        threshold=text,
        weight=_WEIGHT,
        reason=f"clustered early buyers hold {shown}% of supply across {wallets} wallets",
    )


async def _read_early(rpc: RpcClient, mint: str, curve_account: str) -> _Early:
    slot = await _creation_slot(rpc, curve_account)
    if slot is None:
        return _Early([], {}, True, "creation slot was not reached; bundler read is incomplete")
    txs, reason = await _blocks(rpc, slot)
    if txs is None:
        return _Early([], {}, True, reason)
    wanted = {mint, curve_account}
    signatures = _candidate_signatures(txs, wanted)
    incomplete = len(signatures) > _MAX_TX
    buyers: list[_Buyer] = []
    funder_of: dict[str, str] = {}
    loaded = 0
    for signature in signatures:
        if loaded >= _MAX_TX:
            break
        loaded += 1
        tx = await _load_tx(rpc, signature)
        if tx is None:
            incomplete = True
            continue
        if _failed(tx):
            continue
        tx_slot = tx.get("slot")
        if not isinstance(tx_slot, int) or isinstance(tx_slot, bool):
            tx_slot = slot
        found = _buyers_in(tx, mint, tx_slot)
        buyers.extend(found)
        funder_of.update(_funders(tx, {buyer.wallet for buyer in found}))
    return _Early(buyers, funder_of, incomplete, "")


def _flatten(groups: list[list[str]]) -> list[str]:
    found: list[str] = []
    for group in groups:
        for wallet in group:
            if wallet not in found:
                found.append(wallet)
    return found


async def run_bundler_check(
    *,
    mint: str,
    curve_account: str,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> CheckResult:
    """Score early-buyer clusters. Incomplete data is BLIND."""
    early = await _read_early(rpc, mint, curve_account)
    if early.incomplete and not early.buyers and early.reason:
        return _blind(early.reason, thresholds)
    groups = _components(early.buyers, early.funder_of)
    members = _flatten(groups)
    if not members:
        if early.incomplete:
            return _blind(
                "early-buyer window was truncated before a cluster could be ruled out",
                thresholds,
            )
        return CheckResult(
            id="bundler_cluster",
            status="pass",
            value=0.0,
            threshold=_threshold_text(thresholds),
            weight=_WEIGHT,
            reason="no clustered early buyers in the creation slot window",
        )
    pct, balance_truncated = await _share(rpc, early.buyers, members, mint)
    if pct is None:
        return _blind("clustered buyer balances were not readable", thresholds)
    return _status_row(
        pct,
        truncated=early.incomplete or balance_truncated,
        thresholds=thresholds,
        wallets=len(members),
    )
