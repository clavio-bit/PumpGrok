"""Run the three flow checks for a RISK verdict. Read-only. No signing.

CLEAR is blocked by a WARN, FAIL, or BLIND. CONDITIONAL is blocked by a FAIL
or a BLIND. The current real-SOL reserve is returned so the verdict can store
it for the approve and place re-check.
"""

from __future__ import annotations

from pumpgrok.config.settings import SafetyThresholds
from pumpgrok.tools.onchain.creator_flow import run_creator_flow_check
from pumpgrok.tools.onchain.curve_drawdown import run_curve_drawdown_check
from pumpgrok.tools.onchain.curve_layout import CurveDecodeError, decode_curve_account_base64
from pumpgrok.tools.onchain.fee_creator import creator_kind, resolve_launcher
from pumpgrok.tools.onchain.funder_cluster import run_funder_cluster_check
from pumpgrok.tools.onchain.rpc import RpcClient, RpcError
from pumpgrok.tools.safety.checks import CheckResult


def flow_blocks(rows: list[CheckResult], verdict: str) -> str:
    """Empty when ``verdict`` is allowed by these rows."""
    for row in rows:
        if row.status in ("fail", "blind"):
            return f"{row.id} {row.status}: {row.reason}"
        if verdict == "CLEAR" and row.status == "warn":
            return f"{row.id} warn caps CLEAR: {row.reason}"
    return ""


async def _creator_of(rpc: RpcClient, curve_account: str) -> str | None:
    try:
        result = await rpc.call(
            "getAccountInfo",
            [curve_account, {"encoding": "base64"}],
            retry_rpc_errors=True,
        )
    except RpcError:
        return None
    value = result.get("value") if isinstance(result, dict) else None
    data = value.get("data") if isinstance(value, dict) else None
    try:
        state = decode_curve_account_base64(data)
    except CurveDecodeError:
        return None
    creator = state.creator
    if not creator or creator == "11111111111111111111111111111111":
        return None
    return creator


async def assess_verdict_flow(
    rpc: RpcClient,
    *,
    mint: str,
    curve_account: str,
    thresholds: SafetyThresholds,
    program_id: str,
    verdict: str,
    sig_page_limit: int,
    sig_page_budget: int,
) -> tuple[str, int | None]:
    """Refusal detail and the current reserve. A KILL verdict is not assessed here."""
    creator = await _creator_of(rpc, curve_account)
    launchers: list[str] = []
    unresolved = False
    if creator is not None:
        kind = await creator_kind(rpc, creator, program_id)
        if kind == "fees":
            found = await resolve_launcher(
                rpc,
                mint,
                program_id=program_id,
                index=None,
                page_limit=sig_page_limit,
                page_budget=sig_page_budget,
                fail_launches=int(thresholds.deployer_fail_launches),
                fail_window_days=int(thresholds.deployer_fail_window_days),
                fail_rugs=int(thresholds.deployer_fail_rugs),
            )
            unresolved = not found.resolved or not found.launcher
            if found.launcher:
                launchers = [found.launcher]
        elif kind == "unreadable":
            creator = None
    rows = [
        await run_creator_flow_check(
            mint=mint,
            curve_account=curve_account,
            creator=creator,
            launchers=launchers,
            unresolved=unresolved,
            rpc=rpc,
            thresholds=thresholds,
        ),
        await run_funder_cluster_check(
            mint=mint,
            curve_account=curve_account,
            creator=creator,
            launchers=launchers,
            unresolved=unresolved,
            rpc=rpc,
            thresholds=thresholds,
        ),
    ]
    draw = await run_curve_drawdown_check(
        mint=mint, curve_account=curve_account, rpc=rpc, thresholds=thresholds
    )
    rows.append(draw.result)
    return flow_blocks(rows, verdict), draw.current_lamports
