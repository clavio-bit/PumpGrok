# RISK rule parity

Paper only. Each row is a rule from the operator risk-limits note and the
desk safety constitution, the code that enforces it, and the test that
fails if the rule is dropped. Live execution, signing, and key custody are
out of this table.

Source of the size and exit numbers: `~/trading-desk/risk-limits.md`, agreed
2026-11-13. Bankroll 100 USDC paper, per-trade 2 percent (2 USDC), max
slippage 500 bps (5 percent), daily loss halt 5 percent, exits SL -20
percent, TP +60 percent, trailing 25 percent, max hold 1800 s. Overrides
are `PUMPGROK_*` env vars.

| Rule | Code | Test |
|---|---|---|
| Required checks. A BLIND or FAIL on a required id is KILL | `REQUIRED_IDS` in `src/pumpgrok/tools/safety/checks/__init__.py`; `_kill_facts` and `_verdict` in `src/pumpgrok/tools/safety/score_report.py` | `tests/tools/safety/test_score_report.py`; `tests/safety/test_blind_advisory.py` |
| With `paid_rpc_provider` recorded, top10 or deployer BLIND is KILL. `none` keeps that pair advisory | `paid_rpc_provider_recorded` in `src/pumpgrok/tools/safety/provider.py`; `HOLDER_ADVISORY_PAIR` | `tests/safety/test_blind_advisory.py`; `tests/safety/test_risk_parity.py` (record is `helius`) |
| A required WARN does not by itself force KILL | `_kill_facts` ignores `warn` | `tests/tools/safety/test_score_report.py::test_required_warn_does_not_force_kill` |
| Bundler BLIND is at most CONDITIONAL, and only when honeypot, lp_status, and liquidity_depth are live passes. Otherwise KILL | `_apply_paper_caps` in `src/pumpgrok/tools/safety/score_report.py` | `tests/safety/test_risk_parity.py` |
| Deployer WARN is confirmed pump.fun creates at `deployer_warn_launches` (3) in the slot window, not raw signatures. A truncated scan below that count is BLIND. A WARN is at most CONDITIONAL | `check_deployer_history` in `src/pumpgrok/tools/safety/checks/readers.py`; `_apply_paper_caps` | `tests/tools/onchain/test_deployer_pagination.py`; `tests/safety/test_risk_parity.py` |
| Deployer FAIL: `deployer_fail_launches` (10) confirmed creates inside `deployer_fail_window_days` (1), or `deployer_fail_rugs` (1) prior create whose curve account is closed. Undetermined rug or launch status is BLIND. The scan uses `getSignaturesForAddress` limit 1000 and stops once the fail threshold is confirmed. Same `until_slot` is deterministic | `run_deployer_history` in `src/pumpgrok/tools/onchain/deployer_history.py`; `SafetyThresholds` | `tests/tools/onchain/test_deployer_pagination.py` |
| Max 3 open positions | `_step_max_open_positions` in `src/pumpgrok/risk/engine/steps.py`; `RiskBudget.max_open_positions` | `tests/safety/test_risk_parity.py::test_max_three_open_positions`; `tests/risk/test_engine.py::test_max_open_positions_rejects` |
| Liquidity 10x FAIL / 20x WARN. The size is the USDC probe resolved once (about 2 USDC, the same lamports the honeypot buys). `size <= 0` or unknown is BLIND, never a vacuous PASS. A non-SOL quote is BLIND | `check_liquidity_depth` in `src/pumpgrok/tools/safety/checks/readers.py`; `_intended_lamports` in `src/pumpgrok/tools/safety/score_report.py`; `run_liquidity` in `src/pumpgrok/tools/market/liquidity.py` | `tests/safety/test_risk_parity.py::test_liquidity_10x_fails_20x_warns_and_missing_size_is_blind`; `tests/tools/safety/test_operator_probe_size.py` |
| Transfer tax 5 percent WARN / 10 percent FAIL | `run_transfer_tax_check` in `src/pumpgrok/tools/safety/checks/transfer_tax.py`; `SafetyThresholds.transfer_tax_warn_pct` / `transfer_tax_hard_fail_pct` | `tests/safety/test_risk_parity.py::test_transfer_tax_5_warns_and_10_fails`; `tests/tools/safety/test_transfer_tax.py` |
| Top 10 holders 20 percent WARN / 25 percent FAIL. A missing share is BLIND | `check_top10_concentration` in `src/pumpgrok/tools/safety/checks/readers.py` | `tests/safety/test_risk_parity.py::test_top10_20_warns_and_25_fails` |
| Token-2022 dangerous extension (`transferHook`, `permanentDelegate`, `nonTransferable`, `defaultAccountState`, `mintCloseAuthority`) FAIL = KILL. A missing extension list is BLIND | `check_token2022_extensions` in `src/pumpgrok/tools/safety/checks/readers.py`; `REQUIRED_IDS` | `tests/safety/test_risk_parity.py::test_dangerous_token2022_extension_fails_and_kills` |
| Mint authority and freeze authority must be revoked. A live flag FAILs and therefore KILLs. A missing flag is BLIND | `check_mint_authority` / `check_freeze_authority` in `src/pumpgrok/tools/safety/checks/authority.py` | `tests/safety/test_risk_parity.py::test_missing_authority_is_blind_and_a_live_one_kills` |
| Honeypot sell impact above 5 percent slippage (500 bps) is a warning only. The row stays PASS and does not FAIL. The quote `slippageBps` stays 50 | `_sell_row` / `_evidence` in `src/pumpgrok/tools/safety/checks/honeypot.py`; `EngineLimits.max_slippage_bps` | `tests/safety/test_risk_parity.py::test_honeypot_sell_impact_above_5_percent_warns_and_does_not_fail`; `tests/tools/safety/test_honeypot.py::test_sell_impact_above_max_slippage_warns_and_still_passes` |
| Creator comes from the curve account (bytes 49..81) or the PumpSwap `coin_creator` when the caller omits it | `_resolve_creator` in `src/pumpgrok/tools/safety/score_report.py` | `tests/tools/onchain/test_curve_fixtures.py`; live score artifacts |
| Slippage cap default 500 bps | `EngineLimits.max_slippage_bps` in `src/pumpgrok/risk/limits.py`; paper overlay `[limits]` | `tests/config/test_settings_surface_characterization.py` |
| Trade size is 100 USDC times 2 percent, converted at a live SOL/USDC price. No price is BLIND, not 0.2 SOL | `trade_lamports_from_usdc` in `src/pumpgrok/core/bankroll.py`; `read_sol_price_usdc` in `src/pumpgrok/tools/market/sol_price.py`; honeypot resolve in `src/pumpgrok/tools/safety/checks/honeypot.py`; `RiskEngine` `usdc_sizing` in `src/pumpgrok/risk/engine/steps.py` | `tests/tools/safety/test_honeypot.py` |
| Daily loss halt is 5 percent of the 100 USDC bankroll. The loss is realised plus unrealised P&L converted at the live SOL price. A missing price refuses new entries and does not use the 10 SOL ledger. Replay without USDC sizing still uses the lamport baseline so fixture hashes stay stable | `_detect_breach` in `src/pumpgrok/risk/engine/steps.py`; `daily_loss_exceeds_bankroll` in `src/pumpgrok/core/bankroll.py` | `tests/risk/test_usdc_daily_loss.py`; `tests/integrity/test_daily_loss_integer.py` |
| Exits: SL 20, TP 60, trail 25, hold 1800 s, enforced by the paper exit watcher | `ExitsSettings` in `src/pumpgrok/config/sections/engine.py`; `exit_signal` in `src/pumpgrok/engine/exits.py`; `ExitRules` | `tests/engine/test_exit_defaults.py`; `tests/replay/test_replay_exits.py` |
| Open paper positions are polled from the supervisor tick. Interval `safety.position_watch_interval_s` (30 s) and at most `position_watch_max_per_poll` (1) reads per poll. A trigger is a paper `rug_alert` plus a paper close | `PaperPositionPoller` in `src/pumpgrok/supervisor/position_watch.py`; `_poll_open_positions` in `src/pumpgrok/supervisor/scheduler/supervisor.py`; wired from `run_once_replay` and serve | `tests/supervisor/test_position_watch_tick.py` |
| Open curve is not migrated. Progress is real SOL over 85 SOL when the quote is SOL | `check_lp_status` in `src/pumpgrok/tools/safety/checks/readers.py`; `curve_progress` | `tests/tools/onchain/test_curve_fixtures.py`; `artifacts/score-g9ff.json` |
| Open-curve liquidity is real SOL reserves, and PumpSwap liquidity is the WSOL vault, both compared with the resolved probe size above. A non-SOL quote is BLIND | `run_liquidity` in `src/pumpgrok/tools/market/liquidity.py` | `tests/tools/market/test_market_reads.py`; `tests/tools/onchain/test_pumpswap.py` |
| Top 10 excludes the curve PDA and its token account | `curve_token_accounts` in `src/pumpgrok/tools/onchain/curve_accounts.py`; `exclusion_reason` | `tests/tools/onchain/test_curve_fixtures.py` |
| Incomplete SOL real reserves above 90 SOL, or virtual reserves above 200 SOL, are rejected (BLIND), not reported | `_check_quote_bounds` in `src/pumpgrok/tools/onchain/curve_layout.py` | `tests/tools/onchain/test_curve_layout.py` |
| Paper position watch: creator sell or transfer, LP fail, mint or freeze authority set, liquidity drop, honeypot re-probe. The signal is a paper `rug_alert`. No live send | `src/pumpgrok/tools/safety/position_watch.py` | `tests/tools/safety/test_position_watch.py` |

The supervisor tick calls the poller. Replay fixture cycles attach it too.
A failed read does not write a row and does not move the fixture clock.
The replay risk engine leaves USDC sizing off, so its daily-loss check
stays on lamport equity and the pinned replay hashes do not move. The
operator paper engine (`usdc_sizing`) measures the halt in USDC.

`bundler_cluster` still has no data source, so it is BLIND by construction.
Under the cap above, a paper report cannot be CLEAR while that check is blind.
