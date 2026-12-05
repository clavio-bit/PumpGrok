"""1 USDC cap and one open fee-program position. Paper only. Isolated ledger."""

from __future__ import annotations

import random
from decimal import Decimal
from pathlib import Path

from pumpgrok.core.adapter import OrderRequest
from pumpgrok.core.ids import IdFactory
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.risk.engine import RiskEngine

MINT_A = "So11111111111111111111111111111111111111112"
MINT_B = "7KUy5nbNhwfxJKMLZFJG9rKAkDR9T8M9UQTQHdAmpump"
TICKET = "SOL-20261113-001"
START = 1_700_000_000.0


def _store(tmp_path: Path) -> LedgerStore:
    return LedgerStore(str(tmp_path / "ledger.sqlite"))


def _buy(
    clock: FixtureClock,
    ids: IdFactory,
    mint: str,
    *,
    fee: bool = False,
    creator: bool = False,
    size_lamports: int = 200_000_000,
) -> OrderRequest:
    return OrderRequest(
        ticket_id=TICKET,
        mint=mint,
        side="buy",
        decision_id=ids.ulid(),
        size_lamports=size_lamports,
        max_slippage_bps=50,
        approval_id=f"apr-{ids.ulid()}",
        correlation_id="test",
        fee_program_creator=creator or fee,
        fee_program_unresolved=fee,
    )


def test_second_fee_program_position_is_refused_and_size_is_capped(tmp_path: Path) -> None:
    clock = FixtureClock(start=START)
    store = _store(tmp_path)
    kills = tmp_path / "kills.jsonl"
    kills.write_text("", encoding="utf-8")
    ids = IdFactory(clock, random.Random(3))
    try:
        store.append(
            ts_utc=format_ts_utc(clock.now()),
            source="paper",
            correlation_id="test",
            idempotency_key="pos-open",
            type="PositionOpened",
            payload={
                "source": "paper",
                "mint": MINT_A,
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
        store.append(
            ts_utc=format_ts_utc(clock.now()),
            source="paper",
            correlation_id="test",
            idempotency_key="fee-note",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "bot-02-risk",
                "note_kind": "note",
                "text": f"creator = fee program mint={MINT_A}",
                "refs": [MINT_A],
            },
        )
        engine = RiskEngine(
            store=store,
            budget=RiskBudget(),
            ids=IdFactory(clock, random.Random(1)),
            clock=clock,
            autonomy="autonomous-paper",
            usdc_sizing=True,
            sol_price_usdc=Decimal("100"),
            session_kill_path=kills,
            get_reserves=lambda _mint: (42_000_000_000, 764_000_000_000_000),
        )
        refused = engine.check(_buy(clock, ids, MINT_B, fee=True), seat="bot-04-sniper")
        assert refused.passed is False
        assert refused.reason == "max_open_positions"
    finally:
        store.close()


def test_fee_program_size_caps_at_one_usdc(tmp_path: Path) -> None:
    clock = FixtureClock(start=START)
    store = _store(tmp_path)
    kills = tmp_path / "kills.jsonl"
    kills.write_text("", encoding="utf-8")
    ids = IdFactory(clock, random.Random(4))
    try:
        engine = RiskEngine(
            store=store,
            budget=RiskBudget(),
            ids=IdFactory(clock, random.Random(1)),
            clock=clock,
            autonomy="autonomous-paper",
            usdc_sizing=True,
            sol_price_usdc=Decimal("100"),
            session_kill_path=kills,
            get_reserves=lambda _mint: (42_000_000_000, 764_000_000_000_000),
        )
        decision = engine.check(_buy(clock, ids, MINT_B, fee=True), seat="bot-04-sniper")
        assert decision.passed is True
        assert decision.capped is True
        assert decision.size_lamports == 10_000_000
    finally:
        store.close()


def test_resolved_fee_program_creator_is_capped_without_the_unresolved_flag(
    tmp_path: Path,
) -> None:
    """The 1 USDC cap applies when the launcher resolved. The flag is the creator."""
    clock = FixtureClock(start=START)
    store = _store(tmp_path)
    kills = tmp_path / "kills.jsonl"
    kills.write_text("", encoding="utf-8")
    ids = IdFactory(clock, random.Random(5))
    try:
        engine = RiskEngine(
            store=store,
            budget=RiskBudget(),
            ids=IdFactory(clock, random.Random(1)),
            clock=clock,
            autonomy="autonomous-paper",
            usdc_sizing=True,
            sol_price_usdc=Decimal("100"),
            session_kill_path=kills,
            get_reserves=lambda _mint: (42_000_000_000, 764_000_000_000_000),
        )
        decision = engine.check(
            _buy(clock, ids, MINT_B, creator=True, size_lamports=20_000_000),
            seat="bot-04-sniper",
        )
        assert decision.passed is True
        assert decision.capped is True
        assert decision.size_lamports == 10_000_000
    finally:
        store.close()


def test_paper_usdc_cap_is_two_usdc_not_two_percent_of_sol_equity(tmp_path: Path) -> None:
    """2 percent of 10 SOL is 0.2 SOL. The paper cap is 2 percent of 100 USDC."""
    clock = FixtureClock(start=START)
    store = _store(tmp_path)
    kills = tmp_path / "kills.jsonl"
    kills.write_text("", encoding="utf-8")
    ids = IdFactory(clock, random.Random(6))
    try:
        engine = RiskEngine(
            store=store,
            budget=RiskBudget(),
            ids=IdFactory(clock, random.Random(1)),
            clock=clock,
            autonomy="autonomous-paper",
            usdc_sizing=True,
            sol_price_usdc=Decimal("100"),
            session_kill_path=kills,
            get_reserves=lambda _mint: (42_000_000_000, 764_000_000_000_000),
        )
        # 0.1 SOL is 10 USDC at this price, under the 0.2 SOL equity cap and over 2 USDC.
        decision = engine.check(
            _buy(clock, ids, MINT_B, size_lamports=100_000_000),
            seat="bot-04-sniper",
        )
        assert decision.passed is True
        assert decision.capped is True
        assert decision.size_lamports == 20_000_000
    finally:
        store.close()
