"""safety.score_report: composable rug heuristics with BLIND semantics (TOOL-003).

Composes six readers in-process (authorities, lp_status, token_metadata,
top_holders, deployer_history, market.liquidity) and scores 0..100
(100 = safest) with per-check reasons. Thresholds come from config
(``SafetyThresholds``) with an optional caller override; any check without
data returns ``blind``, never an exception. A blind check on a required
id, a fail on any required id, or a hard top-5 veto, forces
``verdict_recommendation = KILL``. The SAFE-4/SAFE-8 holder pair stays
advisory while no paid RPC provider is recorded, and that carve-out is
BLIND only (amendment 2026-10-25, required-fail rule 2026-11-13). A warn
does not force KILL. An advisory fail does not force KILL. The score
still subtracts 10 for a warn and 25 for a fail.
Honeypot is a required quote-only Jupiter round trip at the intended
position (amendment 2026-11-13). Transfer tax is required and reads the
mint account (amendment 2026-11-13).
Recommendation only: RISK issues the verdict from the journaled report.

``creator`` is the caller value when it is set. Otherwise the curve
account creator (bytes 49..81) or, when the curve has migrated, the
PumpSwap pool ``coin_creator`` is used. The deployer check is blind only
when none of those can be read. The creator-share veto is armed but
dormant while off-chain enrichment is unwired.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.core.errors import DataStale
from pumpgrok.core.ids import Clock, ambient_correlation
from pumpgrok.core.side_effect import SideEffect
from pumpgrok.core.tool import RetryPolicy, Tool, ToolInput, ToolOutput, ToolSpec, tool
from pumpgrok.risk.session_kills import SessionKillFileError, read_session_kills
from pumpgrok.tools._common import SOLANA_RPC_SOURCE, MintStr, meta_now, utcnow
from pumpgrok.tools.market.liquidity import LiquidityIn, run_liquidity
from pumpgrok.tools.onchain.authorities_tool import AuthoritiesIn, run_authorities
from pumpgrok.tools.onchain.bundler import run_bundler_check
from pumpgrok.tools.onchain.creator_flow import run_creator_flow_check
from pumpgrok.tools.onchain.curve_drawdown import run_curve_drawdown_check
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.deployer_history import DeployerHistoryIn, run_deployer_history
from pumpgrok.tools.onchain.fee_creator import (
    FEE_PROGRAM_FLAG,
    PUMP_FEES_PROGRAM_ID,
    creator_kind,
    resolve_launcher,
)
from pumpgrok.tools.onchain.funder_cluster import run_funder_cluster_check
from pumpgrok.tools.onchain.helius_creates import DEFAULT_INDEX_BASE, CreateIndexConfig
from pumpgrok.tools.onchain.holder_exclusions import run_concentration
from pumpgrok.tools.onchain.lp_status import LpStatusIn, run_lp_status
from pumpgrok.tools.onchain.pumpswap_pool import lookup_pumpswap_pool
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.onchain.token_metadata import TokenMetadataIn, run_token_metadata
from pumpgrok.tools.safety.checks import (
    ADVISORY_IDS,
    CHECK_IDS,
    HOLDER_ADVISORY_PAIR,
    REQUIRED_IDS,
    CheckId,
    CheckResult,
)
from pumpgrok.tools.safety.checks.authority import check_freeze_authority, check_mint_authority
from pumpgrok.tools.safety.checks.honeypot import (
    HoneypotProbe,
    resolve_probe_lamports,
    run_honeypot_check,
)
from pumpgrok.tools.safety.checks.readers import (
    check_deployer_history,
    check_liquidity_depth,
    check_lp_status,
    check_token2022_extensions,
    check_top10_concentration,
)
from pumpgrok.tools.safety.checks.transfer_tax import run_transfer_tax_check
from pumpgrok.tools.safety.provider import paid_rpc_provider_recorded

_WARN_PENALTY = Decimal(10)
_FAIL_PENALTY = Decimal(25)
_FLOW_IDS = frozenset({"creator_flow", "funder_cluster", "curve_drawdown"})

_KNOWN_THRESHOLD_KEYS = tuple(SafetyThresholds.model_fields)


class Evidence(BaseModel):
    """Where one check's data came from."""

    model_config = ConfigDict(frozen=True)

    check: str
    source: str
    slot: int | None = None
    fetched_at: datetime


class ScoreReportIn(ToolInput):
    """Score ``mint`` for ``intended_size_lamports`` with optional overrides."""

    mint: MintStr
    curve_account: MintStr
    creator: MintStr | None = None
    intended_size_lamports: int = Field(default=0, ge=0)
    thresholds: dict[str, float] | None = None
    checks: list[str] | None = None


class ScoreReportOut(ToolOutput):
    """Scored report; ``blind_checks`` names every check without data.

    ``advisory_blind_checks`` names the SAFE-4/SAFE-8 holder pair while its
    BLIND rows stay advisory (amendment 2026-10-25, no paid RPC recorded);
    each such row keeps status blind with its reason in ``checks``.
    ``failed_required_checks`` names every required id whose status is
    ``fail``. Those ids force KILL. ``hard_veto`` stays the top-5 share
    veto and is not set by a required fail. There is no report-level
    reason field; each check keeps its own ``reason``.
    """

    score: int = Field(ge=0, le=100)
    verdict_recommendation: Literal["CLEAR", "CONDITIONAL", "KILL"]
    hard_veto: bool
    checks: list[CheckResult]
    blind_checks: list[str] = Field(default_factory=list)
    advisory_blind_checks: list[str] = Field(default_factory=list)
    failed_required_checks: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    creator_flag: str | None = None
    # True for every pump fee-program creator, whether or not the launcher resolved.
    fee_program_creator: bool = False
    fee_program_unresolved: bool = False
    thresholds_used: dict[str, float] = Field(default_factory=dict)


SCORE_SPEC = ToolSpec(
    name="safety.score_report",
    description=(
        "Scored rug report with per-check reasons and config thresholds; "
        "missing data yields blind, never an exception."
    ),
    input_model=ScoreReportIn,
    output_model=ScoreReportOut,
    side_effect=SideEffect.READ,
    timeout_s=45.0,
    retry=RetryPolicy.none(),
    rate_limit_key=SOLANA_RPC_SOURCE,
    backend="src/pumpgrok/tools/safety/score_report.py composing onchain/market readers",
)


@dataclass(frozen=True, slots=True)
class _Readings:
    """Typed reader payloads; ``None`` marks a reader that was skipped or degraded."""

    auth: dict[str, Any] | None
    lp: dict[str, Any] | None
    meta: dict[str, Any] | None
    top: dict[str, Any] | None
    dep: dict[str, Any] | None
    liq: dict[str, Any] | None
    creator: str | None = None


# Direction of each threshold: a higher value is stricter for the fields below
# (a score or liquidity floor, or a required lock period). Every other field is a
# limit that a lower value makes stricter (a tax, concentration or share ceiling).
_HIGHER_IS_STRICTER: frozenset[str] = frozenset(
    {
        "liquidity_multiple_min",
        "liquidity_multiple_recommended",
        "lp_lock_min_days",
        "kill_below_score",
        "conditional_below_score",
    }
)
_LOWER_IS_STRICTER: frozenset[str] = frozenset(
    {
        "transfer_tax_hard_fail_pct",
        "transfer_tax_warn_pct",
        "top10_concentration_warn_pct",
        "top10_concentration_fail_pct",
        "creator_share_veto",
        "top5_share_veto",
        "deployer_warn_launches",
        "deployer_fail_launches",
        "deployer_fail_window_days",
        "deployer_fail_rugs",
        "bundler_warn_supply_pct",
        "bundler_fail_supply_pct",
        "bundler_buyer_cap",
        "bundler_funder_page_limit",
        "bundler_funder_page_budget",
        "deployer_index_page_limit",
        "deployer_index_page_budget",
        "creator_sell_fail_supply_pct",
        "creator_sweep_fail_wallets",
        "creator_sweep_fail_supply_pct",
        "creator_sweep_warn_wallets",
        "creator_sweep_warn_supply_pct",
        "funder_cluster_warn_supply_pct",
        "funder_cluster_fail_supply_pct",
        "curve_drawdown_warn_pct",
        "curve_drawdown_fail_pct",
        "flow_sig_page_limit",
        "flow_sig_page_budget",
        "funder_wallet_cap",
        "funder_page_limit",
        "funder_page_budget",
    }
)

# Logical RPC calls for one score. Cache hits do not spend this. The deployer
# scan and the bundler window stay inside the cap; top-10 is read first.
# The creator, funder, and curve walks share this cap with the deployer and bundler scans.
REPORT_REQUEST_BUDGET = 240


def _stricter(key: str, configured: float, requested: float) -> float:
    """The stricter of the configured and requested value for ``key``."""
    if key in _HIGHER_IS_STRICTER:
        return max(configured, requested)
    return min(configured, requested)


def resolve_thresholds(
    override: dict[str, float] | None, base: SafetyThresholds | None = None
) -> SafetyThresholds:
    """Effective thresholds: caller overrides can tighten ``base``, never loosen it.

    Each field the caller names takes the stricter of its configured value and the
    caller's value; an unnamed field keeps the configured value. With no ``base``
    there is no configured value to compare against, so the caller's values stand.
    Unknown keys are refused.
    """
    if not override:
        return base if base is not None else SafetyThresholds()
    unknown = sorted(set(override) - set(_KNOWN_THRESHOLD_KEYS))
    if unknown:
        raise DataStale(f"safety.score_report unknown threshold keys: {unknown}")
    if base is None:
        return SafetyThresholds(**override)
    merged = base.model_dump()
    for key, requested in override.items():
        merged[key] = _stricter(key, merged[key], requested)
    return SafetyThresholds(**merged)


def _blind(check_id: CheckId, weight: Decimal, reason: str) -> CheckResult:
    return CheckResult(
        id=check_id,
        status="blind",
        value=None,
        threshold=None,
        weight=weight,
        reason=reason,
    )


async def _fetch(call: Awaitable[dict[str, Any]]) -> dict[str, Any] | None:
    """Await one reader; a ``DataStale`` degrades to ``None`` (blind), never raises."""
    try:
        return await call
    except DataStale:
        return None


def _usable_creator(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        DeployerHistoryIn(creator=value)
    except ValueError:
        return None
    return value


def _creator_on(payload: dict[str, Any] | None, *keys: str) -> str | None:
    if payload is None:
        return None
    for key in keys:
        found = _usable_creator(payload.get(key))
        if found is not None:
            return found
    return None


async def _curve_state(rpc: RpcClient, curve_account: str) -> object | None:
    try:
        result = await rpc.call("getAccountInfo", [curve_account, {"encoding": "base64"}])
    except RpcError:
        return None
    if not isinstance(result, dict):
        return None
    value = result.get("value")
    if not isinstance(value, dict):
        return None
    try:
        return decode_curve_account_base64(value.get("data"))
    except CurveDecodeError:
        return None


async def _creator_from_curve(rpc: RpcClient, curve_account: str) -> str | None:
    state = await _curve_state(rpc, curve_account)
    if state is None:
        return None
    return _usable_creator(getattr(state, "creator", None))


def _exempt_creator(state: object) -> str | None:
    """A second wallet to scan when it is not the curve creator."""
    exempt = getattr(state, "tax_exempt_creator", "")
    creator = getattr(state, "creator", "")
    if not isinstance(exempt, str) or exempt in ("", "11111111111111111111111111111111"):
        return None
    if exempt == creator:
        return None
    return _usable_creator(exempt)


async def _resolve_creator(
    inp: ScoreReportIn, rpc: RpcClient, lp: dict[str, Any] | None
) -> str | None:
    """Caller creator, else the curve account, else the PumpSwap coin creator."""
    supplied = _usable_creator(inp.creator)
    if supplied is not None:
        return supplied
    on_curve = await _creator_from_curve(rpc, inp.curve_account)
    if on_curve is not None:
        return on_curve
    on_lp = _creator_on(lp, "creator", "coin_creator")
    if on_lp is not None:
        return on_lp
    try:
        lookup = await lookup_pumpswap_pool(rpc, inp.mint)
    except DataStale:
        return None
    pool = lookup.pool
    if pool is None:
        return None
    return _usable_creator(pool.coin_creator) or _usable_creator(pool.creator)


async def _read_all(
    inp: ScoreReportIn,
    rpc: RpcClient,
    runnable: list[CheckId],
    *,
    intended_lamports: int,
    thresholds: SafetyThresholds,
    index_base_url: str,
    mode: str,
    program_id: str,
    sig_page_limit: int,
    sig_page_budget: int,
) -> _Readings:
    """Run only the readers the runnable checks need, in the fixed reader order."""
    needed: set[str] = set(runnable)
    auth = (
        await _fetch(run_authorities(AuthoritiesIn(mint=inp.mint), rpc))
        if {"mint_authority", "freeze_authority"} & needed
        else None
    )
    meta = (
        await _fetch(run_token_metadata(TokenMetadataIn(mint=inp.mint), rpc))
        if {"token2022_extensions", "honeypot"} & needed
        else None
    )
    # Top-10 runs before the pool scan and the deployer/bundler windows so a
    # rate limit from those scans cannot be what makes the holder sample blind.
    top = (
        await _fetch(run_concentration(inp.mint, inp.curve_account, rpc))
        if "top10_concentration" in needed
        else None
    )
    lp = (
        await _fetch(run_lp_status(LpStatusIn(mint=inp.mint, curve_account=inp.curve_account), rpc))
        if "lp_status" in needed
        else None
    )
    need_creator = "deployer_history" in needed or bool(needed & _FLOW_IDS)
    creator = await _resolve_creator(inp, rpc, lp) if need_creator else inp.creator
    dep = (
        await _deployer_reading(
            inp,
            rpc,
            thresholds,
            creator,
            index_base_url=index_base_url,
            mode=mode,
            program_id=program_id,
            sig_page_limit=sig_page_limit,
            sig_page_budget=sig_page_budget,
        )
        if "deployer_history" in needed and creator is not None
        else None
    )
    liq = (
        await _fetch(
            run_liquidity(
                LiquidityIn(
                    mint=inp.mint,
                    curve_account=inp.curve_account,
                    order_size_lamports=intended_lamports,
                ),
                rpc,
            )
        )
        if "liquidity_depth" in needed
        else None
    )
    return _Readings(auth=auth, lp=lp, meta=meta, top=top, dep=dep, liq=liq, creator=creator)


_STATUS_RANK = {
    "fail": 3,
    "blind": 2,
    "fee_program_unresolved": 2,
    "warn": 1,
    "pass": 0,
}


def _history_unreadable() -> dict[str, Any]:
    """A scan that could not be read. The check stays BLIND with rpc_error."""
    return {
        "tokens_seen": 0,
        "rugs": 0,
        "fail_window_launches": 0,
        "truncated": True,
        "undetermined": True,
        "rpc_errors": 1,
        "unparsed_creates": 0,
        "subject_unreadable": False,
        "mints": [],
    }


def _index_config(
    rpc: RpcClient, thresholds: SafetyThresholds, base_url: str
) -> CreateIndexConfig | None:
    """The enhanced-transaction reader, or None when no key may be sent."""
    key = rpc.api_key_for(base_url)
    if key is None:
        return None
    return CreateIndexConfig(
        base_url=base_url,
        page_limit=int(thresholds.deployer_index_page_limit),
        page_budget=int(thresholds.deployer_index_page_budget),
        api_key=key,
    )


async def _one_history(
    rpc: RpcClient,
    creator: str,
    *,
    subject_mint: str | None,
    thresholds: SafetyThresholds,
    index: CreateIndexConfig | None,
) -> dict[str, Any]:
    try:
        return await run_deployer_history(
            DeployerHistoryIn(creator=creator, subject_mint=subject_mint),
            rpc,
            fail_launches=int(thresholds.deployer_fail_launches),
            fail_window_days=int(thresholds.deployer_fail_window_days),
            fail_rugs=int(thresholds.deployer_fail_rugs),
            index=index,
        )
    except DataStale:
        return _history_unreadable()


def _worst_history(
    parts: list[dict[str, Any]], thresholds: SafetyThresholds | None = None
) -> dict[str, Any]:
    """The payload whose status is worst under the active thresholds, not the defaults."""
    active = thresholds if thresholds is not None else SafetyThresholds()
    if len(parts) == 1:
        return parts[0]
    scored = [(check_deployer_history(part, active), part) for part in parts]
    scored.sort(key=lambda item: _STATUS_RANK[item[0].status], reverse=True)
    return scored[0][1]


def creator_wallets(*wallets: str | None) -> list[str]:
    """Unique creator addresses, first occurrence kept. Equal wallets are one scan."""
    found: list[str] = []
    for wallet in wallets:
        if wallet and wallet not in found:
            found.append(wallet)
    return found


def _owner_history(owner: str, *, unresolved: str | None = None) -> dict[str, Any]:
    row = _history_unreadable()
    row["creator_owner"] = owner
    row["tokens_seen"] = 0
    row["rugs"] = 0
    row["fail_window_launches"] = 0
    if unresolved is not None:
        row["fee_program_creator"] = True
        row["fee_program_unresolved"] = True
        row["unresolved_reason"] = unresolved
        row["creator_flag"] = FEE_PROGRAM_FLAG
    elif owner == "fees":
        row["fee_program_creator"] = True
    return row


async def _deployer_reading(
    inp: ScoreReportIn,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
    creator: str,
    *,
    index_base_url: str,
    mode: str,
    program_id: str,
    sig_page_limit: int,
    sig_page_budget: int,
) -> dict[str, Any]:
    """Scan the curve creator, and a different tax-exempt creator, keep the worst."""
    state = await _curve_state(rpc, inp.curve_account)
    curve_creator = _usable_creator(getattr(state, "creator", None)) if state is not None else None
    exempt = _exempt_creator(state) if state is not None else None
    primary = curve_creator or creator
    index = _index_config(rpc, thresholds, index_base_url)
    if mode == "paper":
        kind = await creator_kind(rpc, primary, program_id)
        if kind == "unreadable":
            return _owner_history("unreadable")
        if kind == "other":
            return _owner_history("other")
        if kind == "fees":
            found = await resolve_launcher(
                rpc,
                inp.mint,
                program_id=program_id,
                index=index,
                page_limit=sig_page_limit,
                page_budget=sig_page_budget,
                fail_launches=int(thresholds.deployer_fail_launches),
                fail_window_days=int(thresholds.deployer_fail_window_days),
                fail_rugs=int(thresholds.deployer_fail_rugs),
            )
            if not found.resolved or found.history is None:
                return _owner_history("fees", unresolved=found.reason)
            return found.history
    wallets = creator_wallets(primary, creator, exempt)
    parts: list[dict[str, Any]] = []
    for wallet in wallets:
        subject = inp.mint if wallet == primary else None
        parts.append(
            await _one_history(
                rpc, wallet, subject_mint=subject, thresholds=thresholds, index=index
            )
        )
    return _worst_history(parts, thresholds)


def _reader_row(
    check_id: CheckId,
    reading: dict[str, Any] | None,
    evaluate: Callable[[dict[str, Any]], CheckResult],
    clock: Clock,
    *,
    weight: Decimal,
    blind_reason: str,
    evidence: list[Evidence],
) -> CheckResult:
    """Score a check from its reader, or blind it; a live reading leaves evidence."""
    if reading is None:
        return _blind(check_id, weight, blind_reason)
    raw_slot = reading.get("slot")
    slot = raw_slot if isinstance(raw_slot, int) and not isinstance(raw_slot, bool) else None
    evidence.append(
        Evidence(check=check_id, source=SOLANA_RPC_SOURCE, slot=slot, fetched_at=utcnow(clock))
    )
    return evaluate(reading)


def _reader_rows(
    inp: ScoreReportIn,
    runnable: list[CheckId],
    readings: _Readings,
    active: SafetyThresholds,
    evidence: list[Evidence],
    *,
    clock: Clock,
    intended_lamports: int,
) -> list[CheckResult]:
    """Rows for the data-backed checks, in the stable report order."""
    rows: list[CheckResult] = []
    if "mint_authority" in runnable:
        rows.append(
            _reader_row(
                "mint_authority",
                readings.auth,
                check_mint_authority,
                clock,
                weight=Decimal("0.15"),
                blind_reason="mint authority unreadable",
                evidence=evidence,
            )
        )
    if "freeze_authority" in runnable:
        rows.append(
            _reader_row(
                "freeze_authority",
                readings.auth,
                check_freeze_authority,
                clock,
                weight=Decimal("0.15"),
                blind_reason="freeze authority unreadable",
                evidence=evidence,
            )
        )
    if "lp_status" in runnable:
        rows.append(
            _reader_row(
                "lp_status",
                readings.lp,
                check_lp_status,
                clock,
                weight=Decimal("0.15"),
                blind_reason="curve account unreadable",
                evidence=evidence,
            )
        )
    if "top10_concentration" in runnable:
        rows.append(
            _reader_row(
                "top10_concentration",
                readings.top,
                lambda top: check_top10_concentration(top, active),
                clock,
                weight=Decimal("0.15"),
                blind_reason="holder sample unreadable",
                evidence=evidence,
            )
        )
    if "deployer_history" in runnable:
        if readings.creator is None:
            rows.append(
                _blind(
                    "deployer_history",
                    Decimal("0.10"),
                    "creator not on the curve account or the PumpSwap pool",
                )
            )
        else:
            rows.append(
                _reader_row(
                    "deployer_history",
                    readings.dep,
                    lambda dep: check_deployer_history(dep, active),
                    clock,
                    weight=Decimal("0.10"),
                    blind_reason="deployer history unreadable; rpc_error=1",
                    evidence=evidence,
                )
            )
    if "token2022_extensions" in runnable:
        rows.append(
            _reader_row(
                "token2022_extensions",
                readings.meta,
                check_token2022_extensions,
                clock,
                weight=Decimal("0.05"),
                blind_reason="mint metadata unreadable",
                evidence=evidence,
            )
        )
    if "liquidity_depth" in runnable:
        rows.append(
            _reader_row(
                "liquidity_depth",
                readings.liq,
                lambda liq: check_liquidity_depth(liq, intended_lamports, active),
                clock,
                weight=Decimal("0.15"),
                blind_reason="liquidity unreadable",
                evidence=evidence,
            )
        )
    return rows


def _insert_by_checklist(rows: list[CheckResult], row: CheckResult) -> None:
    """Place ``row`` among the scored rows in ``CHECK_IDS`` order."""
    index = CHECK_IDS.index(row.id)
    for at, existing in enumerate(rows):
        if CHECK_IDS.index(existing.id) > index:
            rows.insert(at, row)
            return
    rows.append(row)


def _advisory_rows(wanted: set[str], evidence: list[Evidence], clock: Clock) -> list[CheckResult]:
    """Advisory checks with no reader. Bundler has its own RPC reader."""
    rows: list[CheckResult] = []
    for check_id in CHECK_IDS:
        if check_id == "bundler_cluster":
            continue
        if check_id in ADVISORY_IDS and check_id in wanted:
            rows.append(
                CheckResult(
                    id=check_id,
                    status="blind",
                    value=None,
                    threshold=None,
                    weight=Decimal(0),
                    reason="no Phase-3 data source; advisory blind",
                )
            )
            evidence.append(
                Evidence(check=check_id, source="unwired", slot=None, fetched_at=utcnow(clock))
            )
    return rows


def _score(rows: list[CheckResult]) -> Decimal:
    score = Decimal(100)
    for row in rows:
        if row.status == "warn":
            score -= _WARN_PENALTY
        elif row.status == "fail":
            score -= _FAIL_PENALTY
    return max(Decimal(0), score)


def _verdict(
    score: Decimal, forced_kill: bool, active: SafetyThresholds
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    if forced_kill or score < Decimal(str(active.kill_below_score)):
        return "KILL"
    if score < Decimal(str(active.conditional_below_score)):
        return "CONDITIONAL"
    return "CLEAR"


def _status(rows: list[CheckResult], check_id: str) -> str | None:
    for row in rows:
        if row.id == check_id:
            return row.status
    return None


def _cap_clear(
    verdict: Literal["CLEAR", "CONDITIONAL", "KILL"],
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    if verdict == "CLEAR":
        return "CONDITIONAL"
    return verdict


def _apply_paper_caps(
    verdict: Literal["CLEAR", "CONDITIONAL", "KILL"], rows: list[CheckResult]
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    """Paper caps. A KILL from any other check stays a KILL.

    Bundler WARN is an advisory note and does not change the verdict.
    Bundler FAIL caps CLEAR at CONDITIONAL and never forces KILL.
    Bundler BLIND is at most CONDITIONAL, and only when honeypot, lp_status
    and liquidity_depth are live passes. Otherwise that BLIND is KILL.
    A deployer_history WARN is at most CONDITIONAL.
    A WARN on creator flow, the funder cluster, or curve drawdown is at most
    CONDITIONAL. A FAIL or BLIND on those required ids is KILL.
    """
    if verdict == "KILL":
        return verdict
    if _status(rows, "deployer_history") == "warn":
        verdict = _cap_clear(verdict)
    for check_id in _FLOW_IDS:
        if _status(rows, check_id) == "warn":
            verdict = _cap_clear(verdict)
    bundler = _status(rows, "bundler_cluster")
    if bundler == "fail":
        return _cap_clear(verdict)
    if bundler != "blind":
        return verdict
    live = all(
        _status(rows, check_id) == "pass"
        for check_id in (
            "honeypot",
            "lp_status",
            "liquidity_depth",
        )
    )
    if not live:
        return "KILL"
    return _cap_clear(verdict)


def _kill_facts(
    rows: list[CheckResult], *, advisory_active: bool, fee_creator: bool = False
) -> tuple[list[str], list[str], list[str]]:
    """Required blinds, advisory holder blinds, and required fails.

    A fail counts only when its id is in ``REQUIRED_IDS``. A warn does not
    count. Advisory ids are absent from ``REQUIRED_IDS``, so a fail there
    does not count. The holder-pair carve-out applies only to BLIND. A
    fee-program creator's deployer BLIND is not advisory: a history read
    that failed after the launcher was found is KILL.
    """
    blind_required: list[str] = []
    advisory_blind: list[str] = []
    failed_required: list[str] = []
    for row in rows:
        if row.status == "fail" and row.id in REQUIRED_IDS:
            failed_required.append(row.id)
            continue
        if row.status != "blind" or row.id not in REQUIRED_IDS:
            continue
        advisory = advisory_active and row.id in HOLDER_ADVISORY_PAIR
        if advisory and fee_creator and row.id == "deployer_history":
            advisory = False
        if advisory:
            advisory_blind.append(row.id)
        else:
            blind_required.append(row.id)
    return blind_required, advisory_blind, failed_required


async def _append_transfer_tax(
    inp: ScoreReportIn,
    runnable: list[CheckId],
    rows: list[CheckResult],
    evidence: list[Evidence],
    *,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> None:
    """Score the mint's transfer fee when the caller asked for it."""
    if "transfer_tax" not in runnable:
        return
    outcome = await run_transfer_tax_check(mint=inp.mint, rpc=rpc, thresholds=thresholds)
    _insert_by_checklist(rows, outcome.result)
    evidence.append(
        Evidence(
            check="transfer_tax",
            source=outcome.source,
            slot=outcome.slot,
            fetched_at=utcnow(rpc.clock),
        )
    )


async def _intended_lamports(inp: ScoreReportIn, honeypot: HoneypotProbe | None) -> int:
    """Caller size, else the honeypot probe resolved once. ``0`` means unknown."""
    if inp.intended_size_lamports > 0:
        return inp.intended_size_lamports
    if honeypot is None:
        return 0
    resolved = await resolve_probe_lamports(honeypot)
    if resolved is None or resolved <= 0:
        return 0
    return resolved


async def _append_bundler(
    inp: ScoreReportIn,
    wanted: set[str],
    rows: list[CheckResult],
    evidence: list[Evidence],
    *,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
) -> None:
    """Score early-buyer clusters. A failed read is BLIND and stays advisory."""
    if "bundler_cluster" not in wanted:
        return
    try:
        row = await run_bundler_check(
            mint=inp.mint,
            curve_account=inp.curve_account,
            rpc=rpc,
            thresholds=thresholds,
        )
    except (DataStale, RpcError):
        row = CheckResult(
            id="bundler_cluster",
            status="blind",
            value=None,
            threshold=None,
            weight=Decimal(0),
            reason="bundler window unreadable",
        )
    rows.append(row)
    evidence.append(
        Evidence(
            check="bundler_cluster",
            source=SOLANA_RPC_SOURCE,
            slot=None,
            fetched_at=utcnow(rpc.clock),
        )
    )


def _launchers_from(dep: dict[str, Any] | None) -> list[str]:
    """Launcher wallet named on a fee-program history row, if the scan resolved one."""
    if dep is None:
        return []
    flag = dep.get("creator_flag")
    if not isinstance(flag, str) or "launcher = " not in flag:
        return []
    wallet = flag.split("launcher = ", 1)[1].split(";", 1)[0].strip()
    return [wallet] if wallet else []


def _flow_blind(check_id: CheckId, reason: str) -> CheckResult:
    return CheckResult(
        id=check_id,
        status="blind",
        value=None,
        threshold=None,
        weight=Decimal(0),
        reason=reason,
    )


async def _append_flow(
    inp: ScoreReportIn,
    wanted: set[str],
    rows: list[CheckResult],
    evidence: list[Evidence],
    *,
    rpc: RpcClient,
    thresholds: SafetyThresholds,
    readings: _Readings,
) -> None:
    """Creator sell, funder cluster, and curve drawdown. A failed read is BLIND."""
    asked = [check_id for check_id in CHECK_IDS if check_id in _FLOW_IDS and check_id in wanted]
    if not asked:
        return
    dep = readings.dep
    unresolved = bool(dep is not None and dep.get("fee_program_unresolved") is True)
    creator = readings.creator or inp.creator
    launchers = _launchers_from(dep if isinstance(dep, dict) else None)
    stamped = utcnow(rpc.clock)
    try:
        if "creator_flow" in asked:
            rows.append(
                await run_creator_flow_check(
                    mint=inp.mint,
                    curve_account=inp.curve_account,
                    creator=creator,
                    launchers=launchers,
                    unresolved=unresolved,
                    rpc=rpc,
                    thresholds=thresholds,
                )
            )
        if "funder_cluster" in asked:
            rows.append(
                await run_funder_cluster_check(
                    mint=inp.mint,
                    curve_account=inp.curve_account,
                    creator=creator,
                    launchers=launchers,
                    unresolved=unresolved,
                    rpc=rpc,
                    thresholds=thresholds,
                )
            )
        if "curve_drawdown" in asked:
            draw = await run_curve_drawdown_check(
                mint=inp.mint,
                curve_account=inp.curve_account,
                rpc=rpc,
                thresholds=thresholds,
            )
            rows.append(draw.result)
    except (DataStale, RpcError):
        present = {row.id for row in rows}
        for check_id in asked:
            if check_id not in present:
                rows.append(_flow_blind(check_id, "flow history unreadable"))
    for check_id in asked:
        evidence.append(
            Evidence(check=check_id, source=SOLANA_RPC_SOURCE, slot=None, fetched_at=stamped)
        )


async def _append_honeypot(
    inp: ScoreReportIn,
    runnable: list[CheckId],
    readings: _Readings,
    rows: list[CheckResult],
    evidence: list[Evidence],
    *,
    honeypot: HoneypotProbe | None,
    clock: Clock,
    intended_lamports: int,
) -> None:
    """Score the required Jupiter sell probe when the caller asked for it."""
    if "honeypot" not in runnable:
        return
    size = intended_lamports if intended_lamports > 0 else None
    outcome = await run_honeypot_check(
        mint=inp.mint, metadata=readings.meta, probe=honeypot, size_lamports=size
    )
    _insert_by_checklist(rows, outcome.result)
    evidence.append(
        Evidence(check="honeypot", source=outcome.source, slot=None, fetched_at=utcnow(clock))
    )


_FEE_GATES = (
    "mint_authority",
    "freeze_authority",
    "transfer_tax",
    "token2022_extensions",
    "honeypot",
    "liquidity_depth",
    "top10_concentration",
    "bundler_cluster",
    "creator_flow",
    "funder_cluster",
    "curve_drawdown",
)


def _unresolved_fee_verdict(
    verdict: Literal["CLEAR", "CONDITIONAL", "KILL"],
    rows: list[CheckResult],
    mint: str,
    path: str | None,
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    """CONDITIONAL only when every fee gate passes and the registry is clear."""
    try:
        kills = read_session_kills(path)
    except SessionKillFileError:
        return "KILL"
    blocked = (
        mint in kills
        or verdict == "KILL"
        or any(_status(rows, check_id) != "pass" for check_id in _FEE_GATES)
    )
    if blocked:
        return "KILL"
    return "CONDITIONAL"


def _apply_fee_program(
    verdict: Literal["CLEAR", "CONDITIONAL", "KILL"],
    rows: list[CheckResult],
    mint: str,
    path: str | None,
    mode: str,
    *,
    fee_creator: bool = False,
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    """Unresolved fee-program creators are never CLEAR. Paper only.

    CONDITIONAL requires every gate to be a strict pass and a readable kill
    registry that does not name ``mint``. One exception: this does not stack
    with the bundler BLIND cap. A fee-program creator whose deployer check is
    BLIND is KILL. That includes a launcher that was found but whose history
    read failed. The unpaid-provider advisory carve-out does not apply.
    """
    if mode != "paper":
        return verdict
    deployer = _status(rows, "deployer_history")
    if fee_creator and deployer == "blind":
        return "KILL"
    if deployer != "fee_program_unresolved":
        return verdict
    return _unresolved_fee_verdict(verdict, rows, mint, path)


def _apply_session_kill(
    verdict: Literal["CLEAR", "CONDITIONAL", "KILL"],
    mint: str,
    path: str | None,
) -> Literal["CLEAR", "CONDITIONAL", "KILL"]:
    """A recorded session kill forces KILL. It never turns a KILL into anything else."""
    try:
        kills = read_session_kills(path)
    except SessionKillFileError:
        return "KILL"
    if mint in kills:
        return "KILL"
    return verdict


async def run_score_report(
    inp: ScoreReportIn,
    rpc: RpcClient,
    *,
    thresholds: SafetyThresholds | None = None,
    honeypot: HoneypotProbe | None = None,
    deployer_index_base_url: str = DEFAULT_INDEX_BASE,
    session_kill_file: str | None = None,
    mode: Literal["paper", "live"] = "paper",
    pump_fees_program_id: str = PUMP_FEES_PROGRAM_ID,
    fee_program_sig_page_limit: int = 1000,
    fee_program_sig_page_budget: int = 4,
) -> dict[str, Any]:
    """Compose the readers and return a validated ``ScoreReportOut`` payload."""
    active = resolve_thresholds(inp.thresholds, thresholds)
    wanted: set[str] = set(inp.checks) if inp.checks is not None else set(CHECK_IDS)
    unknown = sorted(wanted - set(CHECK_IDS))
    if unknown:
        raise DataStale(f"safety.score_report unknown check ids: {unknown}")
    runnable = [c for c in CHECK_IDS if c in wanted and c not in ADVISORY_IDS]

    evidence: list[Evidence] = []
    with rpc.request_budget(REPORT_REQUEST_BUDGET):
        intended = await _intended_lamports(inp, honeypot)
        readings = await _read_all(
            inp,
            rpc,
            runnable,
            intended_lamports=intended,
            thresholds=active,
            index_base_url=deployer_index_base_url,
            mode=mode,
            program_id=pump_fees_program_id,
            sig_page_limit=fee_program_sig_page_limit,
            sig_page_budget=fee_program_sig_page_budget,
        )
        rows = _reader_rows(
            inp, runnable, readings, active, evidence, clock=rpc.clock, intended_lamports=intended
        )
        await _append_transfer_tax(inp, runnable, rows, evidence, rpc=rpc, thresholds=active)
        await _append_honeypot(
            inp,
            runnable,
            readings,
            rows,
            evidence,
            honeypot=honeypot,
            clock=rpc.clock,
            intended_lamports=intended,
        )
        await _append_bundler(inp, wanted, rows, evidence, rpc=rpc, thresholds=active)
        await _append_flow(
            inp, wanted, rows, evidence, rpc=rpc, thresholds=active, readings=readings
        )
    rows.extend(_advisory_rows(wanted, evidence, rpc.clock))
    creator_flag = None
    if readings.dep is not None and isinstance(readings.dep.get("creator_flag"), str):
        creator_flag = readings.dep["creator_flag"]
        rows = [
            row.model_copy(update={"reason": f"{row.reason}; {creator_flag}"})
            if row.id == "deployer_history" and creator_flag not in row.reason
            else row
            for row in rows
        ]

    score = _score(rows)
    top = readings.top
    top5 = Decimal(str((top or {}).get("top5_share", "0")))
    # Top-5 share only. A required fail forces KILL without setting this flag.
    hard_veto = bool(top is not None and top5 > Decimal(str(active.top5_share_veto)))
    advisory_active = not paid_rpc_provider_recorded()
    fee_creator = bool(readings.dep is not None and readings.dep.get("fee_program_creator") is True)
    blind_required, advisory_blind_checks, failed_required = _kill_facts(
        rows, advisory_active=advisory_active, fee_creator=fee_creator
    )
    verdict = _apply_fee_program(
        _apply_session_kill(
            _apply_paper_caps(
                _verdict(score, hard_veto or bool(blind_required) or bool(failed_required), active),
                rows,
            ),
            inp.mint,
            session_kill_file,
        ),
        rows,
        inp.mint,
        session_kill_file,
        mode,
        fee_creator=fee_creator,
    )
    out = {
        "score": int(score),
        "verdict_recommendation": verdict,
        "hard_veto": hard_veto,
        "checks": [r.model_dump() for r in rows],
        "blind_checks": [r.id for r in rows if r.status == "blind"],
        "advisory_blind_checks": advisory_blind_checks,
        "failed_required_checks": failed_required,
        "evidence": [e.model_dump() for e in evidence],
        "thresholds_used": {k: float(getattr(active, k)) for k in _KNOWN_THRESHOLD_KEYS},
        "creator_flag": creator_flag,
        "fee_program_creator": bool(
            readings.dep is not None and readings.dep.get("fee_program_creator") is True
        ),
        "fee_program_unresolved": bool(
            readings.dep is not None and readings.dep.get("fee_program_unresolved") is True
        ),
        "meta": meta_now(
            SOLANA_RPC_SOURCE,
            inp.correlation_id or (str(a) if (a := ambient_correlation()) else None),
            rpc.clock,
        ),
    }
    return ScoreReportOut.model_validate(out).model_dump()


def build_score_report_tool(
    rpc: RpcClient,
    thresholds: SafetyThresholds | None = None,
    *,
    honeypot: HoneypotProbe | None = None,
    deployer_index_base_url: str = DEFAULT_INDEX_BASE,
    session_kill_file: str | None = None,
    mode: Literal["paper", "live"] = "paper",
    pump_fees_program_id: str = PUMP_FEES_PROGRAM_ID,
    fee_program_sig_page_limit: int = 1000,
    fee_program_sig_page_budget: int = 4,
) -> Tool:
    """Bind ``safety.score_report`` to one injected RPC client and thresholds."""

    @tool(SCORE_SPEC)
    async def _score_report(payload: ScoreReportIn) -> dict[str, Any]:
        return await run_score_report(
            payload,
            rpc,
            thresholds=thresholds,
            honeypot=honeypot,
            deployer_index_base_url=deployer_index_base_url,
            session_kill_file=session_kill_file,
            mode=mode,
            pump_fees_program_id=pump_fees_program_id,
            fee_program_sig_page_limit=fee_program_sig_page_limit,
            fee_program_sig_page_budget=fee_program_sig_page_budget,
        )

    return _score_report
