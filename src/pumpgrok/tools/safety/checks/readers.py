"""Concentration, deployer, LP, extension and depth checks (TOOL-003).

Pure functions over the typed reader payloads; thresholds come from
``SafetyThresholds`` (config), never from literals.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.safety.checks import CheckResult

_BURN_OWNERS = frozenset(
    {
        "1nc1nerator11111111111111111111111111111111",
        "11111111111111111111111111111111",
    }
)
_LP_WEIGHT = Decimal("0.15")
# Token-2022 extensions that can seize, freeze, pause, or block a transfer.
_DANGEROUS_EXTENSIONS = frozenset(
    {
        "permanentDelegate",
        "transferHook",
        "transferHookAccount",
        "nonTransferable",
        "nonTransferableAccount",
        "defaultAccountState",
        "mintCloseAuthority",
        "pausable",
        "pausableAccount",
    }
)
# Everything else that this decoder names is benign. An unnamed or unknown
# type is not skipped: the check is BLIND.
_BENIGN_EXTENSIONS = frozenset(
    {
        "metadataPointer",
        "tokenMetadata",
        "immutableOwner",
        "memoTransfer",
        "cpiGuard",
        "interestBearingConfig",
        "scaledUiAmount",
        "groupPointer",
        "tokenGroup",
        "groupMemberPointer",
        "tokenGroupMember",
        "transferFeeConfig",
        "transferFeeAmount",
    }
)


def _lp_row(
    status: Literal["pass", "warn", "fail", "blind"],
    *,
    value: str | None,
    reason: str,
) -> CheckResult:
    return CheckResult(
        id="lp_status",
        status=status,
        value=value,
        threshold="burned or locked",
        weight=_LP_WEIGHT,
        reason=reason,
    )


def _bucket(owner: str, amount: int, creators: set[str], pool: object) -> str:
    if owner in _BURN_OWNERS:
        return "burn"
    if owner in creators:
        return "creator"
    if owner == pool:
        return "pool"
    if amount > 0:
        return "other"
    return "zero"


def _one_holder(holder: object) -> tuple[str, int] | None:
    if not isinstance(holder, dict):
        return None
    owner = holder.get("owner")
    amount = holder.get("amount")
    if not isinstance(owner, str) or isinstance(amount, bool) or not isinstance(amount, int):
        return None
    if amount < 0:
        return None
    return owner, amount


def _holder_amounts(lp: dict[str, Any], supply: int) -> tuple[int, int, int, list[str]] | None:
    """Creator, burn, and pool amounts, plus unrecognized owners. None if the sample is bad."""
    holders = lp.get("holders")
    if not isinstance(holders, list):
        return None
    creators = {
        item for item in (lp.get("creator"), lp.get("coin_creator")) if isinstance(item, str)
    }
    creator_amt = 0
    burn_amt = 0
    pool_amt = 0
    other: list[str] = []
    total = 0
    for holder in holders:
        parsed = _one_holder(holder)
        if parsed is None:
            return None
        owner, amount = parsed
        total += amount
        kind = _bucket(owner, amount, creators, lp.get("pool"))
        if kind == "burn":
            burn_amt += amount
        elif kind == "creator":
            creator_amt += amount
        elif kind == "pool":
            pool_amt += amount
        elif kind == "other":
            other.append(owner)
    if total != supply:
        return None
    return creator_amt, burn_amt, pool_amt, other


def _supply_row(supply: int, recorded: int, detail: str) -> CheckResult | None:
    if supply == 0 and recorded > 0:
        return _lp_row(
            "pass",
            value="burned",
            reason=(
                f"LP mint supply is 0 and the pool records lp_supply={recorded}; "
                f"burned, so it meets lp_lock_min_days. {detail}"
            ),
        )
    if supply == 0:
        return _lp_row(
            "blind",
            value=None,
            reason=f"LP mint supply and pool lp_supply are 0; {detail}",
        )
    return None


def _holder_row(lp: dict[str, Any], supply: int, detail: str) -> CheckResult:
    judged = _holder_amounts(lp, supply)
    if judged is None:
        return _lp_row(
            "blind",
            value=None,
            reason=f"LP holder sample does not cover supply; {detail}",
        )
    creator_amt, burn_amt, pool_amt, other = judged
    if creator_amt > 0:
        status, value, reason = (
            "fail",
            "creator-held",
            f"LP held by the creator ({creator_amt} of {supply}). {detail}",
        )
    elif other:
        status, value, reason = (
            "blind",
            None,
            f"LP held by an unrecognized wallet {other[0]}; {detail}",
        )
    elif burn_amt == supply:
        status, value, reason = ("pass", "burned", f"LP supply sits at a burn address. {detail}")
    elif pool_amt:
        status, value, reason = (
            "blind",
            None,
            f"LP is pool-owned and no lock expiry was read. {detail}",
        )
    else:
        status, value, reason = (
            "blind",
            None,
            f"LP location is not a burn or a known lock. {detail}",
        )
    return _lp_row(status, value=value, reason=reason)  # type: ignore[arg-type]


def _pumpswap_lp(lp: dict[str, Any]) -> CheckResult:
    """Burned LP passes. Creator-held LP fails. Anything else stays blind."""
    detail = str(lp.get("detail") or "PumpSwap pool")
    supply = lp.get("lp_mint_supply")
    recorded = lp.get("pool_lp_supply")
    if isinstance(supply, bool) or not isinstance(supply, int):
        return _lp_row("blind", value=None, reason=f"LP mint supply unreadable; {detail}")
    if isinstance(recorded, bool) or not isinstance(recorded, int):
        return _lp_row("blind", value=None, reason=f"pool lp_supply unreadable; {detail}")
    zero = _supply_row(supply, recorded, detail)
    if zero is not None:
        return zero
    return _holder_row(lp, supply, detail)


def check_lp_status(lp: dict[str, Any]) -> CheckResult:
    """Pass an open curve or burned PumpSwap LP. Never pass an unknown holder."""
    stage = str(lp.get("stage", "unknown"))
    if stage == "bonding_curve":
        progress = lp.get("bonding_progress_pct")
        if lp.get("quote_is_sol") is False:
            progress_text = "quote mint is not SOL, so progress is not a SOL percent"
        elif progress is None:
            progress_text = "bonding progress unread"
        else:
            progress_text = f"bonding progress {progress}%"
        return _lp_row(
            "pass",
            value="not_migrated",
            reason=f"bonding curve not migrated; {progress_text}; no AMM LP to lock",
        )
    if stage == "pumpswap":
        return _pumpswap_lp(lp)
    detail = lp.get("detail")
    if isinstance(detail, str) and detail:
        reason = detail
    else:
        reason = "liquidity stage could not be determined"
    return _lp_row("blind", value=stage, reason=reason)


def _joined(parts: list[str]) -> str:
    if not parts:
        return ""
    return "; " + "; ".join(parts)


def _excluded_phrase(top: dict[str, Any]) -> str:
    exclusions = top.get("exclusions")
    if not isinstance(exclusions, list):
        return ""
    rendered: list[str] = []
    for item in exclusions:
        if not isinstance(item, dict):
            continue
        address = item.get("address")
        why = item.get("reason")
        if isinstance(address, str) and address:
            because = why if isinstance(why, str) and why else "liquidity account"
            rendered.append(f"{address} ({because})")
    if not rendered:
        return ""
    return "excluded " + ", ".join(rendered)


def _pool_phrase(top: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("pool", "base_vault", "quote_vault"):
        value = top.get(key)
        if isinstance(value, str) and value:
            parts.append(f"{key}={value}")
    lookup = top.get("pool_lookup")
    if isinstance(lookup, str) and lookup:
        parts.append(lookup)
    return "; ".join(parts)


def _top10_detail(top: dict[str, Any]) -> str:
    return _joined([part for part in (_excluded_phrase(top), _pool_phrase(top)) if part])


def check_top10_concentration(top: dict[str, Any], thresholds: SafetyThresholds) -> CheckResult:
    """Fail/warn/pass the top-10 supply share. A missing share is BLIND, not zero."""
    blind = top.get("blind_reason")
    if isinstance(blind, str) and blind.strip():
        return CheckResult(
            id="top10_concentration",
            status="blind",
            value=None,
            threshold=None,
            weight=Decimal("0.15"),
            reason=blind.strip(),
        )
    raw_share = top.get("top10_share")
    if "top10_share" not in top or raw_share is None:
        return CheckResult(
            id="top10_concentration",
            status="blind",
            value=None,
            threshold=None,
            weight=Decimal("0.15"),
            reason="top-10 share was not read",
        )
    share = Decimal(str(raw_share)) * Decimal(100)
    pct = float(share)
    status: Literal["fail", "warn", "pass"]
    if pct >= thresholds.top10_concentration_fail_pct:
        status = "fail"
    elif pct >= thresholds.top10_concentration_warn_pct:
        status = "warn"
    else:
        status = "pass"
    return CheckResult(
        id="top10_concentration",
        status=status,
        value=pct,
        threshold=thresholds.top10_concentration_fail_pct,
        weight=Decimal("0.15"),
        reason=f"top-10 holders own {pct:.2f}% of supply{_top10_detail(top)}",
    )


def _count(dep: dict[str, Any], key: str) -> int | None:
    if key not in dep:
        return None
    value = dep[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _deployer_row(
    status: Literal["pass", "warn", "fail", "blind", "fee_program_unresolved"],
    *,
    value: float | bool | None,
    threshold: str | float,
    reason: str,
) -> CheckResult:
    return CheckResult(
        id="deployer_history",
        status=status,
        value=value,
        threshold=threshold,
        weight=Decimal("0.10"),
        reason=reason,
    )


def _abusive_reason(rugs: int, short: int, active: SafetyThresholds) -> str | None:
    if rugs >= active.deployer_fail_rugs:
        return f"creator has {rugs} prior launches whose curve account is closed"
    if short >= active.deployer_fail_launches:
        window = active.deployer_fail_window_days
        return f"creator has {short} launches in {window:g} days"
    return None


def _gap_bits(dep: dict[str, Any]) -> list[str]:
    bits: list[str] = []
    if dep.get("truncated"):
        bits.append("truncated")
    rpc_errors = dep.get("rpc_errors")
    if isinstance(rpc_errors, int) and not isinstance(rpc_errors, bool) and rpc_errors > 0:
        bits.append(f"rpc_error={rpc_errors}")
    unparsed = dep.get("unparsed_creates")
    if isinstance(unparsed, int) and not isinstance(unparsed, bool) and unparsed > 0:
        bits.append(f"unparsed={unparsed}")
    if dep.get("subject_unreadable"):
        bits.append("audited mint create was not counted for its creator")
    if dep.get("undetermined") and not bits:
        bits.append("launch or rug status could not be determined")
    return bits


def _incomplete(dep: dict[str, Any]) -> bool:
    return bool(_gap_bits(dep))


def check_deployer_history(  # noqa: PLR0911
    dep: dict[str, Any], thresholds: SafetyThresholds | None = None
) -> CheckResult:
    """Fail a proven abusive pattern. WARN only when the scan is complete.

    ``tokens_seen`` is confirmed pump.fun creates, not signatures. A missing
    count is BLIND. A FAIL (10 launches in the fail window, or 1 confirmed
    prior rug) stays a FAIL when the scan is otherwise incomplete. Any
    ``rpc_error``, unparsed create, truncated window, or unknown rug status
    is BLIND when a FAIL has not been proven. WARN at 3 launches requires a
    complete scan.
    """
    active = thresholds if thresholds is not None else SafetyThresholds()
    owner = dep.get("creator_owner")
    if owner == "unreadable":
        return _deployer_row(
            "blind",
            value=None,
            threshold=active.deployer_warn_launches,
            reason="creator account unreadable",
        )
    if owner == "other":
        return _deployer_row(
            "blind",
            value=None,
            threshold=active.deployer_warn_launches,
            reason="non-system creator",
        )
    if dep.get("fee_program_unresolved") is True:
        detail = dep.get("unresolved_reason")
        text = detail if isinstance(detail, str) and detail else "fee program launcher unresolved"
        return _deployer_row(
            "fee_program_unresolved",
            value=None,
            threshold=active.deployer_warn_launches,
            reason=text,
        )
    seen = _count(dep, "tokens_seen")
    rugs = _count(dep, "rugs")
    short = _count(dep, "fail_window_launches")
    if seen is None or rugs is None or short is None:
        return _deployer_row(
            "blind",
            value=None,
            threshold=active.deployer_warn_launches,
            reason="deployer launch count is missing",
        )
    abusive = _abusive_reason(rugs, short, active)
    if abusive is not None:
        return _deployer_row(
            "fail",
            value=True,
            threshold="no abusive launch pattern",
            reason=abusive,
        )
    # Unknown rug status, a truncated window, or any rpc/unparsed residue is
    # BLIND unless a FAIL threshold was already proven above. WARN needs a
    # complete scan.
    if _incomplete(dep):
        return _deployer_row(
            "blind",
            value=float(seen),
            threshold=active.deployer_warn_launches,
            reason=_blind_gap(seen, dep),
        )
    if seen >= active.deployer_warn_launches:
        return _deployer_row(
            "warn",
            value=float(seen),
            threshold=active.deployer_warn_launches,
            reason=_warn_reason(seen, dep),
        )
    return _deployer_row(
        "pass",
        value=float(seen),
        threshold=active.deployer_warn_launches,
        reason=f"no known-bad creator history in the slot window; {seen} launches",
    )


def _warn_reason(seen: int, dep: dict[str, Any]) -> str:
    if not _incomplete(dep):
        return f"creator has {seen} launches in the slot window; serial-launcher caution"
    detail = ", ".join(_gap_bits(dep))
    return f"at least {seen} launches in the slot window; {detail}"


def _blind_gap(seen: int, dep: dict[str, Any]) -> str:
    detail = ", ".join(_gap_bits(dep)) or "scan incomplete"
    return f"at least {seen} launches; {detail}"


def _extension_name(item: object) -> str | None:
    if isinstance(item, dict):
        name = item.get("extension")
        return name if isinstance(name, str) and name else None
    if not isinstance(item, str) or not item:
        return None
    for known in _DANGEROUS_EXTENSIONS | _BENIGN_EXTENSIONS:
        if item == known or item.startswith(f"{known} "):
            return known
    if item.startswith("unknown_"):
        return item
    return item


def check_token2022_extensions(meta: dict[str, Any]) -> CheckResult:
    """Fail known-dangerous extensions. Unknown or malformed data is BLIND.

    A benign allow-list passes. A missing list is BLIND, not an empty pass.
    """
    if "extensions" not in meta or not isinstance(meta.get("extensions"), list):
        return CheckResult(
            id="token2022_extensions",
            status="blind",
            value=None,
            threshold="no dangerous extension",
            weight=Decimal("0.05"),
            reason="token-2022 extension list was not read",
        )
    items = meta["extensions"]
    names: list[str] = []
    for item in items:
        name = _extension_name(item)
        if name is None:
            return CheckResult(
                id="token2022_extensions",
                status="blind",
                value=None,
                threshold="no dangerous extension",
                weight=Decimal("0.05"),
                reason="malformed token-2022 extension item",
            )
        names.append(name)
    dangerous = [name for name in names if name in _DANGEROUS_EXTENSIONS]
    if dangerous:
        listed = ", ".join(dangerous)
        return CheckResult(
            id="token2022_extensions",
            status="fail",
            value=float(len(dangerous)),
            threshold="no dangerous extension",
            weight=Decimal("0.05"),
            reason=f"dangerous token-2022 extensions: {listed}",
        )
    unknown = [name for name in names if name not in _BENIGN_EXTENSIONS]
    if unknown:
        listed = ", ".join(unknown)
        return CheckResult(
            id="token2022_extensions",
            status="blind",
            value=None,
            threshold="no dangerous extension",
            weight=Decimal("0.05"),
            reason=f"unknown token-2022 extension types: {listed}",
        )
    count = len(names)
    return CheckResult(
        id="token2022_extensions",
        status="pass",
        value=float(count),
        threshold="none",
        weight=Decimal("0.05"),
        reason=(
            f"{count} known-benign token-2022 extensions" if count else "no token-2022 extensions"
        ),
    )


def check_liquidity_depth(
    liq: dict[str, Any], intended_size_lamports: int, thresholds: SafetyThresholds
) -> CheckResult:
    """Fail/warn/pass the liquidity multiple against configured floors."""
    if liq.get("unscored"):
        detail = liq.get("detail")
        reason = str(detail) if isinstance(detail, str) and detail else "liquidity unreadable"
        return CheckResult(
            id="liquidity_depth",
            status="blind",
            value=None,
            threshold=thresholds.liquidity_multiple_min,
            weight=Decimal("0.15"),
            reason=reason,
        )
    liquidity = int(liq.get("liquidity_lamports", 0))
    detail = liq.get("detail")
    suffix = f"; {detail}" if isinstance(detail, str) and detail else ""
    if liquidity <= 0:
        return CheckResult(
            id="liquidity_depth",
            status="fail",
            value=0.0,
            threshold=thresholds.liquidity_multiple_min,
            weight=Decimal("0.15"),
            reason=f"no measurable liquidity for the intended size{suffix}",
        )
    if intended_size_lamports <= 0:
        return CheckResult(
            id="liquidity_depth",
            status="blind",
            value=None,
            threshold=thresholds.liquidity_multiple_min,
            weight=Decimal("0.15"),
            reason=f"intended size is missing or not positive; depth check is blind{suffix}",
        )
    multiple = liquidity / intended_size_lamports
    status: Literal["fail", "warn", "pass"]
    if multiple < thresholds.liquidity_multiple_min:
        status = "fail"
    elif multiple < thresholds.liquidity_multiple_recommended:
        status = "warn"
    else:
        status = "pass"
    return CheckResult(
        id="liquidity_depth",
        status=status,
        value=multiple,
        threshold=thresholds.liquidity_multiple_min,
        weight=Decimal("0.15"),
        reason=(
            f"liquidity is {multiple:.1f}x the intended size of "
            f"{intended_size_lamports} lamports{suffix}"
        ),
    )
