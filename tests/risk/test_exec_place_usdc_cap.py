"""Exec place reaches the engine USDC cap when marks are fresh.

An open position without a mark stops at data_stale before a fill. With a
fresh mark the same order is filled at the engine cap: 2 USDC, or 1 USDC
when the creator is the fee program. The requested size above that cap is
not what fills. Isolated ledger and kill file. HYPERLIQUID_PRIVATE_KEY unset.
"""

from __future__ import annotations

import asyncio
import json
import os
import random
from decimal import Decimal
from pathlib import Path

from pumpgrok.core.adapter import OrderRequest
from pumpgrok.core.ids import IdFactory
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.execution.paper_adapter.adapter import PaperAdapter
from pumpgrok.execution.paper_adapter.models import CurveSnapshot
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.replay.rng import make_rng
from pumpgrok.risk.engine import RiskEngine
from pumpgrok.risk.limits import EngineLimits

os.environ.pop("HYPERLIQUID_PRIVATE_KEY", None)

MINT_HELD = "So11111111111111111111111111111111111111112"
MINT_BUY = "7KUy5nbNhwfxJKMLZFJG9rKAkDR9T8M9UQTQHdAmpump"
MINT_FEE = "8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump"
TICKET = "SOL-20261113-001"
TICKET_FEE = "SOL-20261113-002"
START = 1_700_000_000.0
S0 = 42_000_000_000
T0 = 764_000_000_000_000
# 100 USDC per SOL. 2 USDC is 0.02 SOL. 1 USDC is 0.01 SOL.
TWO_USDC = 20_000_000
ONE_USDC = 10_000_000
OVER_TWO = 100_000_000


def _kill(tmp: Path) -> Path:
    path = tmp / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    return path


def _open(store: LedgerStore, clock: FixtureClock, mint: str) -> None:
    store.append(
        ts_utc=format_ts_utc(clock.now()),
        source="paper",
        correlation_id="test",
        idempotency_key=f"pos-{mint}",
        type="PositionOpened",
        payload={
            "source": "paper",
            "mint": mint,
            "price_entry": "0.00001",
            "token_units": 1_000,
            "cost_basis_lamports": 1_000,
            "opened_ts_utc": format_ts_utc(clock.now()),
            "symbol": "TST",
            "creator": "Creator1111111111111111111111111111111111",
            "ticket_id": TICKET,
            "score": "0.8",
        },
    )


def _mark(store: LedgerStore, clock: FixtureClock, mint: str) -> None:
    ts = format_ts_utc(clock.now())
    store.append(
        ts_utc=ts,
        source="paper",
        correlation_id="test",
        idempotency_key=f"mtm-{mint}",
        type="MarkToMarket",
        payload={
            "source": "paper",
            "ts_source": "curve",
            "cash_lamports": 10_000_000_000,
            "equity_lamports": 10_000_000_000,
            "unrealized_lamports": 0,
            "prices_json": json.dumps(
                {
                    mint: {
                        "mtm_lamports": 1_000,
                        "venue_fee_lamports": 0,
                        "spot": "0.00001",
                        "ts_utc": ts,
                        "source": "curve",
                    }
                }
            ),
        },
    )


class _Curve:
    def __init__(self, mint: str) -> None:
        self._snap = CurveSnapshot(mint=mint, s_lamports=S0, t_units=T0, source="fixture")

    async def curve(self, mint: str) -> CurveSnapshot:
        return self._snap


def _engine(
    store: LedgerStore, clock: FixtureClock, kill: Path, *, limits: EngineLimits | None = None
) -> RiskEngine:
    return RiskEngine(
        store=store,
        budget=RiskBudget(),
        ids=IdFactory(clock, random.Random(1)),
        clock=clock,
        limits=limits,
        autonomy="autonomous-paper",
        usdc_sizing=True,
        sol_price_usdc=Decimal("100"),
        session_kill_path=kill,
        env={},
        killswitch_path=kill.parent / "no-killswitch",
        get_reserves=lambda _mint: (S0, T0),
    )


def _order(clock: FixtureClock, mint: str, size: int, *, fee: bool, ticket: str) -> OrderRequest:
    ids = IdFactory(clock, random.Random(size))
    return OrderRequest(
        ticket_id=ticket,
        mint=mint,
        side="buy",
        decision_id=ids.ulid(),
        size_lamports=size,
        max_slippage_bps=50,
        approval_id=f"apr-{ids.ulid()}",
        correlation_id="test",
        fee_program_creator=fee,
    )


def test_without_a_fresh_mark_the_engine_stops_at_data_stale(tmp_path: Path) -> None:
    clock = FixtureClock(start=START)
    store = LedgerStore(str(tmp_path / "ledger.sqlite"))
    kill = _kill(tmp_path)
    try:
        _open(store, clock, MINT_HELD)
        decision = _engine(store, clock, kill).check(
            _order(clock, MINT_BUY, OVER_TWO, fee=False, ticket=TICKET),
            seat="bot-04-sniper",
        )
        assert decision.passed is False
        assert decision.reason == "data_stale"
    finally:
        store.close()


async def _fill(adapter: PaperAdapter, clock: FixtureClock, request: OrderRequest) -> int:
    task = asyncio.create_task(adapter.place(request, seat="bot-04-sniper", correlation_id="test"))
    for _ in range(400):
        if task.done():
            break
        clock.advance_to(clock.now() + 1.0)
        await asyncio.sleep(0)
    fill = await task
    return int(fill.filled_lamports)


async def test_exec_place_fills_the_two_usdc_cap_when_marks_are_fresh(tmp_path: Path) -> None:
    clock = FixtureClock(start=START)
    store = LedgerStore(str(tmp_path / "ledger.sqlite"))
    kill = _kill(tmp_path)
    try:
        _open(store, clock, MINT_HELD)
        _mark(store, clock, MINT_HELD)
        # The fill yields on the fixture clock. The mark stays inside this window.
        engine = _engine(store, clock, kill, limits=EngineLimits(mtm_interval_s=10_000))
        request = _order(clock, MINT_BUY, OVER_TWO, fee=False, ticket=TICKET)
        decision = engine.check(request, seat="bot-04-sniper")
        assert decision.reason != "data_stale"
        assert decision.passed is True
        assert decision.capped is True
        assert decision.size_lamports == TWO_USDC
        adapter = PaperAdapter(
            store=store,
            risk=engine,
            ids=IdFactory(clock, make_rng(3)),
            clock=clock,
            rng=make_rng(3),
            budget=RiskBudget(),
            price_source=_Curve(MINT_BUY),
            p_drop=0.0,
        )
        filled = await _fill(adapter, clock, request)
        assert filled == TWO_USDC
        assert filled < OVER_TWO
    finally:
        store.close()


async def test_exec_place_fills_the_one_usdc_fee_program_cap_when_marks_are_fresh(
    tmp_path: Path,
) -> None:
    clock = FixtureClock(start=START)
    store = LedgerStore(str(tmp_path / "ledger.sqlite"))
    kill = _kill(tmp_path)
    try:
        _open(store, clock, MINT_HELD)
        _mark(store, clock, MINT_HELD)
        engine = _engine(store, clock, kill, limits=EngineLimits(mtm_interval_s=10_000))
        request = _order(clock, MINT_FEE, TWO_USDC, fee=True, ticket=TICKET_FEE)
        decision = engine.check(request, seat="bot-04-sniper")
        assert decision.reason != "data_stale"
        assert decision.passed is True
        assert decision.capped is True
        assert decision.size_lamports == ONE_USDC
        adapter = PaperAdapter(
            store=store,
            risk=engine,
            ids=IdFactory(clock, make_rng(4)),
            clock=clock,
            rng=make_rng(4),
            budget=RiskBudget(),
            price_source=_Curve(MINT_FEE),
            p_drop=0.0,
        )
        filled = await _fill(adapter, clock, request)
        assert filled == ONE_USDC
        assert filled < TWO_USDC
    finally:
        store.close()
