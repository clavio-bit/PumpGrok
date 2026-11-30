"""Creator-indexed pump.fun creates from the Helius enhanced-transaction API.

Read-only. The key is the desk's ``rpc.api_key`` and is sent only as the
``X-Api-Key`` header. It is never a query parameter. Nothing here logs the
key, a request URL, or ``str(exc)`` from httpx.

Helius documents that header for enhanced transaction history on the Wallet
API (``X-Api-Key``, https://www.helius.dev/docs/api-reference/wallet-api/history).
The Enhanced Transactions FAQ only shows ``?api-key=``
(https://www.helius.dev/docs/faqs/enhanced-transactions). This module does not
use that query parameter. A 401 means the address endpoint rejected the
header: ``auth_rejected`` is set and the caller uses the RPC creator scan.

Page calls do not spend the JSON-RPC report budget. A missing key is not an
error: the caller falls back to the creator signature scan.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx
from pydantic import SecretStr

from pumpgrok.tools.onchain.rpc import _keep_urls_out_of_httpx_logs

DEFAULT_INDEX_BASE = "https://mainnet.helius-rpc.com"
# Same header the JSON-RPC client sends. HTTP header names are case-insensitive.
HELIUS_API_KEY_HEADER = "X-Api-Key"
_TYPE = "CREATE"
_SOURCE = "PUMP_FUN"


@dataclass(frozen=True, slots=True)
class IndexedCreate:
    """One parsed pump.fun create. Sorted by slot, then signature, then mint."""

    mint: str
    signature: str
    slot: int
    block_time: int | None


@dataclass(frozen=True, slots=True)
class CreateIndexConfig:
    """Keyless origin plus the page budget. The key is not part of ``repr`` text."""

    base_url: str
    page_limit: int
    page_budget: int
    api_key: SecretStr

    def __repr__(self) -> str:
        return (
            "CreateIndexConfig("
            f"base_url={self.base_url!r}, page_limit={self.page_limit}, "
            f"page_budget={self.page_budget}, api_key=***)"
        )


@dataclass(frozen=True, slots=True)
class CreateIndexResult:
    """A finished index read. ``api_error`` and ``malformed`` stay fail-closed."""

    creates: tuple[IndexedCreate, ...]
    truncated: bool
    api_error: bool
    malformed: bool
    unparsed: int
    pages: int
    auth_rejected: bool = False


def _mint_of(item: dict[str, object]) -> str | None:
    """The single mint on the create, or None when it is missing or ambiguous."""
    transfers = item.get("tokenTransfers")
    if not isinstance(transfers, list):
        return None
    found: list[str] = []
    for row in transfers:
        if not isinstance(row, dict):
            continue
        mint = row.get("mint")
        if isinstance(mint, str) and mint and mint not in found:
            found.append(mint)
    if len(found) == 1:
        return found[0]
    return None


def _one_create(item: object) -> IndexedCreate | None:
    """A create row, or None when the row cannot be counted."""
    if not isinstance(item, dict):
        return None
    if item.get("type") not in (None, _TYPE) or item.get("source") not in (None, _SOURCE):
        return None
    if item.get("type") != _TYPE or item.get("source") != _SOURCE:
        return None
    mint = _mint_of(item)
    signature = item.get("signature")
    slot = item.get("slot")
    if not isinstance(mint, str) or not isinstance(signature, str) or not signature:
        return None
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        return None
    stamp = item.get("timestamp")
    block_time = stamp if isinstance(stamp, int) and not isinstance(stamp, bool) else None
    return IndexedCreate(mint=mint, signature=signature, slot=slot, block_time=block_time)


def _params(before: str | None, limit: int) -> dict[str, str]:
    """Query string. The key is not a parameter."""
    params = {
        "type": _TYPE,
        "source": _SOURCE,
        "limit": str(limit),
        "commitment": "confirmed",
        "sort-order": "desc",
    }
    if before is not None:
        params["before-signature"] = before
    return params


def _header(config: CreateIndexConfig) -> dict[str, str]:
    return {HELIUS_API_KEY_HEADER: config.api_key.get_secret_value()}


async def _page(
    client: httpx.AsyncClient, url: str, params: dict[str, str], headers: dict[str, str]
) -> tuple[int, object]:
    """HTTP status and a decoded body. Failures carry neither the URL nor the key."""
    try:
        response = await client.get(url, params=params, headers=headers)
    except httpx.HTTPError:
        return 599, None
    status = response.status_code
    if status != 200:
        return status, None
    try:
        return status, response.json()
    except ValueError:
        return status, None


async def read_pump_creates(  # noqa: C901
    client: httpx.AsyncClient, config: CreateIndexConfig, creator: str
) -> CreateIndexResult:
    """Page CREATE rows for ``creator``. A full last page under the budget is truncated."""
    _keep_urls_out_of_httpx_logs([config.base_url])
    origin = config.base_url.rstrip("/")
    url = f"{origin}/v0/addresses/{creator}/transactions"
    found: list[IndexedCreate] = []
    seen: set[str] = set()
    unparsed = 0
    before: str | None = None
    pages = 0
    limit = max(1, min(config.page_limit, 100))
    budget = max(1, config.page_budget)
    while pages < budget:
        pages += 1
        status, body = await _page(client, url, _params(before, limit), _header(config))
        if status == 401:
            return CreateIndexResult((), False, False, False, 0, pages, True)
        if status == 429 or status >= 500 or status == 599:
            return CreateIndexResult(tuple(found), True, True, False, unparsed, pages)
        if status != 200 or not isinstance(body, list):
            return CreateIndexResult(tuple(found), True, False, True, unparsed, pages)
        if not body:
            break
        for item in body:
            parsed = _one_create(item)
            if parsed is None:
                unparsed += 1
                continue
            if parsed.signature in seen:
                continue
            seen.add(parsed.signature)
            found.append(parsed)
        if len(body) < limit:
            break
        last = body[-1]
        signature = last.get("signature") if isinstance(last, dict) else None
        if not isinstance(signature, str) or signature == before:
            return CreateIndexResult(tuple(found), True, False, True, unparsed, pages)
        before = signature
    else:
        ordered = tuple(sorted(found, key=lambda item: (item.slot, item.signature, item.mint)))
        return CreateIndexResult(ordered, True, False, False, unparsed, pages)
    ordered = tuple(sorted(found, key=lambda item: (item.slot, item.signature, item.mint)))
    return CreateIndexResult(ordered, False, False, False, unparsed, pages)
