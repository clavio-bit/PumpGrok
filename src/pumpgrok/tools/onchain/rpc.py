"""Solana JSON-RPC client: one injected httpx client, ordered failover (STRUCT-002).

Tenacity ``AsyncRetrying`` drives retries with ``sleep=clock.sleep`` and a
seeded wait, so replays reproduce every delay from the fixture alone (R27).
Endpoints are keyless URLs only; a paid-provider key travels separately in
``api_key`` and is sent as an ``x-api-key`` header. That header name was
verified on Helius on 2026-11-13 (HTTP 200 with the header, 401 without).
The key is attached only for endpoints whose host is in ``api_key_hosts``.
When that list is empty and a key is set, only the first endpoint receives
the header. No other host is sent the key, so a public fallback cannot see
it. Keyless public RPC is what the offline tests use.

Nothing raised or logged here carries an endpoint URL, a header value, or
``str(exc)`` from httpx: errors name the method and the endpoint count only
(T-02-01, T-02-02).
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr
from tenacity import (
    AsyncRetrying,
    RetryError,
    retry_if_exception,
    stop_after_attempt,
)

from pumpgrok.core.errors import DataStale
from pumpgrok.core.tool import RetryPolicy
from pumpgrok.replay.clock import Clock, WallClock
from pumpgrok.replay.rng import make_rng


class RpcError(RuntimeError):
    """Redacted RPC failure: method plus endpoint count, never URLs or keys."""


# Hosts this process has used as RPC endpoints. Their httpx access lines are
# dropped so a failover URL never lands in a log. Other httpx clients stay.
_RPC_LOG_HOSTS: set[str] = set()


class _DropRpcAccessLog(logging.Filter):
    """Drop httpx access lines whose URL host is an RPC endpoint."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.msg
        if not isinstance(message, str) or not message.startswith("HTTP Request"):
            return True
        args = record.args
        if not isinstance(args, tuple):
            return True
        for arg in args:
            host = urlsplit(str(arg)).hostname
            if host is not None and host.lower() in _RPC_LOG_HOSTS:
                return False
        return True


def _keep_urls_out_of_httpx_logs(endpoints: Sequence[str]) -> None:
    for endpoint in endpoints:
        host = urlsplit(endpoint).hostname
        if host:
            _RPC_LOG_HOSTS.add(host.lower())
    logger = logging.getLogger("httpx")
    if any(isinstance(item, _DropRpcAccessLog) for item in logger.filters):
        return
    logger.addFilter(_DropRpcAccessLog())


class _Failover(Exception):
    """Internal: an RPC-level error on this endpoint; try the next one."""


class _BadBody(Exception):
    """Internal: an endpoint returned malformed JSON; try the next one."""


class _RateLimited(Exception):
    """HTTP 429 or a JSON-RPC rate-limit code. Retried. Carries no URL or body."""

    def __init__(self, retry_after_s: float = 0.0) -> None:
        super().__init__("rate limited")
        self.retry_after_s = retry_after_s if retry_after_s > 0 else 0.0


def _retry_after_seconds(headers: Any) -> float:
    """Delta-seconds ``Retry-After``. A date or a bad value waits on the backoff."""
    raw = headers.get("retry-after") if headers is not None else None
    if not isinstance(raw, str):
        return 0.0
    try:
        value = float(raw)
    except ValueError:
        return 0.0
    if value <= 0:
        return 0.0
    return value


class _BudgetedWait:
    """Seeded backoff, raised to a ``Retry-After`` delay and capped by the policy."""

    def __init__(
        self, rng: random.Random, base: float = 0.1, factor: float = 2.0, cap: float = 5.0
    ) -> None:
        self._seeded = _SeededWait(rng, base, factor, cap)
        self._cap = cap

    def __call__(self, retry_state: Any) -> float:
        seeded = self._seeded(retry_state)
        outcome = getattr(retry_state, "outcome", None)
        exc = outcome.exception() if outcome is not None else None
        after = float(getattr(exc, "retry_after_s", 0.0) or 0.0)
        return max(seeded, min(after, self._cap))


class _RetriableRpc(Exception):
    """JSON-RPC error the caller asked to retry. Carries no URL or body."""


class _TerminalRpc(RpcError):
    """JSON-RPC error that fails over. Not a transient read."""


# -32005 is node-unhealthy (existing failover contract). -32600/-32601/-32602
# are request or method errors; repeating them does not succeed.
_TERMINAL_RPC_CODES = frozenset({-32005, -32600, -32601, -32602})


class _CallBudget:
    """Logical ``call`` cap for one report. Retries do not increment ``used``.

    Successful ``getAccountInfo`` and ``getTransaction`` results are reused
    for the rest of the report so later checks do not repeat the same read.
    ``http_posts`` counts posts that left this process, not cache hits.
    """

    __slots__ = ("cache", "http_posts", "limit", "used")

    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.used = 0
        self.http_posts = 0
        self.cache: dict[str, Any] = {}


_CALL_BUDGET: ContextVar[_CallBudget | None] = ContextVar("pumpgrok_rpc_call_budget", default=None)

#: In-flight HTTP posts per client. A score report must not burst the provider.
DEFAULT_MAX_CONCURRENCY = 4
# Helius returns these on HTTP 200 when the key is rate-limited. -32005 stays
# a failover (node unhealthy), matching the existing client contract.
_RATE_LIMIT_CODES = frozenset({429, -32429})
# Repeated verbatim inside one score. Signatures pages are not cached: the
# cursor changes, and a stale page would hide a new launch.
_CACHEABLE_METHODS = frozenset(
    {
        "getAccountInfo",
        "getTransaction",
        "getTokenSupply",
        "getTokenLargestAccounts",
        "getEpochInfo",
    }
)
# Wall-clock pacing only. FixtureClock.sleep waits for the replay runner.
_MIN_POST_INTERVAL_S = 0.05


def _error_code(data: dict[str, Any]) -> int | None:
    error = data.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return code


def _retriable_rpc_error(exc: BaseException) -> bool:
    """Retry only timeouts, HTTP 5xx, HTTP 429, and JSON-RPC rate-limit codes.

    4xx (including unknown-method -32601 surfaced as HTTP) and connection
    errors fail over to the next endpoint immediately, without retry delay.
    ``call(..., retry_rpc_errors=True)`` also retries a JSON-RPC error body.
    """
    if isinstance(exc, _RateLimited | _RetriableRpc | httpx.TimeoutException):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status == 429 or 500 <= status <= 599
    return False


class _SeededWait:
    """Exponential backoff with seeded jitter (never global ``random``).

    Tenacity ``wait_random_exponential`` draws from the global ``random``
    module, which breaks replay determinism (R27). This wait draws from the
    injected ``random.Random`` instead. Tenacity calls it with one
    ``RetryCallState`` argument and uses the returned float as seconds.
    """

    def __init__(
        self, rng: random.Random, base: float = 0.1, factor: float = 2.0, cap: float = 5.0
    ) -> None:
        self._rng = rng
        self._base = base
        self._factor = factor
        self._cap = cap

    def __call__(self, retry_state: Any) -> float:
        attempt = max(int(getattr(retry_state, "attempt_number", 1)), 1)
        ceiling = min(self._base * (self._factor ** (attempt - 1)), self._cap)
        return ceiling + self._rng.uniform(0, ceiling)


class RpcClient:
    """Ordered-failover JSON-RPC over an injected httpx client."""

    def __init__(
        self,
        endpoints: Sequence[str],
        client: httpx.AsyncClient,
        clock: Clock,
        rng: random.Random | None = None,
        *,
        api_key: SecretStr | None = None,
        api_key_hosts: Sequence[str] | None = None,
        timeout_seconds: float = 15.0,
        max_attempts_per_endpoint: int = 3,
        retry: RetryPolicy | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        if not endpoints:
            raise RpcError("rpc misconfigured: no endpoints")
        _keep_urls_out_of_httpx_logs(endpoints)
        self._endpoints = list(endpoints)
        self._client = client
        self._clock = clock
        # INT-05: production composition roots always pass an explicit rng seeded
        # from the composition-root seed; the default below is test-only.
        self._rng = rng if rng is not None else make_rng()
        self._api_key = api_key if api_key is not None else SecretStr("")
        self._api_key_hosts = frozenset(
            host.strip().lower() for host in (api_key_hosts or []) if host.strip()
        )
        self._timeout_seconds = timeout_seconds
        if retry is None:
            retry = RetryPolicy(
                attempts=max(1, min(max_attempts_per_endpoint, 10)),
                base_s=0.1,
                max_s=5.0,
            )
        self._retry = retry
        self._concurrency = asyncio.Semaphore(max(1, max_concurrency))
        self._last_post = 0.0
        self.http_posts = 0

    @contextmanager
    def request_budget(self, limit: int) -> Iterator[None]:
        """Cap logical ``call``s in this task. Each ``call`` counts once, not each retry."""
        if limit < 1:
            raise RpcError("rpc budget misconfigured")
        token = _CALL_BUDGET.set(_CallBudget(limit))
        try:
            yield
        finally:
            _CALL_BUDGET.reset(token)

    @property
    def http(self) -> httpx.AsyncClient:
        """The injected client. Callers must not log request URLs."""
        return self._client

    def api_key_for(self, base_url: str) -> SecretStr | None:
        """The paid key when ``base_url`` may receive it. None keeps the RPC fallback.

        An empty host allow-list means the key is for the configured enhanced
        origin. A non-empty list must name that host. The returned secret is
        not for logs.
        """
        if not self._api_key.get_secret_value():
            return None
        host = urlsplit(base_url).hostname
        if host is None:
            return None
        if self._api_key_hosts and host.lower() not in self._api_key_hosts:
            return None
        return self._api_key

    def report_http_posts(self) -> int:
        """Posts made inside the current ``request_budget``, excluding cache hits."""
        budget = _CALL_BUDGET.get()
        if budget is None:
            return self.http_posts
        return budget.http_posts

    def _cache_key(self, method: str, params: list[Any]) -> str | None:
        if method not in _CACHEABLE_METHODS:
            return None
        try:
            return method + "\n" + json.dumps(params, sort_keys=True, default=str)
        except (TypeError, ValueError):
            return None

    async def _pace(self) -> None:
        """Space live posts. Replay clocks are not delayed."""
        if not isinstance(self._clock, WallClock):
            return
        now = self._clock.monotonic()
        wait = _MIN_POST_INTERVAL_S - (now - self._last_post)
        if wait > 0:
            await self._clock.sleep(wait)
        self._last_post = self._clock.monotonic()

    def _take_budget(self, method: str) -> None:
        budget = _CALL_BUDGET.get()
        if budget is None:
            return
        if budget.used >= budget.limit:
            raise RpcError(f"rpc budget exhausted method={method} limit={budget.limit}")
        budget.used += 1

    @property
    def clock(self) -> Clock:
        """The injected replay clock (envelope stamps read this, never wall time)."""
        return self._clock

    @property
    def endpoint_count(self) -> int:
        return len(self._endpoints)

    def _sends_key(self, endpoint: str, index: int) -> bool:
        """True only for an allowlisted host, or for endpoint 0 when no hosts are set."""
        if not self._api_key.get_secret_value():
            return False
        if self._api_key_hosts:
            host = urlsplit(endpoint).hostname
            return host is not None and host.lower() in self._api_key_hosts
        return index == 0

    def _headers(self, endpoint: str, index: int) -> dict[str, str]:
        if not self._sends_key(endpoint, index):
            return {}
        return {"x-api-key": self._api_key.get_secret_value()}

    async def _post_once(self, endpoint: str, method: str, params: list[Any], index: int) -> Any:
        await self._pace()
        async with self._concurrency:
            resp = await self._client.post(
                endpoint,
                json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                headers=self._headers(endpoint, index),
                timeout=self._timeout_seconds,
            )
        self.http_posts += 1
        budget = _CALL_BUDGET.get()
        if budget is not None:
            budget.http_posts += 1
        if resp.status_code == 429:
            raise _RateLimited(_retry_after_seconds(resp.headers))
        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise _BadBody(f"rpc bad body method={method}") from exc
        if isinstance(data, dict) and "error" in data:
            code = _error_code(data)
            if code in _RATE_LIMIT_CODES:
                raise _RateLimited
            if code in _TERMINAL_RPC_CODES:
                raise _TerminalRpc(f"rpc error for method={method}")
            raise RpcError(f"rpc error for method={method}")
        if isinstance(data, dict):
            return data.get("result")
        return data

    async def call(  # noqa: C901
        self, method: str, params: list[Any], *, retry_rpc_errors: bool = False
    ) -> Any:
        """POST ``method`` to each endpoint in order; first success wins.

        Timeouts, HTTP 5xx, HTTP 429, and JSON-RPC rate-limit codes retry per
        endpoint (default 3 attempts, exponential backoff with seeded jitter).
        Other 4xx and connection errors fail over immediately. A check sees a
        failure only after those retries are exhausted. An RPC-level ``error``
        that is not a rate limit fails over immediately, unless
        ``retry_rpc_errors`` is set, in which case that error uses the same
        bounded backoff. Node-unhealthy ``-32005`` and request errors
        ``-32600``, ``-32601`` and ``-32602`` still fail over without a retry.
        A malformed body fails over and becomes
        :class:`DataStale` when every endpoint is malformed.
        ``request_budget`` caps logical calls for one report. A cached
        ``getAccountInfo`` or ``getTransaction`` does not spend the budget
        and does not post again. In-flight posts are capped by
        ``max_concurrency``. Failures raise :class:`RpcError` with no URL,
        header, or exception text.
        """
        budget = _CALL_BUDGET.get()
        key = self._cache_key(method, params)
        if key is not None and budget is not None and key in budget.cache:
            return budget.cache[key]
        self._take_budget(method)
        bad_bodies = 0
        for index, endpoint in enumerate(self._endpoints):
            try:
                async for attempt in AsyncRetrying(
                    sleep=self._clock.sleep,
                    wait=_BudgetedWait(self._rng, base=self._retry.base_s, cap=self._retry.max_s),
                    stop=stop_after_attempt(self._retry.attempts),
                    retry=retry_if_exception(_retriable_rpc_error),
                    reraise=True,
                ):
                    with attempt:
                        try:
                            result = await self._post_once(endpoint, method, params, index)
                            if key is not None and budget is not None:
                                budget.cache[key] = result
                            return result
                        except _TerminalRpc as exc:
                            raise _Failover from exc
                        except RpcError as exc:
                            if retry_rpc_errors:
                                raise _RetriableRpc from exc
                            raise _Failover from exc
            except _Failover:
                continue
            except _BadBody:
                bad_bodies += 1
                continue
            except (_RateLimited, _RetriableRpc, httpx.HTTPError, RetryError):
                continue
        if bad_bodies == len(self._endpoints):
            raise DataStale(f"rpc bad body method={method} endpoints={len(self._endpoints)}")
        raise RpcError(f"rpc failed method={method} endpoints={len(self._endpoints)}") from None
