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
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM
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


async def _oldest_signature(  # noqa: PLR0911
    rpc: RpcClient, mint: str, *, page_limit: int, page_budget: int
) -> tuple[str | None, str]:
    before: str | None = None
    oldest: str | None = None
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
        last = sigs[-1]
        signature = last.get("signature") if isinstance(last, dict) else None
        if not isinstance(signature, str) or not signature:
            return None, "rpc_error"
        oldest = signature
        if len(sigs) < limit:
            break
        if signature == before:
            return None, "signature_cap"
        before = signature
    else:
        return None, "signature_cap"
    if oldest is None:
        return None, "no_signatures"
    return oldest, ""


async def resolve_launcher(  # noqa: PLR0911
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
    """Earliest CREATE fee payer, then the existing launcher history scan."""
    signature, why = await _oldest_signature(
        rpc, mint, page_limit=page_limit, page_budget=page_budget
    )
    if signature is None:
        return LauncherResolution(False, None, None, why or "unresolved")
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
        return LauncherResolution(False, None, None, "rpc_error")
    if not isinstance(tx, dict) or not tx_creates_mint(tx, mint):
        return LauncherResolution(False, None, None, "earliest tx is not a CREATE")
    payer = _fee_payer(tx)
    if payer is None:
        return LauncherResolution(False, None, None, "fee payer missing")
    kind = await creator_kind(rpc, payer, program_id)
    if kind == "unreadable":
        return LauncherResolution(False, None, None, "rpc_error")
    if kind != "system":
        return LauncherResolution(False, None, None, "non-System signer")
    history = await run_deployer_history(
        DeployerHistoryIn(creator=payer, subject_mint=mint),
        rpc,
        fail_launches=fail_launches,
        fail_window_days=fail_window_days,
        fail_rugs=fail_rugs,
        index=index,
        count_seeded_subject=False,
    )
    if history.get("subject_create_seen") is not True:
        return LauncherResolution(False, payer, history, "subject CREATE missing")
    history["creator_owner"] = "fees"
    history["creator_flag"] = f"{FEE_PROGRAM_FLAG}; launcher = {payer}"
    return LauncherResolution(True, payer, history, "")
