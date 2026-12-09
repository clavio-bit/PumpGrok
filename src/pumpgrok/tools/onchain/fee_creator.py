"""Paper-only fee-program creator rule.

The bonding-curve creator qualifies only when its account is owned by the
pump fees program and the data starts with the ``SharingConfig`` discriminator
from the official IDL. A system-owned creator stays on the existing scan.
"""

from __future__ import annotations

import base64
import hashlib
from dataclasses import dataclass
from typing import Any

from pumpgrok.core.errors import DataStale
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account
from pumpgrok.tools.onchain.deployer_history import (
    _CREATE_DISCS,
    _PROGRAM_DATA,
    DeployerHistoryIn,
    _each_instruction,
    _ix_accounts,
    _ix_data,
    _log_lines,
    _program_id,
    run_deployer_history,
)
from pumpgrok.tools.onchain.helius_creates import CreateIndexConfig
from pumpgrok.tools.onchain.pump_events import CreateEvent, EventDecodeError, decode_program_data
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM, PdaError
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

# pump-fun/pump-public-docs idl/pump_fees.json ``address``.
PUMP_FEES_PROGRAM_ID = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
# Same file, account ``SharingConfig`` discriminator. Matches sha256("account:SharingConfig")[:8].
SHARING_CONFIG_DISCRIMINATOR = bytes((216, 74, 9, 0, 56, 140, 93, 75))
FEE_PROGRAM_FLAG = "creator = fee program"
UNRESOLVED = "fee_program_unresolved"


def sharing_config_discriminator() -> bytes:
    """Anchor account discriminator for ``SharingConfig``."""
    return hashlib.sha256(b"account:SharingConfig").digest()[:8]


@dataclass(frozen=True, slots=True)
class LauncherResolution:
    """A system-owned launcher, or why the fees-program creator stayed unresolved."""

    resolved: bool
    launcher: str | None
    history: dict[str, object] | None
    reason: str


def _b64_data(value: dict[str, Any]) -> bytes | None:
    data = value.get("data")
    raw = data[0] if isinstance(data, list) and data else data
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return base64.b64decode(raw, validate=True)
    except ValueError:
        return None


def classify_account(value: object, program_id: str) -> str:  # noqa: PLR0911
    """``system``, ``fees``, ``other``, or ``unreadable``.

    A missing account is an unfunded system wallet. An executable account, or
    a fees-program account that is not ``SharingConfig``, is ``other``.
    """
    if value is None:
        return "system"
    if not isinstance(value, dict):
        return "unreadable"
    owner = value.get("owner")
    executable = value.get("executable")
    if not isinstance(owner, str) or not owner or not isinstance(executable, bool):
        return "unreadable"
    if executable:
        return "other"
    if owner == SYSTEM_PROGRAM:
        return "system"
    if owner != program_id:
        return "other"
    raw = _b64_data(value)
    if raw is None or len(raw) < 8:
        return "unreadable"
    if raw[:8] == SHARING_CONFIG_DISCRIMINATOR:
        return "fees"
    return "other"


async def creator_kind(rpc: RpcClient, creator: str, program_id: str) -> str:
    """Owner class of ``creator``. An RPC failure is ``unreadable``."""
    try:
        result = await rpc.call("getAccountInfo", [creator, {"encoding": "base64"}])
    except RpcError:
        return "unreadable"
    if not isinstance(result, dict) or "value" not in result:
        return "unreadable"
    return classify_account(result.get("value"), program_id)


def _fee_payer(tx: dict[str, Any]) -> str | None:
    body = tx.get("transaction")
    message = body.get("message") if isinstance(body, dict) else None
    if not isinstance(message, dict):
        return None
    keys = message.get("accountKeys")
    if not isinstance(keys, list):
        return None
    for item in keys:
        if isinstance(item, dict) and item.get("signer") is True:
            pubkey = item.get("pubkey")
            if isinstance(pubkey, str) and pubkey:
                return pubkey
    first = keys[0] if keys else None
    if isinstance(first, str):
        return first
    if isinstance(first, dict):
        pubkey = first.get("pubkey")
        if isinstance(pubkey, str) and pubkey:
            return pubkey
    return None


def tx_creates_mint(tx: dict[str, Any], mint: str) -> bool:
    """True when the transaction contains a pump CREATE for ``mint``."""
    for ix, keys in _each_instruction(tx):
        if _program_id(ix, keys) != PUMP_PROGRAM:
            continue
        data = _ix_data(ix)
        if data is None or data[:8] not in _CREATE_DISCS:
            continue
        accounts = _ix_accounts(ix, keys)
        if accounts and accounts[0] == mint:
            return True
    for line in _log_lines(tx):
        if not line.startswith(_PROGRAM_DATA):
            continue
        try:
            event = decode_program_data(line[len(_PROGRAM_DATA) :].strip())
        except EventDecodeError:
            continue
        if isinstance(event, CreateEvent) and event.mint == mint:
            return True
    return False


def _tx_failed(tx: dict[str, Any]) -> bool:
    """A landed transaction with ``meta.err`` set did not succeed."""
    meta = tx.get("meta")
    return isinstance(meta, dict) and meta.get("err") is not None


def _signature_failed(entry: dict[str, Any]) -> bool:
    """``getSignaturesForAddress`` sets ``err`` on a failed transaction."""
    return "err" in entry and entry.get("err") is not None


async def _creation_slot(rpc: RpcClient, mint: str) -> int | None:
    """Bonding-curve ``created_at_slot``, or None when the account cannot supply one."""
    slot: int | None = None
    try:
        address = bonding_curve_address(mint)
    except PdaError:
        address = ""
    result: object = None
    if address:
        try:
            result = await rpc.call(
                "getAccountInfo",
                [address, {"encoding": "base64"}],
                retry_rpc_errors=True,
            )
        except RpcError:
            result = None
    value = result.get("value") if isinstance(result, dict) else None
    raw = _b64_data(value) if isinstance(value, dict) else None
    if raw is not None:
        try:
            state = decode_curve_account(raw)
        except CurveDecodeError:
            state = None
        if state is not None and state.created_at_slot > 0:
            slot = state.created_at_slot
    return slot


async def _create_in_block(
    rpc: RpcClient, slot: int, mint: str
) -> tuple[dict[str, Any] | None, str]:
    """The successful pump CREATE for ``mint`` in ``slot``.

    ``missing`` means the block did not contain one, so the signature walk may
    run. ``ambiguous`` and ``rpc_error`` stay unresolved and do not fall back.
    """
    try:
        result = await rpc.call(
            "getBlock",
            [
                slot,
                {
                    "encoding": "jsonParsed",
                    "transactionDetails": "full",
                    "rewards": False,
                    "maxSupportedTransactionVersion": 1,
                    "commitment": "confirmed",
                },
            ],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None, "rpc_error"
    if not isinstance(result, dict):
        return None, "rpc_error"
    txs = result.get("transactions")
    if not isinstance(txs, list):
        return None, "rpc_error"
    found: list[dict[str, Any]] = []
    for tx in txs:
        if not isinstance(tx, dict) or _tx_failed(tx):
            continue
        if tx_creates_mint(tx, mint):
            found.append(tx)
    if not found:
        return None, "missing"
    payers = {_fee_payer(tx) for tx in found}
    if len(found) > 1 and (len(payers) != 1 or None in payers):
        return None, "ambiguous"
    return found[0], ""


async def _oldest_signature(  # noqa: C901, PLR0911, PLR0912
    rpc: RpcClient, mint: str, *, page_limit: int, page_budget: int
) -> tuple[str | None, str]:
    """Oldest successful signature, inside the page budget. Failed rows are skipped."""
    before: str | None = None
    oldest: str | None = None
    saw_any = False
    limit = max(1, min(page_limit, 1000))
    for _page in range(max(1, page_budget)):
        options: dict[str, object] = {"limit": limit, "commitment": "confirmed"}
        if before is not None:
            options["before"] = before
        try:
            sigs = await rpc.call("getSignaturesForAddress", [mint, options], retry_rpc_errors=True)
        except RpcError:
            return None, "rpc_error"
        if not isinstance(sigs, list):
            return None, "rpc_error"
        if not sigs:
            break
        saw_any = True
        last = sigs[-1]
        if not isinstance(last, dict):
            return None, "rpc_error"
        signature = last.get("signature")
        if not isinstance(signature, str) or not signature:
            return None, "rpc_error"
        for entry in sigs:
            if not isinstance(entry, dict) or _signature_failed(entry):
                continue
            candidate = entry.get("signature")
            if isinstance(candidate, str) and candidate:
                oldest = candidate
        if len(sigs) < limit:
            break
        if signature == before:
            return None, "signature_cap"
        before = signature
    else:
        return None, "signature_cap"
    if oldest is None:
        return None, "no_signatures" if not saw_any else "no successful signature"
    return oldest, ""


async def _load_transaction(rpc: RpcClient, signature: str) -> dict[str, Any] | None:
    try:
        tx = await rpc.call(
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
    if not isinstance(tx, dict):
        return None
    return tx


def _scan_failed(history: dict[str, Any]) -> bool:
    """True when the launcher history read itself failed.

    A finished scan that simply did not contain the subject CREATE is not a
    read failure. RPC errors, a budget stop, an undetermined window, or an
    unreadable subject are.
    """
    if history.get("subject_unreadable") is True or history.get("undetermined") is True:
        return True
    if history.get("truncated") is True:
        return True
    rpc_errors = history.get("rpc_errors")
    return isinstance(rpc_errors, int) and not isinstance(rpc_errors, bool) and rpc_errors > 0


def _blind_history(payer: str, history: dict[str, Any] | None, reason: str) -> LauncherResolution:
    """Launcher found, history unread. The deployer check stays BLIND, which KILLs."""
    row: dict[str, Any] = dict(history or {})
    row["fee_program_creator"] = True
    row["fee_program_unresolved"] = False
    row["creator_owner"] = "fees"
    row["truncated"] = True
    row["undetermined"] = True
    row["subject_unreadable"] = True
    rpc_errors = row.get("rpc_errors")
    counted = rpc_errors if isinstance(rpc_errors, int) and not isinstance(rpc_errors, bool) else 0
    row["rpc_errors"] = max(counted, 1)
    row.setdefault("tokens_seen", 0)
    row.setdefault("rugs", 0)
    row.setdefault("fail_window_launches", 0)
    row.setdefault("unparsed_creates", 0)
    row.setdefault("mints", [])
    row["creator_flag"] = f"{FEE_PROGRAM_FLAG}; launcher = {payer}; history unreadable"
    return LauncherResolution(True, payer, row, reason)


async def _launcher_history(
    rpc: RpcClient,
    payer: str,
    mint: str,
    *,
    index: CreateIndexConfig | None,
    fail_launches: int,
    fail_window_days: int,
    fail_rugs: int,
) -> LauncherResolution | dict[str, Any]:
    """History for a known launcher, or a BLIND resolution when the read fails."""
    try:
        history = await run_deployer_history(
            DeployerHistoryIn(creator=payer, subject_mint=mint),
            rpc,
            fail_launches=fail_launches,
            fail_window_days=fail_window_days,
            fail_rugs=fail_rugs,
            index=index,
            count_seeded_subject=False,
        )
    except (DataStale, RpcError):
        return _blind_history(payer, None, "history_unreadable")
    history["fee_program_creator"] = True
    if history.get("subject_create_seen") is True:
        return history
    if _scan_failed(history):
        return _blind_history(payer, history, "history_unreadable")
    return LauncherResolution(False, payer, history, "subject CREATE missing")


def _resolved_history(payer: str, history: dict[str, Any]) -> LauncherResolution:
    """A finished scan of a system-owned launcher."""
    history["creator_owner"] = "fees"
    history["creator_flag"] = f"{FEE_PROGRAM_FLAG}; launcher = {payer}"
    history["fee_program_unresolved"] = False
    return LauncherResolution(True, payer, history, "")


async def _judge_create(  # noqa: PLR0911
    rpc: RpcClient,
    tx: dict[str, Any],
    mint: str,
    *,
    program_id: str,
    index: CreateIndexConfig | None,
    fail_launches: int,
    fail_window_days: int,
    fail_rugs: int,
) -> LauncherResolution:
    """Fee payer of one successful CREATE, then the launcher history scan."""
    if _tx_failed(tx):
        return LauncherResolution(False, None, None, "failed transaction")
    if not tx_creates_mint(tx, mint):
        return LauncherResolution(False, None, None, "earliest tx is not a CREATE")
    payer = _fee_payer(tx)
    if payer is None:
        return LauncherResolution(False, None, None, "fee payer missing")
    kind = await creator_kind(rpc, payer, program_id)
    if kind == "unreadable":
        return LauncherResolution(False, None, None, "rpc_error")
    if kind != "system":
        return LauncherResolution(False, None, None, "non-System signer")
    found = await _launcher_history(
        rpc,
        payer,
        mint,
        index=index,
        fail_launches=fail_launches,
        fail_window_days=fail_window_days,
        fail_rugs=fail_rugs,
    )
    if isinstance(found, LauncherResolution):
        return found
    return _resolved_history(payer, found)


async def read_curve_creator_owner(rpc: RpcClient, mint: str, program_id: str) -> str:
    """Owner class of the bonding-curve creator. An unread account is ``unreadable``.

    ``fees`` means the creator account is owned by ``program_id`` and starts
    with the SharingConfig discriminator. This is a getAccountInfo read only.
    """
    try:
        address = bonding_curve_address(mint)
    except PdaError:
        return "unreadable"
    try:
        result = await rpc.call("getAccountInfo", [address, {"encoding": "base64"}])
    except RpcError:
        return "unreadable"
    value = result.get("value") if isinstance(result, dict) else None
    raw = _b64_data(value) if isinstance(value, dict) else None
    if raw is None:
        return "unreadable"
    try:
        creator = decode_curve_account(raw).creator
    except CurveDecodeError:
        return "unreadable"
    if not creator:
        return "unreadable"
    return await creator_kind(rpc, creator, program_id)


async def resolve_launcher(
    rpc: RpcClient,
    mint: str,
    *,
    program_id: str,
    index: CreateIndexConfig | None,
    page_limit: int,
    page_budget: int,
    fail_launches: int,
    fail_window_days: int,
    fail_rugs: int,
) -> LauncherResolution:
    """Launcher is the fee payer of the successful CREATE.

    The bonding curve's creation slot is read with ``getBlock`` first. A
    failed transaction in that block is ignored. The signature walk remains
    the budget-bounded fallback. Unresolved stays fail-closed.
    """
    slot = await _creation_slot(rpc, mint)
    if slot is not None:
        created, why = await _create_in_block(rpc, slot, mint)
        if why in ("rpc_error", "ambiguous"):
            return LauncherResolution(False, None, None, why)
        if created is not None:
            return await _judge_create(
                rpc,
                created,
                mint,
                program_id=program_id,
                index=index,
                fail_launches=fail_launches,
                fail_window_days=fail_window_days,
                fail_rugs=fail_rugs,
            )
    signature, why = await _oldest_signature(
        rpc, mint, page_limit=page_limit, page_budget=page_budget
    )
    if signature is None:
        return LauncherResolution(False, None, None, why or "unresolved")
    loaded = await _load_transaction(rpc, signature)
    if loaded is None:
        return LauncherResolution(False, None, None, "rpc_error")
    return await _judge_create(
        rpc,
        loaded,
        mint,
        program_id=program_id,
        index=index,
        fail_launches=fail_launches,
        fail_window_days=fail_window_days,
        fail_rugs=fail_rugs,
    )
