"""Token-2022 mint TLV decoder. Read-only. No signing.

The base mint is the 82-byte SPL layout. A mint with extensions is padded
to 165 bytes, byte 165 is the account type (1 = mint), and TLV entries
start at offset 166. Each entry is a little-endian ``u16`` type, a
little-endian ``u16`` length, then that many payload bytes.

Known extension types are named. Unknown types are skipped by their
length. ``TransferFeeConfig`` fees are the last 36 payload bytes (the
older schedule, then the newer), which is stable for both the 108-byte
and 116-byte layouts. A truncated header, a length past the account, or
an account-type byte that is not a mint is malformed. Callers stay blind.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

# spl-token-2022 ExtensionType discriminators (u16).
EXTENSION_NAMES: dict[int, str] = {
    1: "transferFeeConfig",
    2: "transferFeeAmount",
    3: "mintCloseAuthority",
    4: "confidentialTransferMint",
    5: "confidentialTransferAccount",
    6: "defaultAccountState",
    7: "immutableOwner",
    8: "memoTransfer",
    9: "nonTransferable",
    10: "interestBearingConfig",
    11: "cpiGuard",
    12: "permanentDelegate",
    13: "nonTransferableAccount",
    14: "transferHook",
    15: "transferHookAccount",
    16: "confidentialTransferFeeConfig",
    17: "confidentialTransferFeeAmount",
    18: "metadataPointer",
    19: "tokenMetadata",
    20: "groupPointer",
    21: "tokenGroup",
    22: "groupMemberPointer",
    23: "tokenGroupMember",
    24: "confidentialMintBurn",
    25: "scaledUiAmount",
    26: "pausable",
    27: "pausableAccount",
    28: "permissionedBurn",
}
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"  # noqa: S105
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"  # noqa: S105
ACCEPTED_MINT_OWNERS = frozenset({SPL_TOKEN_PROGRAM, TOKEN_2022_PROGRAM})
_TRANSFER_FEE = 1
_BASE_MINT_LEN = 82
_ACCOUNT_TYPE_OFFSET = 165
_TLV_START = 166
_MINT_ACCOUNT_TYPE = 1
_FEE_TAIL = 36
_FEE_SIZE = 18
_MAX_FEE_BPS = 10_000
_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class TlvDecodeError(ValueError):
    """The mint bytes are not a well-formed Token-2022 account."""


@dataclass(frozen=True, slots=True)
class TransferFeeSchedule:
    """One epoch's transfer fee. ``bps`` is basis points, 10_000 = 100 percent."""

    epoch: int
    maximum_fee: int
    bps: int


@dataclass(frozen=True, slots=True)
class Token2022Mint:
    """Decoded mint. ``extensions`` keeps TLV order. ``fee`` is absent when unset."""

    decimals: int
    supply: int
    is_initialized: bool
    mint_authority: str | None
    freeze_authority: str | None
    extensions: list[str]
    fee: tuple[TransferFeeSchedule, TransferFeeSchedule] | None


def _b58(raw: bytes) -> str:
    number = int.from_bytes(raw, "big")
    digits: list[str] = []
    while number:
        number, remainder = divmod(number, 58)
        digits.append(_ALPHABET[remainder])
    zeros = len(raw) - len(raw.lstrip(b"\x00"))
    return "1" * zeros + "".join(reversed(digits))


def _option_pubkey(data: bytes, offset: int) -> str | None:
    """SPL ``COption<Pubkey>``: a 4-byte tag then 32 bytes. Tag 0 is none."""
    tag = int.from_bytes(data[offset : offset + 4], "little")
    raw = data[offset + 4 : offset + 36]
    if tag == 0 or raw == b"\x00" * 32:
        return None
    return _b58(raw)


def _base_mint(data: bytes) -> tuple[int, int, bool, str | None, str | None]:
    if len(data) < _BASE_MINT_LEN:
        raise TlvDecodeError(f"mint account size {len(data)} is below {_BASE_MINT_LEN}")
    if data[45] > 1:
        raise TlvDecodeError("mint initialized flag is not boolean")
    supply = int.from_bytes(data[36:44], "little")
    return data[44], supply, data[45] == 1, _option_pubkey(data, 0), _option_pubkey(data, 46)


def _fee(payload: bytes) -> TransferFeeSchedule:
    epoch, maximum, bps = struct.unpack_from("<QQH", payload)
    if bps > _MAX_FEE_BPS:
        raise TlvDecodeError(f"transfer fee basis points {bps} exceed 10000")
    return TransferFeeSchedule(epoch=epoch, maximum_fee=maximum, bps=bps)


def _fee_pair(payload: bytes) -> tuple[TransferFeeSchedule, TransferFeeSchedule]:
    """Older schedule then newer. Both layouts keep those 36 bytes at the end."""
    if len(payload) < _FEE_TAIL:
        raise TlvDecodeError(f"TransferFeeConfig payload is {len(payload)} bytes")
    tail = payload[-_FEE_TAIL:]
    return _fee(tail[:_FEE_SIZE]), _fee(tail[_FEE_SIZE:])


def _tlv(data: bytes) -> tuple[list[str], tuple[TransferFeeSchedule, TransferFeeSchedule] | None]:
    if len(data) < _TLV_START:
        raise TlvDecodeError(f"extended mint is {len(data)} bytes, need at least {_TLV_START}")
    if data[_ACCOUNT_TYPE_OFFSET] != _MINT_ACCOUNT_TYPE:
        raise TlvDecodeError(
            f"account type byte {data[_ACCOUNT_TYPE_OFFSET]} is not a Token-2022 mint"
        )
    names: list[str] = []
    fee: tuple[TransferFeeSchedule, TransferFeeSchedule] | None = None
    pos = _TLV_START
    while pos < len(data):
        if pos + 4 > len(data):
            if data[pos:] == b"\x00" * (len(data) - pos):
                break
            raise TlvDecodeError("TLV header is truncated")
        kind, length = struct.unpack_from("<HH", data, pos)
        pos += 4
        if kind == 0:
            break
        if pos + length > len(data):
            raise TlvDecodeError(f"TLV type {kind} length {length} overruns the mint")
        payload = data[pos : pos + length]
        pos += length
        names.append(EXTENSION_NAMES.get(kind, f"unknown_{kind}"))
        if kind == _TRANSFER_FEE:
            fee = _fee_pair(payload)
    return names, fee


def parse_token2022_mint(data: bytes, *, owner: str | None = None) -> Token2022Mint:
    """Decode a mint account. A classic 82-byte mint has no extensions.

    ``owner`` when supplied must be the SPL Token or Token-2022 program.
    Any other owner raises :class:`TlvDecodeError`. Unknown extension types
    are kept under ``unknown_<n>`` so the safety check can stay blind.
    A truncated TLV also raises.
    """
    if owner is not None and owner not in ACCEPTED_MINT_OWNERS:
        raise TlvDecodeError("mint owner is not SPL Token or Token-2022")
    decimals, supply, initialized, mint_auth, freeze_auth = _base_mint(data)
    if len(data) == _BASE_MINT_LEN:
        names: list[str] = []
        fee = None
    elif len(data) < _TLV_START:
        raise TlvDecodeError(f"mint length {len(data)} is between the base and the TLV start")
    else:
        names, fee = _tlv(data)
    return Token2022Mint(
        decimals=decimals,
        supply=supply,
        is_initialized=initialized,
        mint_authority=mint_auth,
        freeze_authority=freeze_auth,
        extensions=names,
        fee=fee,
    )
