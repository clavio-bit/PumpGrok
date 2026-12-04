"""onchain.deployer_history: pump.fun launches by one creator (TOOL-002).

WHALE-only grant (R35); ``safety.score_report`` composes it in-process for
RUG. A launch is a pump-program ``create`` / ``create_v2`` instruction, or a
``Create`` event, whose bonding-curve account names this creator. A curve
account that is gone counts as a prior launch that rugged.

The window is a slot span anchored on one ``getSlot`` (or a caller-supplied
``until_slot``). The same slot bounds and the same signature pages produce
the same launches. ``getSignaturesForAddress`` uses limit 1000 and stops
once the fail threshold is confirmed, the window ends, or the transaction
budget is hit. A budget hit sets ``truncated`` and the check says
``at least N``. Rug status that cannot be read is ``undetermined`` and the
safety check is BLIND unless an abusive pattern is already confirmed.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from pydantic import Field

from pumpgrok.core.errors import DataStale
from pumpgrok.core.ids import ambient_correlation
from pumpgrok.core.side_effect import SideEffect
from pumpgrok.core.tool import Tool, ToolInput, ToolOutput, ToolSpec, tool
from pumpgrok.tools._common import J5, SOLANA_RPC_SOURCE, MintStr, meta_now
from pumpgrok.tools.onchain.curve_accounts import bonding_curve_address
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.helius_creates import (
    CreateIndexConfig,
    CreateIndexResult,
    read_pump_creates,
)
from pumpgrok.tools.onchain.pump_events import CreateEvent, EventDecodeError, decode_program_data
from pumpgrok.tools.onchain.pumpswap_pda import PUMP_PROGRAM, PdaError, pubkey_bytes
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError

# getSignaturesForAddress accepts at most 1000 signatures per call.
_PAGE_LIMIT = 1000
_MAX_PAGES = 8
# Transaction reads, not signature rows. The window and the launch count stop
# the scan first; this cap only bounds a creator whose slot window is huge.
_MAX_TX = 96
# v0 transactions need this set. Version-1 transactions (observed on the
# public RPC, code -32015 when the cap is 0) need 1, which still accepts v0.
_TX_VERSION = 1
_SYSTEM_PROGRAM = "11111111111111111111111111111111"
# 400ms slots. The window is this many slots, so the same until_slot is stable.
SLOTS_PER_DAY = 216_000
_COMMITMENT = "confirmed"
_PROGRAM_DATA = "Program data: "
_CREATE_LOGS = frozenset(
    {
        "Program log: Instruction: Create",
        "Program log: Instruction: CreateV2",
    }
)
# Defaults match SafetyThresholds. The score report passes the configured values.
_DEFAULT_FAIL_LAUNCHES = 10
_DEFAULT_FAIL_WINDOW_DAYS = 1
_DEFAULT_FAIL_RUGS = 1
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_INDEX = {char: index for index, char in enumerate(_ALPHABET)}


def _anchor_discriminator(name: str) -> bytes:
    """Anchor instruction discriminator: sha256(``global:<name>``)[:8]."""
    return hashlib.sha256(f"global:{name}".encode()).digest()[:8]


_CREATE_DISCS = frozenset(
    {
        _anchor_discriminator("create"),
        _anchor_discriminator("create_v2"),
    }
)


class DeployerHistoryIn(ToolInput):
    """History for ``creator`` over the trailing ``lookback_days`` slot window."""

    creator: MintStr
    lookback_days: int = Field(default=30, ge=1, le=90)
    until_slot: int | None = Field(default=None, ge=0)
    max_transactions: int | None = Field(default=None, ge=1, le=2_000)
    subject_mint: MintStr | None = None


class DeployerHistoryOut(ToolOutput):
    """Launch-window history. ``tokens_seen`` is confirmed pump.fun creates."""

    tokens_seen: int = Field(ge=0)
    tokens_bought: int = Field(ge=0)
    rugs: int = Field(ge=0)
    worst_pnl_pct: Decimal | None = None
    is_known_bad: bool = False
    first_seen_at: datetime | None = None
    recent_signatures: list[str] = Field(default_factory=list)
    mints: list[str] = Field(default_factory=list)
    truncated: bool = False
    undetermined: bool = False
    fail_window_launches: int = Field(default=0, ge=0)
    until_slot: int = Field(default=0, ge=0)
    window_start_slot: int = Field(default=0, ge=0)
    scan_limit: int = Field(default=_MAX_TX, ge=1)
    rpc_errors: int = Field(default=0, ge=0)
    unparsed_creates: int = Field(default=0, ge=0)
    subject_unreadable: bool = False
    subject_create_seen: bool = True


DEPLOYER_HISTORY_SPEC = ToolSpec(
    name="onchain.deployer_history",
    description=(
        "Pump.fun launches by this creator in one slot window. "
        "A closed curve is a prior rug. A truncated scan says at least N."
    ),
    input_model=DeployerHistoryIn,
    output_model=DeployerHistoryOut,
    side_effect=SideEffect.READ,
    timeout_s=20.0,
    retry=J5,
    rate_limit_key=SOLANA_RPC_SOURCE,
    backend="src/pumpgrok/tools/onchain/deployer_history.py via getSignaturesForAddress",
)


@dataclass(frozen=True, slots=True)
class _Launch:
    mint: str
    signature: str
    slot: int
    block_time: int | None


@dataclass(slots=True)
class _Scan:
    launches: list[_Launch]
    truncated: bool
    undetermined: bool
    inspected: int
    rugs: int
    until_slot: int
    window_start: int
    fail_start: int
    stopped_early: bool
    rpc_errors: int
    unparsed_creates: int
    subject_unreadable: bool


def _b58decode(text: str) -> bytes | None:
    number = 0
    for char in text:
        digit = _B58_INDEX.get(char)
        if digit is None:
            return None
        number = number * 58 + digit
    leading = len(text) - len(text.lstrip("1"))
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    return b"\x00" * leading + body


def _window_start(until_slot: int, days: int) -> int:
    span = max(days, 0) * SLOTS_PER_DAY
    if until_slot <= span:
        return 0
    return until_slot - span


def _message(tx: dict[str, Any]) -> dict[str, Any]:
    transaction = tx.get("transaction")
    if not isinstance(transaction, dict):
        return {}
    message = transaction.get("message")
    if not isinstance(message, dict):
        return {}
    return message


def _extend_unique(keys: list[str], raw: object) -> None:
    if not isinstance(raw, list):
        return
    for item in raw:
        if isinstance(item, str) and item not in keys:
            keys.append(item)


def _account_keys(message: dict[str, Any], tx: dict[str, Any] | None = None) -> list[str]:
    raw = message.get("accountKeys")
    keys: list[str] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str):
                keys.append(item)
            elif isinstance(item, dict) and isinstance(item.get("pubkey"), str):
                keys.append(item["pubkey"])
    meta = tx.get("meta") if isinstance(tx, dict) else None
    loaded = meta.get("loadedAddresses") if isinstance(meta, dict) else None
    if isinstance(loaded, dict):
        _extend_unique(keys, loaded.get("writable"))
        _extend_unique(keys, loaded.get("readonly"))
    return keys


def _program_id(ix: dict[str, Any], keys: list[str]) -> str | None:
    program = ix.get("programId")
    if isinstance(program, str):
        return program
    index = ix.get("programIdIndex")
    if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(keys):
        return keys[index]
    return None


def _ix_accounts(ix: dict[str, Any], keys: list[str]) -> list[str]:
    raw = ix.get("accounts")
    if not isinstance(raw, list):
        return []
    accounts: list[str] = []
    for item in raw:
        if isinstance(item, str):
            accounts.append(item)
        elif isinstance(item, int) and not isinstance(item, bool) and 0 <= item < len(keys):
            accounts.append(keys[item])
    return accounts


def _ix_data(ix: dict[str, Any]) -> bytes | None:
    data = ix.get("data")
    if not isinstance(data, str) or not data:
        return None
    return _b58decode(data)


def _each_instruction(tx: dict[str, Any]) -> list[tuple[dict[str, Any], list[str]]]:
    message = _message(tx)
    keys = _account_keys(message, tx)
    found: list[tuple[dict[str, Any], list[str]]] = []
    raw = message.get("instructions")
    if isinstance(raw, list):
        found.extend((ix, keys) for ix in raw if isinstance(ix, dict))
    meta = tx.get("meta")
    groups = meta.get("innerInstructions") if isinstance(meta, dict) else None
    if not isinstance(groups, list):
        return found
    for group in groups:
        if not isinstance(group, dict):
            continue
        inner = group.get("instructions")
        if isinstance(inner, list):
            found.extend((ix, keys) for ix in inner if isinstance(ix, dict))
    return found


def _log_lines(tx: dict[str, Any]) -> list[str]:
    meta = tx.get("meta")
    if not isinstance(meta, dict):
        return []
    logs = meta.get("logMessages")
    if not isinstance(logs, list):
        return []
    return [line for line in logs if isinstance(line, str)]


def _event_mints(lines: list[str], creator: str) -> list[str]:
    mints: list[str] = []
    for line in lines:
        if not line.startswith(_PROGRAM_DATA):
            continue
        try:
            event = decode_program_data(line[len(_PROGRAM_DATA) :].strip())
        except EventDecodeError:
            continue
        if isinstance(event, CreateEvent) and event.creator == creator and event.mint:
            mints.append(event.mint)
    return mints


def _data_creator(data: bytes) -> bytes | None:
    """Pubkey argument after the three Borsh strings on create / create_v2."""
    pos = 8
    for _index in range(3):
        if pos + 4 > len(data):
            return None
        length = int.from_bytes(data[pos : pos + 4], "little")
        pos += 4
        if length > 200 or pos + length > len(data):
            return None
        pos += length
    if pos + 32 > len(data):
        return None
    return data[pos : pos + 32]


def _creator_matches(data: bytes | None, accounts: list[str], creator: str) -> bool:
    if creator in accounts:
        return True
    if data is None:
        return False
    raw = _data_creator(data)
    if raw is None:
        return False
    try:
        return raw == pubkey_bytes(creator)
    except PdaError:
        return False


def _instruction_mints(tx: dict[str, Any], creator: str) -> list[str]:
    mints: list[str] = []
    for ix, keys in _each_instruction(tx):
        if _program_id(ix, keys) != PUMP_PROGRAM:
            continue
        data = _ix_data(ix)
        if data is None or data[:8] not in _CREATE_DISCS:
            continue
        accounts = _ix_accounts(ix, keys)
        if len(accounts) < 1 or not _creator_matches(data, accounts, creator):
            continue
        mint = accounts[0]
        if mint and mint != creator:
            mints.append(mint)
    return mints


def _unparsed_create(lines: list[str]) -> bool:
    """True when the pump program logged Create but no mint was decoded."""
    depth = 0
    invoke = f"Program {PUMP_PROGRAM} invoke"
    success = f"Program {PUMP_PROGRAM} success"
    failed = f"Program {PUMP_PROGRAM} failed"
    for line in lines:
        if line.startswith(invoke):
            depth += 1
            continue
        if line.startswith(success) or line.startswith(failed):
            depth = max(0, depth - 1)
            continue
        if depth and line in _CREATE_LOGS:
            return True
    return False


def _tx_failed(tx: dict[str, Any]) -> bool:
    meta = tx.get("meta")
    return isinstance(meta, dict) and meta.get("err") is not None


def _placed_slot(entry: dict[str, Any], until_slot: int, start: int) -> tuple[str, int]:
    """``keep`` plus the slot, or ``bad`` / ``newer`` / ``older``."""
    slot = entry.get("slot")
    if isinstance(slot, bool) or not isinstance(slot, int):
        return "bad", 0
    if slot > until_slot:
        return "newer", 0
    if slot < start:
        return "older", 0
    return "keep", slot


def _fail_window_count(launches: list[_Launch], fail_start: int) -> int:
    return sum(1 for launch in launches if launch.slot >= fail_start)


def _known(launches: list[_Launch], mint: str) -> bool:
    return any(launch.mint == mint for launch in launches)


async def _until_slot(rpc: RpcClient, pinned: int | None) -> int:
    if pinned is not None:
        return pinned
    try:
        slot = await rpc.call("getSlot", [{"commitment": _COMMITMENT}])
    except RpcError as exc:
        raise DataStale("onchain.deployer_history slot unreadable") from exc
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        raise DataStale("onchain.deployer_history slot malformed")
    return slot


async def _one_page(rpc: RpcClient, creator: str, before: str | None) -> list[object]:
    options: dict[str, object] = {"limit": _PAGE_LIMIT, "commitment": _COMMITMENT}
    if before is not None:
        options["before"] = before
    error: BaseException | None = None
    sigs: object = None
    for _attempt in range(2):
        try:
            sigs = await rpc.call(
                "getSignaturesForAddress", [creator, options], retry_rpc_errors=True
            )
            error = None
            break
        except (RpcError, DataStale) as exc:
            error = exc
    if error is not None or not isinstance(sigs, list):
        raise DataStale(f"onchain.deployer_history upstream failed creator={creator}") from error
    return sigs


async def _curve_flag(rpc: RpcClient, mint: str, creator: str) -> str:
    """``match``, ``closed``, ``other``, or ``unknown``."""
    try:
        address = bonding_curve_address(mint)
    except PdaError:
        return "unknown"
    try:
        result = await rpc.call("getAccountInfo", [address, {"encoding": "base64"}])
    except RpcError:
        return "unknown"
    return _flag_account(result, creator)


def _names_creator(state: object, creator: str) -> bool:
    curve_creator = getattr(state, "creator", "")
    exempt = getattr(state, "tax_exempt_creator", "")
    if curve_creator == creator:
        return True
    return bool(exempt) and exempt != _SYSTEM_PROGRAM and exempt == creator


def _flag_account(result: object, creator: str) -> str:
    value = result.get("value") if isinstance(result, dict) else None
    if isinstance(result, dict) and value is None:
        return "closed"
    if not isinstance(value, dict):
        return "unknown"
    try:
        state = decode_curve_account_base64(value.get("data"))
    except CurveDecodeError:
        return "unknown"
    if _names_creator(state, creator):
        return "match"
    return "other"


def _decided(scan: _Scan, fail_launches: int, fail_rugs: int) -> bool:
    if scan.rugs >= fail_rugs:
        return True
    return _fail_window_count(scan.launches, scan.fail_start) >= fail_launches


async def _confirm_mint(
    scan: _Scan,
    rpc: RpcClient,
    creator: str,
    *,
    mint: str,
    signature: str,
    slot: int,
    block_time: int | None,
    fail_launches: int,
    fail_rugs: int,
) -> bool:
    """Record one confirmed launch. True when the fail threshold is decided."""
    if _known(scan.launches, mint):
        return False
    flag = await _curve_flag(rpc, mint, creator)
    if flag == "unknown":
        scan.undetermined = True
        return False
    if flag not in ("match", "closed"):
        return False
    scan.launches.append(_Launch(mint, signature, slot, block_time))
    if flag == "closed":
        scan.rugs += 1
    return _decided(scan, fail_launches, fail_rugs)


async def _confirm_tx(
    scan: _Scan,
    rpc: RpcClient,
    creator: str,
    tx: object,
    *,
    signature: str,
    slot: int,
    block_time: int | None,
    fail_launches: int,
    fail_rugs: int,
) -> None:
    if not isinstance(tx, dict):
        scan.undetermined = True
        return
    if _tx_failed(tx):
        return
    lines = _log_lines(tx)
    mints = _event_mints(lines, creator)
    for mint in _instruction_mints(tx, creator):
        if mint not in mints:
            mints.append(mint)
    if not mints and _unparsed_create(lines):
        scan.undetermined = True
        scan.unparsed_creates += 1
        return
    for mint in mints:
        decided = await _confirm_mint(
            scan,
            rpc,
            creator,
            mint=mint,
            signature=signature,
            slot=slot,
            block_time=block_time,
            fail_launches=fail_launches,
            fail_rugs=fail_rugs,
        )
        if decided:
            scan.stopped_early = True
            return


async def _load_tx(rpc: RpcClient, signature: str) -> tuple[Any, bool]:
    """The transaction, and whether the RPC call itself failed.

    Each ``call`` already retries. This loops once more so a DataStale or a
    transient error does not drop the signature on the first failure. The
    RPC client caches a successful ``getTransaction`` for the rest of the report.
    """
    params = [
        signature,
        {
            "encoding": "jsonParsed",
            "maxSupportedTransactionVersion": _TX_VERSION,
            "commitment": _COMMITMENT,
        },
    ]
    for _attempt in range(2):
        try:
            return await rpc.call("getTransaction", params, retry_rpc_errors=True), False
        except (RpcError, DataStale):
            continue
    return None, True


def _block_time(entry: dict[str, Any]) -> int | None:
    stamp = entry.get("blockTime")
    if isinstance(stamp, bool) or not isinstance(stamp, int):
        return None
    return stamp


async def _inspect_entry(
    scan: _Scan,
    rpc: RpcClient,
    creator: str,
    entry: dict[str, Any],
    *,
    slot: int,
    tx_limit: int,
    fail_launches: int,
    fail_rugs: int,
) -> str:
    """``stop`` when the window or the decision is done, else ``next``."""
    signature = entry.get("signature")
    if not isinstance(signature, str) or not signature:
        scan.undetermined = True
        return "next"
    if scan.inspected >= tx_limit:
        scan.truncated = True
        return "stop"
    scan.inspected += 1
    tx, rpc_failed = await _load_tx(rpc, signature)
    if rpc_failed:
        scan.rpc_errors += 1
        scan.undetermined = True
        return "next"
    if tx is None:
        scan.undetermined = True
        return "next"
    await _confirm_tx(
        scan,
        rpc,
        creator,
        tx,
        signature=signature,
        slot=slot,
        block_time=_block_time(entry),
        fail_launches=fail_launches,
        fail_rugs=fail_rugs,
    )
    if scan.stopped_early:
        scan.truncated = True
        return "stop"
    return "next"


async def _consume_page(
    scan: _Scan,
    rpc: RpcClient,
    creator: str,
    page: list[object],
    *,
    tx_limit: int,
    fail_launches: int,
    fail_rugs: int,
) -> str:
    """``done`` when the window ended, ``stop`` on budget, else ``more``."""
    for entry in page:
        if not isinstance(entry, dict):
            scan.undetermined = True
            continue
        kind, slot = _placed_slot(entry, scan.until_slot, scan.window_start)
        if kind == "older":
            return "done"
        if kind == "bad":
            scan.undetermined = True
            continue
        if kind != "keep":
            continue
        action = await _inspect_entry(
            scan,
            rpc,
            creator,
            entry,
            slot=slot,
            tx_limit=tx_limit,
            fail_launches=fail_launches,
            fail_rugs=fail_rugs,
        )
        if action == "stop":
            return "stop"
    if len(page) < _PAGE_LIMIT:
        return "done"
    return "more"


def _cursor(page: list[object]) -> str | None:
    if not page:
        return None
    last = page[-1]
    if not isinstance(last, dict):
        return None
    signature = last.get("signature")
    if not isinstance(signature, str) or not signature:
        return None
    return signature


async def _scan(
    rpc: RpcClient,
    creator: str,
    *,
    until_slot: int,
    lookback_days: int,
    fail_window_days: int,
    fail_launches: int,
    fail_rugs: int,
    tx_limit: int,
) -> _Scan:
    scan = _Scan(
        launches=[],
        truncated=False,
        undetermined=False,
        inspected=0,
        rugs=0,
        until_slot=until_slot,
        window_start=_window_start(until_slot, lookback_days),
        fail_start=_window_start(until_slot, fail_window_days),
        stopped_early=False,
        rpc_errors=0,
        unparsed_creates=0,
        subject_unreadable=False,
    )
    before: str | None = None
    for page_index in range(_MAX_PAGES):
        try:
            page = await _one_page(rpc, creator, before)
        except DataStale:
            scan.rpc_errors += 1
            scan.undetermined = True
            scan.truncated = True
            return scan
        if not page:
            return scan
        action = await _consume_page(
            scan,
            rpc,
            creator,
            page,
            tx_limit=tx_limit,
            fail_launches=fail_launches,
            fail_rugs=fail_rugs,
        )
        if action != "more":
            return scan
        cursor = _cursor(page)
        if cursor is None or cursor == before:
            scan.truncated = True
            scan.undetermined = True
            return scan
        before = cursor
        if page_index == _MAX_PAGES - 1:
            scan.truncated = True
    return scan


def _sorted_launches(launches: list[_Launch]) -> list[_Launch]:
    return sorted(launches, key=lambda item: (-item.slot, item.signature, item.mint))


def _payload(
    inp: DeployerHistoryIn,
    rpc: RpcClient,
    scan: _Scan,
    *,
    fail_rugs: int,
    tx_limit: int,
) -> dict[str, Any]:
    ordered = _sorted_launches(scan.launches)
    stamps = [item.block_time for item in ordered if item.block_time is not None]
    short = _fail_window_count(ordered, scan.fail_start)
    return {
        "tokens_seen": len(ordered),
        "tokens_bought": 0,
        "rugs": scan.rugs,
        "worst_pnl_pct": None,
        "is_known_bad": scan.rugs >= fail_rugs,
        "first_seen_at": datetime.fromtimestamp(min(stamps), UTC) if stamps else None,
        "recent_signatures": [item.signature for item in ordered[:10] if item.signature],
        "mints": [item.mint for item in ordered],
        "truncated": scan.truncated,
        "undetermined": scan.undetermined,
        "fail_window_launches": short,
        "until_slot": scan.until_slot,
        "window_start_slot": scan.window_start,
        "scan_limit": tx_limit,
        "rpc_errors": scan.rpc_errors,
        "unparsed_creates": scan.unparsed_creates,
        "subject_unreadable": scan.subject_unreadable,
        "meta": meta_now(
            SOLANA_RPC_SOURCE,
            inp.correlation_id or (str(a) if (a := ambient_correlation()) else None),
            rpc.clock,
        ),
    }


def _positive(value: int, default: int) -> int:
    if value < 1:
        return default
    return value


def _index_flags(result: CreateIndexResult) -> tuple[bool, int, int]:
    """Truncated, rpc_errors, unparsed. An API or JSON failure is an rpc error."""
    errors = 1 if result.api_error or result.malformed else 0
    truncated = result.truncated or result.api_error or result.malformed
    return truncated, errors, result.unparsed


async def _history_from_index(
    inp: DeployerHistoryIn,
    rpc: RpcClient,
    index: CreateIndexConfig,
    *,
    fail_launches: int,
    fail_window_days: int,
    fail_rugs: int,
    tx_limit: int,
    count_seeded_subject: bool = True,
) -> dict[str, Any] | None:
    """Indexed creates, or None when the endpoint rejected header auth.

    An error, a short budget, or an index that missed the subject CREATE is
    BLIND unless a FAIL threshold is already proven.
    """
    until = await _until_slot(rpc, inp.until_slot)
    window = _window_start(until, inp.lookback_days)
    fail_start = _window_start(until, fail_window_days)
    indexed = await read_pump_creates(rpc.http, index, inp.creator)
    if indexed.auth_rejected:
        return None
    truncated, errors, unparsed = _index_flags(indexed)
    in_window = [item for item in indexed.creates if window <= item.slot <= until]
    scan = _Scan(
        launches=[],
        truncated=truncated,
        undetermined=errors > 0 or unparsed > 0,
        inspected=len(in_window),
        rugs=0,
        until_slot=until,
        window_start=window,
        fail_start=fail_start,
        stopped_early=False,
        rpc_errors=errors,
        unparsed_creates=unparsed,
        subject_unreadable=False,
    )
    proven = False
    if errors:
        for item in in_window:
            if _known(scan.launches, item.mint):
                continue
            scan.launches.append(_Launch(item.mint, item.signature, item.slot, item.block_time))
        proven = _decided(scan, fail_launches, fail_rugs)
    else:
        for item in in_window:
            decided = await _confirm_mint(
                scan,
                rpc,
                inp.creator,
                mint=item.mint,
                signature=item.signature,
                slot=item.slot,
                block_time=item.block_time,
                fail_launches=fail_launches,
                fail_rugs=fail_rugs,
            )
            if decided:
                proven = True
                break
    # An index that never saw this mint's CREATE did not finish the history.
    # Seeding the subject from the curve would turn that miss into a one-launch PASS.
    missed_subject = inp.subject_mint is not None and not any(
        item.mint == inp.subject_mint for item in indexed.creates
    )
    if missed_subject and not proven:
        scan.subject_unreadable = True
        scan.undetermined = True
    elif inp.subject_mint is not None and count_seeded_subject:
        await _seed_subject(scan, rpc, inp.creator, inp.subject_mint)
    if not proven and (errors > 0 or unparsed > 0 or truncated or missed_subject):
        scan.truncated = True
        scan.undetermined = True
    out = _payload(inp, rpc, scan, fail_rugs=fail_rugs, tx_limit=tx_limit)
    stamped = DeployerHistoryOut.model_validate(out).model_dump()
    stamped["subject_create_seen"] = _subject_seen(inp.subject_mint, stamped.get("mints"))
    return stamped


async def run_deployer_history(
    inp: DeployerHistoryIn,
    rpc: RpcClient,
    *,
    fail_launches: int = _DEFAULT_FAIL_LAUNCHES,
    fail_window_days: int = _DEFAULT_FAIL_WINDOW_DAYS,
    fail_rugs: int = _DEFAULT_FAIL_RUGS,
    index: CreateIndexConfig | None = None,
    count_seeded_subject: bool = True,
) -> dict[str, Any]:
    """Count confirmed pump.fun creates. A configured index is preferred over the RPC scan."""
    launches = _positive(fail_launches, _DEFAULT_FAIL_LAUNCHES)
    window_days = _positive(fail_window_days, _DEFAULT_FAIL_WINDOW_DAYS)
    rugs = _positive(fail_rugs, _DEFAULT_FAIL_RUGS)
    tx_limit = inp.max_transactions if inp.max_transactions is not None else _MAX_TX
    if index is not None and index.api_key.get_secret_value():
        indexed = await _history_from_index(
            inp,
            rpc,
            index,
            fail_launches=launches,
            fail_window_days=window_days,
            fail_rugs=rugs,
            tx_limit=tx_limit,
            count_seeded_subject=count_seeded_subject,
        )
        if indexed is not None:
            return indexed
    until = await _until_slot(rpc, inp.until_slot)
    scan = await _scan(
        rpc,
        inp.creator,
        until_slot=until,
        lookback_days=inp.lookback_days,
        fail_window_days=window_days,
        fail_launches=launches,
        fail_rugs=rugs,
        tx_limit=tx_limit,
    )
    if inp.subject_mint is not None and count_seeded_subject:
        await _seed_subject(scan, rpc, inp.creator, inp.subject_mint)
    out = _payload(
        inp,
        rpc,
        scan,
        fail_rugs=rugs,
        tx_limit=tx_limit,
    )
    stamped = DeployerHistoryOut.model_validate(out).model_dump()
    stamped["subject_create_seen"] = _subject_seen(inp.subject_mint, stamped.get("mints"))
    return stamped


def _subject_seen(subject: str | None, mints: object) -> bool:
    if subject is None:
        return True
    return isinstance(mints, list) and subject in mints


async def _seed_subject(scan: _Scan, rpc: RpcClient, creator: str, mint: str) -> None:
    """The audited mint counts when its curve names this creator.

    A curve that cannot be read leaves ``subject_unreadable`` so the check
    stays BLIND instead of reporting zero launches. A curve owned by someone
    else is not this creator's coin.
    """
    if _known(scan.launches, mint):
        return
    flag = await _curve_flag(rpc, mint, creator)
    if flag == "unknown":
        scan.subject_unreadable = True
        scan.undetermined = True
        return
    if flag not in ("match", "closed"):
        return
    # The slot is the window edge so a seeded mint counts as a launch without
    # pretending it was created inside the one-day fail burst.
    scan.launches.append(_Launch(mint, "", scan.window_start, None))
    if flag == "closed":
        scan.rugs += 1


def build_deployer_history_tool(rpc: RpcClient) -> Tool:
    """Bind ``onchain.deployer_history`` to one injected RPC client."""

    @tool(DEPLOYER_HISTORY_SPEC)
    async def _deployer_history(payload: DeployerHistoryIn) -> dict[str, Any]:
        return await run_deployer_history(payload, rpc)

    return _deployer_history
