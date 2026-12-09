"""Safety check result envelope and check-id vocabulary (TOOL-003).

Every check returns a reasoned row; a check without data returns
``status="blind"`` instead of raising. ``REQUIRED_IDS`` force a KILL
verdict when blind or when status is ``fail``. A ``warn`` does not.
``ADVISORY_IDS`` (bundler cluster) never forces the verdict on its own,
including on fail. A bundler BLIND still caps a paper report. The SAFE-4/SAFE-8
carve-out applies only to BLIND (amendment 2026-11-13).
Honeypot is required: a quote-only Jupiter round trip at the intended
position (amendment 2026-11-13). Transfer tax is required: it reads the
mint account (amendment 2026-11-13).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

CheckId = Literal[
    "mint_authority",
    "freeze_authority",
    "lp_status",
    "transfer_tax",
    "honeypot",
    "top10_concentration",
    "bundler_cluster",
    "creator_flow",
    "funder_cluster",
    "curve_drawdown",
    "deployer_history",
    "token2022_extensions",
    "liquidity_depth",
]

CHECK_IDS: tuple[CheckId, ...] = (
    "mint_authority",
    "freeze_authority",
    "lp_status",
    "transfer_tax",
    "honeypot",
    "top10_concentration",
    "bundler_cluster",
    "creator_flow",
    "funder_cluster",
    "curve_drawdown",
    "deployer_history",
    "token2022_extensions",
    "liquidity_depth",
)

REQUIRED_IDS: frozenset[str] = frozenset(
    {
        "mint_authority",
        "freeze_authority",
        "lp_status",
        "transfer_tax",
        "honeypot",
        "top10_concentration",
        "creator_flow",
        "funder_cluster",
        "curve_drawdown",
        "deployer_history",
        "token2022_extensions",
        "liquidity_depth",
    }
)


ADVISORY_IDS: frozenset[str] = frozenset({"bundler_cluster"})

# Amendment 2026-10-25: SAFE-4 (top10_concentration) and SAFE-8
# (deployer_history) report BLIND as advisory while no paid RPC provider is
# recorded; every other required blind still forces KILL.
HOLDER_ADVISORY_PAIR: frozenset[str] = frozenset({"top10_concentration", "deployer_history"})


class CheckResult(BaseModel):
    """One scored check with a human-readable reason (never a bare boolean)."""

    model_config = ConfigDict(frozen=True)

    id: CheckId
    status: Literal["pass", "warn", "fail", "blind", "fee_program_unresolved"]
    value: str | float | bool | None = None
    threshold: str | float | None = None
    weight: Decimal = Field(ge=0, le=1)
    reason: str = Field(min_length=1)
