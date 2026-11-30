"""Bundler cluster from early buyers. Read-only RPC. No signing.

The creation slot comes from the curve account's ``created_at_slot`` when
the 206-byte tail has one, otherwise from the oldest signature on the
bonding curve. Buyers are wallets with a pump ``TradeEvent`` buy in that
slot through the next two slots. Two buyers cluster when they bought in
the same slot or were funded with SOL by the same wallet in that window.
The scored figure is tokens bought by the largest cluster over supply.
Still-held percent is reported and does not decide.

``bundler_warn_supply_pct`` (10) warns and does not cap the verdict.
``bundler_fail_supply_pct`` (20) fails and caps CLEAR at CONDITIONAL.
A missing slot, a buyer cap, a funder lookback that is not exhausted,
truncated logs, or a failed block is BLIND, never PASS. This module
never sends a transaction and never handles a key.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.pump_events import EventDecodeError, TradeEvent, decode_program_data
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.safety.checks import CheckResult

_SYSTEM = "11111111111111111111111111111111"
_PAGE = 1000
_MAX_SIG_PAGES = 4
_SLOT_SPAN = 2
_MAX_BALANCES = 64
_FUNDER_SLOT_GAP = 25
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
    undecodable: int = 0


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


def _log_gap(tx: dict[str, Any]) -> str | None:
    """A truncated or missing log stream. Empty inner instructions are complete."""
    meta = tx.get("meta")
    if not isinstance(meta, dict):
        return "transaction meta missing"
    if "innerInstructions" not in meta:
        return "inner instructions missing"
    logs = meta.get("logMessages")
    if not isinstance(logs, list):
        return "transaction logs missing"
    for line in logs:
        if isinstance(line, str) and "Log truncated" in line:
            return "logs truncated"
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


def _buyers_in(tx: dict[str, Any], mint: str, slot: int) -> tuple[list[_Buyer], int]:
    found: list[_Buyer] = []
    undecodable = 0
    for line in _log_lines(tx):
        if not line.startswith(_PROGRAM_DATA):
            continue
        try:
            event = decode_program_data(line[len(_PROGRAM_DATA) :].strip())
        except EventDecodeError:
            undecodable += 1
            continue
        if not isinstance(event, TradeEvent) or not event.is_buy or event.mint != mint:
            continue
        if event.user and event.token_amount > 0:
            found.append(_Buyer(event.user, slot, event.token_amount))
    return found, undecodable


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


async def _held(
    rpc: RpcClient, buyers: list[_Buyer], members: list[str], mint: str
) -> tuple[int | None, bool]:
    """Tokens still held by ``members``. The bool is true when a balance was missed."""
    del buyers
    total = 0
    for wallet in members[:_MAX_BALANCES]:
        balance = await _balance(rpc, wallet, mint)
        if balance is None:
            return None, True
        total += balance
    if len(members) > _MAX_BALANCES:
        return None, True
    return total, False


def _largest_group(groups: list[list[str]], buyers: list[_Buyer]) -> tuple[list[str], int]:
    """The cluster that bought the most tokens. Ties break toward more wallets."""
    best: list[str] = []
    best_tokens = -1
    for group in groups:
        members = set(group)
        bought = sum(buyer.tokens for buyer in buyers if buyer.wallet in members)
        if bought > best_tokens or (bought == best_tokens and len(group) > len(best)):
            best = group
            best_tokens = bought
    return best, max(best_tokens, 0)


def _status_row(
    bought_pct: Decimal,
    held_pct: Decimal | None,
    *,
    thresholds: SafetyThresholds,
    wallets: int,
) -> CheckResult:
    """Status follows tokens bought. Held is reported and does not decide."""
    fail_at = Decimal(str(thresholds.bundler_fail_supply_pct))
    warn_at = Decimal(str(thresholds.bundler_warn_supply_pct))
    text = _threshold_text(thresholds)
    bought = format(bought_pct, "f")
    held = "unread" if held_pct is None else format(held_pct, "f")
    reason = f"largest cluster bought {bought}% of supply ({wallets} wallets); still held {held}%"
    if bought_pct >= fail_at:
        status: Literal["pass", "warn", "fail"] = "fail"
    elif bought_pct >= warn_at:
        status = "warn"
    else:
        status = "pass"
    return CheckResult(
        id="bundler_cluster",
        status=status,
        value=float(bought_pct),
        threshold=text,
        weight=_WEIGHT,
        reason=reason,
    )


async def _read_early(  # noqa: C901
    rpc: RpcClient, mint: str, curve_account: str, thresholds: SafetyThresholds
) -> _Early:
    slot = await _creation_slot(rpc, curve_account)
    if slot is None:
        return _Early([], {}, True, "creation slot was not reached; bundler read is incomplete")
    txs, reason = await _blocks(rpc, slot)
    if txs is None:
        return _Early([], {}, True, reason)
    wanted = {mint, curve_account}
    signatures = _candidate_signatures(txs, wanted)
    cap = max(1, int(thresholds.bundler_buyer_cap))
    incomplete = len(signatures) > cap
    cap_reason = f"early-buyer cap {cap} hit; {len(signatures)} transactions in the window"
    buyers: list[_Buyer] = []
    funder_of: dict[str, str] = {}
    undecodable = 0
    log_gap = ""
    for signature in signatures[:cap]:
        tx = await _load_tx(rpc, signature)
        if tx is None:
            incomplete = True
            continue
        gap = _log_gap(tx)
        if gap is not None:
            log_gap = gap
            incomplete = True
            continue
        if _failed(tx):
            continue
        tx_slot = tx.get("slot")
        if not isinstance(tx_slot, int) or isinstance(tx_slot, bool):
            tx_slot = slot
        found, bad = _buyers_in(tx, mint, tx_slot)
        buyers.extend(found)
        undecodable += bad
        funder_of.update(_funders(tx, {buyer.wallet for buyer in found}))
    failed_hop = await _prior_funders(rpc, buyers, funder_of, thresholds)
    if failed_hop:
        incomplete = True
    if undecodable:
        reason = f"undecodable program events={undecodable}"
        incomplete = True
    elif log_gap:
        reason = log_gap
    elif incomplete and len(signatures) > cap:
        reason = cap_reason
    return _Early(buyers, funder_of, incomplete, reason, undecodable)


def _buy_slot(buyers: list[_Buyer], wallet: str) -> int:
    slots = [buyer.slot for buyer in buyers if buyer.wallet == wallet]
    return min(slots) if slots else 0


async def _signature_page(
    rpc: RpcClient, wallet: str, *, limit: int, before: str | None
) -> list[object] | None:
    options: dict[str, object] = {"limit": limit, "commitment": "confirmed"}
    if before is not None:
        options["before"] = before
    try:
        sigs = await rpc.call(
            "getSignaturesForAddress",
            [wallet, options],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    if not isinstance(sigs, list):
        return None
    return sigs


async def _one_funder(  # noqa: C901
    rpc: RpcClient,
    buyers: list[_Buyer],
    wallet: str,
    funder_of: dict[str, str],
    *,
    page_limit: int,
    page_budget: int,
) -> bool:
    """True when this wallet's lookback did not reach the end of the window."""
    buy_slot = _buy_slot(buyers, wallet)
    before: str | None = None
    for _page in range(page_budget):
        sigs = await _signature_page(rpc, wallet, limit=page_limit, before=before)
        if sigs is None:
            return True
        for entry in sigs:
            if wallet in funder_of:
                break
            if not isinstance(entry, dict):
                continue
            slot = entry.get("slot")
            signature = entry.get("signature")
            if (
                isinstance(slot, bool)
                or not isinstance(slot, int)
                or not isinstance(signature, str)
                or slot >= buy_slot
                or buy_slot - slot > _FUNDER_SLOT_GAP
            ):
                continue
            tx = await _load_tx(rpc, signature)
            if tx is None:
                return True
            found = _funders(tx, {wallet})
            if wallet in found:
                funder_of[wallet] = found[wallet]
        if wallet in funder_of:
            return False
        if len(sigs) < page_limit:
            return False
        last = sigs[-1].get("signature") if isinstance(sigs[-1], dict) else None
        if not isinstance(last, str) or last == before:
            return True
        before = last
    return True


async def _prior_funders(
    rpc: RpcClient,
    buyers: list[_Buyer],
    funder_of: dict[str, str],
    thresholds: SafetyThresholds,
) -> bool:
    """Fill funders for every early buyer. True when any lookback is unfinished."""
    wallets = list(dict.fromkeys(buyer.wallet for buyer in buyers if buyer.wallet not in funder_of))
    page_limit = max(1, int(thresholds.bundler_funder_page_limit))
    page_budget = max(1, int(thresholds.bundler_funder_page_budget))
    for wallet in wallets:
        unfinished = await _one_funder(
            rpc,
            buyers,
            wallet,
            funder_of,
            page_limit=page_limit,
            page_budget=page_budget,
        )
        if unfinished:
            return True
    return False


async def run_bundler_check(
    *,
    mint: str,
    curve_account: str,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> CheckResult:
    """Score the largest early-buyer cluster by tokens bought. Incomplete data is BLIND."""
    early = await _read_early(rpc, mint, curve_account, thresholds)
    if early.undecodable:
        detail = early.reason or f"undecodable program events={early.undecodable}"
        return _blind(detail, thresholds)
    if early.incomplete:
        detail = early.reason or (
            "early-buyer window was truncated before a cluster could be ruled out"
        )
        return _blind(detail, thresholds)
    groups = _components(early.buyers, early.funder_of)
    members, bought = _largest_group(groups, early.buyers)
    if not members:
        return CheckResult(
            id="bundler_cluster",
            status="pass",
            value=0.0,
            threshold=_threshold_text(thresholds),
            weight=_WEIGHT,
            reason=(
                "no clustered early buyers in the creation slot window; bought 0%; still held 0%"
            ),
        )
    supply = await _supply(rpc, mint)
    if supply is None:
        return _blind("token supply was not readable", thresholds)
    bought_pct = (Decimal(bought) * _HUNDRED) / Decimal(supply)
    held_raw, held_failed = await _held(rpc, early.buyers, members, mint)
    held_pct = None
    if not held_failed and held_raw is not None:
        held_pct = (Decimal(held_raw) * _HUNDRED) / Decimal(supply)
    return _status_row(
        bought_pct,
        held_pct,
        thresholds=thresholds,
        wallets=len(members),
    )
