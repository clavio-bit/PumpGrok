"""Engine settings sections: launch-monitor filter, scoring, exit rules and safety thresholds.

Split out of config/settings.py (11-04, CONTEXT D-11). Each section keeps its class name, field
set, validators and defaults, so its JSON schema and default-value digest stay as pinned in
tests/config/test_settings_surface_characterization.py.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class FilterSettings(BaseModel):
    """Launch-monitor admission gates (vendor FilterConfig, ASCII codes)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    min_unique_buyers: int = Field(default=5, ge=0)
    max_curve_progress: float = Field(default=0.40, ge=0)
    require_metadata: bool = True
    min_age_seconds: float = Field(default=120.0, ge=0)
    max_risk_score: float = Field(default=7.0, ge=0)
    min_total_score: float = Field(default=0.65, ge=0)
    block_creator_after_rugs: int = Field(default=1, ge=0)
    rug_loss_pct: float = Field(default=60.0, ge=0)
    one_position_per_creator: bool = True
    forget_creators_after_days: float = Field(default=30.0, ge=0)


class ScoringWeights(BaseModel):
    """Component weights; must sum to 1 downstream (vendor ScoringWeights)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audit: float = 0.30
    narrative: float = 0.25
    timing: float = 0.15
    metrics: float = 0.30


class ScoringSettings(BaseModel):
    """Engine scoring knobs (vendor ScoringConfig)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    weights: ScoringWeights = Field(default_factory=ScoringWeights)
    timing_cache_seconds: float = Field(default=900.0, ge=0)


class ExitsSettings(BaseModel):
    """Exit-rule thresholds. Separate from ``risk`` (Pitfall 15, R20)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Operator risk-limits note, 2026-11-19: SL -20%, TP +60%, trail 25%, hold 1800s.
    stop_loss_pct: float = Field(default=20.0, ge=0)
    take_profit_pct: float = Field(default=60.0, ge=0)
    trailing_stop_pct: float = Field(default=25.0, ge=0)
    max_hold_seconds: float = Field(default=1800.0, ge=0)
    stop_loss_poll_seconds: float = Field(default=15.0, ge=0)


class SafetyThresholds(BaseModel):
    """Score-report check thresholds (TOOL-003; REVIEW defaults from agents/risk.md)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    transfer_tax_hard_fail_pct: float = Field(default=10.0, ge=0)
    transfer_tax_warn_pct: float = Field(default=5.0, ge=0)
    top10_concentration_warn_pct: float = Field(default=20.0, ge=0)
    top10_concentration_fail_pct: float = Field(default=25.0, ge=0)
    liquidity_multiple_min: float = Field(default=10.0, ge=0)
    liquidity_multiple_recommended: float = Field(default=20.0, ge=0)
    lp_lock_min_days: float = Field(default=180.0, ge=0)
    creator_share_veto: float = Field(default=0.25, ge=0)
    top5_share_veto: float = Field(default=0.80, ge=0)
    kill_below_score: float = Field(default=40.0, ge=0)
    conditional_below_score: float = Field(default=70.0, ge=0)
    # Serial-launcher caution inside the deployer lookback.
    deployer_warn_launches: float = Field(default=3.0, ge=0)
    # Abusive burst: this many confirmed creates inside deployer_fail_window_days.
    deployer_fail_launches: float = Field(default=10.0, ge=0)
    deployer_fail_window_days: float = Field(default=1.0, ge=0)
    # A closed bonding curve on a prior create is a rug. This many rugs FAIL.
    deployer_fail_rugs: float = Field(default=1.0, ge=0)
    # Early-buyer cluster share of supply, in percent. Paper advisory check.
    bundler_warn_supply_pct: float = Field(default=10.0, ge=0)
    bundler_fail_supply_pct: float = Field(default=20.0, ge=0)
    # Early buyers loaded from the creation window. Hitting the cap is BLIND.
    bundler_buyer_cap: float = Field(default=64.0, ge=1, le=500)
    # One-hop funder lookback. A full page that is not exhausted is BLIND.
    bundler_funder_page_limit: float = Field(default=100.0, ge=1, le=1000)
    bundler_funder_page_budget: float = Field(default=3.0, ge=1, le=20)
    # Helius enhanced-transaction pages for one creator. Separate from the RPC budget.
    deployer_index_page_limit: float = Field(default=100.0, ge=1, le=100)
    deployer_index_page_budget: float = Field(default=4.0, ge=1, le=20)
    # Creator sell of supply. Any positive sell below the fail line WARNs.
    creator_sell_fail_supply_pct: float = Field(default=5.0, ge=0)
    # Inbound consolidation into the creator. FAIL needs both wallet and supply bars.
    creator_sweep_fail_wallets: float = Field(default=10.0, ge=0)
    creator_sweep_fail_supply_pct: float = Field(default=5.0, ge=0)
    creator_sweep_warn_wallets: float = Field(default=3.0, ge=0)
    creator_sweep_warn_supply_pct: float = Field(default=1.0, ge=0)
    # Share of supply bought by wallets funded by the creator's first SOL source.
    funder_cluster_warn_supply_pct: float = Field(default=5.0, ge=0)
    funder_cluster_fail_supply_pct: float = Field(default=10.0, ge=0)
    # Real SOL reserve drop from the peak since creation.
    curve_drawdown_warn_pct: float = Field(default=25.0, ge=0)
    curve_drawdown_fail_pct: float = Field(default=50.0, ge=0)
    # Signature pages for the creator, mint, and curve walks. A full last page is BLIND.
    flow_sig_page_limit: float = Field(default=100.0, ge=1, le=1000)
    flow_sig_page_budget: float = Field(default=4.0, ge=1, le=20)
    # Buyers checked for the shared funder. Hitting the cap is BLIND.
    funder_wallet_cap: float = Field(default=32.0, ge=1, le=64)
    funder_page_limit: float = Field(default=20.0, ge=1, le=1000)
    funder_page_budget: float = Field(default=2.0, ge=1, le=8)


class SafetySettings(BaseModel):
    """Safety scoring knobs (TOOL-003). Secrets never live here (STRUCT-008)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    thresholds: SafetyThresholds = Field(default_factory=SafetyThresholds)
    # None derives paper_bankroll_usdc * max_trade_fraction at a live SOL price.
    # Seconds between paper position-watch polls on the supervisor clock.
    position_watch_interval_s: float = Field(default=30.0, ge=0)
    # Open positions read per poll. The rest wait for a later tick.
    position_watch_max_per_poll: int = Field(default=1, ge=0)
    # Keyless Helius enhanced-transaction origin. The key stays in rpc.api_key.
    deployer_index_base_url: str = "https://mainnet.helius-rpc.com"
    # Append-only mint kills. The engine reads this and never rewrites it.
    session_kill_file: str = "var/desk/session_kills.jsonl"
    # pump-fun/pump-public-docs idl/pump_fees.json ``address``.
    pump_fees_program_id: str = "pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ"
    # Pages of getSignaturesForAddress while walking to the mint's oldest signature.
    fee_program_sig_page_limit: int = Field(default=1000, ge=1, le=1000)
    fee_program_sig_page_budget: int = Field(default=4, ge=1, le=20)
    honeypot_probe_sol: Decimal | None = Field(
        default=None,
        description=(
            "Override SOL size for the quote-only honeypot round trip. "
            "None derives paper_bankroll_usdc * max_trade_fraction at a live "
            "SOL/USDC price, and is BLIND when that price is unavailable."
        ),
    )

    @field_validator("deployer_index_base_url")
    @classmethod
    def _tls_index_url(cls, value: str) -> str:
        text = value.strip().rstrip("/")
        if not text.startswith("https://") or "api-key=" in text.lower() or "?" in text:
            raise ValueError("deployer_index_base_url must be a keyless https origin")
        return text

    @field_validator("honeypot_probe_sol")
    @classmethod
    def _probe_sol_positive(cls, value: Decimal | None) -> Decimal | None:
        if value is not None and value <= 0:
            raise ValueError("honeypot_probe_sol must be positive")
        return value
