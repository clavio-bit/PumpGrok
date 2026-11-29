"""Authority checks: mint and freeze flags (TOOL-003).

A live authority is a fail: whoever holds it can dilute or freeze holders.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from pumpgrok.tools.safety.checks import CheckResult


def _authority_present(auth: dict[str, Any], key: str) -> bool | None:
    """True or false when the flag was read. ``None`` when the input is missing."""
    value = auth.get(key)
    if key not in auth or not isinstance(value, bool):
        return None
    return value


def check_mint_authority(auth: dict[str, Any]) -> CheckResult:
    """Pass when the mint authority is revoked; fail while one is live.

    A missing flag is BLIND. It is not treated as revoked.
    """
    live = _authority_present(auth, "has_mint_authority")
    if live is None:
        return CheckResult(
            id="mint_authority",
            status="blind",
            value=None,
            threshold="revoked",
            weight=Decimal("0.15"),
            reason="mint authority was not read",
        )
    return CheckResult(
        id="mint_authority",
        status="fail" if live else "pass",
        value=live,
        threshold="revoked",
        weight=Decimal("0.15"),
        reason=(
            "mint authority is live and can dilute holders"
            if live
            else "mint authority revoked; supply is fixed"
        ),
    )


def check_freeze_authority(auth: dict[str, Any]) -> CheckResult:
    """Pass when the freeze authority is revoked; fail while one is live.

    A missing flag is BLIND. It is not treated as revoked.
    """
    live = _authority_present(auth, "has_freeze_authority")
    if live is None:
        return CheckResult(
            id="freeze_authority",
            status="blind",
            value=None,
            threshold="revoked",
            weight=Decimal("0.15"),
            reason="freeze authority was not read",
        )
    return CheckResult(
        id="freeze_authority",
        status="fail" if live else "pass",
        value=live,
        threshold="revoked",
        weight=Decimal("0.15"),
        reason=(
            "freeze authority is live and can lock holder accounts"
            if live
            else "freeze authority revoked; accounts cannot be frozen"
        ),
    )
