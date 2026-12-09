"""Fail-closed paper gates: derived fee flags, terminal KILL, ticket hash.

Temp ledgers and temp kill files only. HYPERLIQUID_PRIVATE_KEY is unset.
"""

from __future__ import annotations

import asyncio
import os
from decimal import Decimal
from pathlib import Path

import pytest

from pumpgrok.core.approvals import sha256_text
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.gateway import (
    ApprovalError,
    draft_ticket,
    human_message_ref,
    new_approval_id,
    place_sniper_buy,
    record_ticket_approval,
)
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.risk.limits import EngineLimits
from pumpgrok.risk.safety_reports import (
    SAFETY_REPORT_STALE_S,
    SafetyReport,
    record_safety_report,
    report_problem,
)
from pumpgrok.risk.verdicts import VerdictError, parse_verdict_line, record_risk_verdict

os.environ.pop("HYPERLIQUID_PRIVATE_KEY", None)

MINT = "8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump"
MINT_B = "7KUy5nbNhwfxJKMLZFJG9rKAkDR9T8M9UQTQHdAmpump"
TICKET = "SOL-20261204-002"
TICKET_B = "SOL-20261204-003"
START = 1_769_900_000.0
SEED = 7


def _store(tmp: Path) -> LedgerStore:
    return LedgerStore(str(tmp / "ledger.sqlite"))


def _kill(tmp: Path) -> Path:
    path = tmp / "kills.jsonl"
    path.write_text("", encoding="utf-8")
    return path


def _report(
    store: LedgerStore,
    clock: FixtureClock,
    mint: str = MINT,
    *,
    creator: bool = False,
    unresolved: bool = False,
    owner: str = "system",
    at: str = "",
) -> None:
    record_safety_report(
        store,
        mint=mint,
        at=at or clock.utc_iso(),
        fee_program_creator=creator,
        fee_program_unresolved=unresolved,
        creator_owner=owner,
        budget=RiskBudget(),
    )


def _verdict(
    store: LedgerStore,
    clock: FixtureClock,
    mint: str = MINT,
    *,
    verdict: str = "CLEAR",
    flags: frozenset[str] = frozenset(),
    at: str = "",
) -> str:
    return record_risk_verdict(
        store,
        mint=mint,
        verdict=verdict,  # type: ignore[arg-type]
        flags=flags,
        at=at or clock.utc_iso(),
        expires=format_ts_utc(clock.now() + 86_400),
        seat="bot-02-risk",
        budget=RiskBudget(),
    )


def test_stale_window_matches_the_engine_blind_window() -> None:
    assert EngineLimits().blind_max_s == SAFETY_REPORT_STALE_S


def test_clear_requires_a_fresh_report_and_keeps_report_flags(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    try:
        with pytest.raises(VerdictError) as missing:
            _verdict(store, clock)
        assert missing.value.reason == "safety_report_missing"
        _report(store, clock, creator=True, owner="fees", at=format_ts_utc(START - 301))
        with pytest.raises(VerdictError) as stale:
            _verdict(store, clock)
        assert stale.value.reason == "safety_report_stale"
        _report(store, clock, creator=True, unresolved=True, owner="fees")
        parsed = parse_verdict_line(
            _verdict(store, clock, verdict="CONDITIONAL", flags=frozenset())
        )
        assert parsed is not None
        assert parsed.fee_program_creator is True
        assert parsed.fee_program_unresolved is True
    finally:
        store.close()


def test_manual_flags_can_add_a_restriction_and_cannot_drop_one(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    try:
        _report(store, clock, creator=False, owner="system")
        added = parse_verdict_line(
            _verdict(store, clock, verdict="CONDITIONAL", flags=frozenset({"fee_program_creator"}))
        )
        assert added is not None and added.fee_program_creator is True
        store.close()
        store = _store(tmp_path / "keep")
        _report(store, clock, creator=True, owner="fees")
        kept = parse_verdict_line(_verdict(store, clock, verdict="CONDITIONAL", flags=frozenset()))
        assert kept is not None and kept.fee_program_creator is True
    finally:
        store.close()


def test_owner_check_caps_a_verdict_that_omitted_the_flag(tmp_path: Path) -> None:
    """A verdict recorded with flags=none cannot buy 2 USDC when the creator is fees."""
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, creator=False, owner="system")
        _verdict(store, clock, flags=frozenset())
        with pytest.raises(ApprovalError) as capped:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="2",
                unit="USDC",
                slippage_bps=500,
                ts_utc=clock.utc_iso(),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="fees",
            )
        assert capped.value.reason == "size_cap"
        phrase = draft_ticket(
            store,
            ticket_id=TICKET,
            mint=MINT,
            size_text="1",
            unit="USDC",
            slippage_bps=500,
            ts_utc=clock.utc_iso(),
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="fees",
        )
        assert phrase.endswith("1 USDC 500bps")
        notes = store.read(types=["JournalNote"], limit=None)
        ticket = str(notes[-1]["payload"]["text"])  # type: ignore[index]
        assert "fee_program_creator" in ticket
    finally:
        store.close()


def test_kill_is_terminal_for_the_mint(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _verdict(store, clock, verdict="KILL")
        _report(store, clock, owner="system")
        with pytest.raises(VerdictError) as later:
            _verdict(store, clock, verdict="CONDITIONAL", at=format_ts_utc(START + 1))
        assert later.value.reason == "verdict_kill"
        store.append(
            ts_utc=format_ts_utc(START + 2),
            source="paper",
            correlation_id="desk",
            idempotency_key="forged-conditional",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "bot-02-risk",
                "note_kind": "verdict",
                "text": (
                    f"RISK verdict=CONDITIONAL mint={MINT} "
                    f"at={format_ts_utc(START + 2)} "
                    f"expires={format_ts_utc(START + 86_400)} flags=none"
                ),
                "refs": [MINT],
            },
        )
        with pytest.raises(ApprovalError) as refused:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="1",
                unit="USDC",
                slippage_bps=500,
                ts_utc=format_ts_utc(START + 3),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="system",
            )
        assert refused.value.reason == "verdict_kill"
    finally:
        store.close()


def test_one_fee_program_approval_blocks_the_next_draft_and_approve(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, creator=True, owner="fees")
        _verdict(store, clock, verdict="CONDITIONAL", flags=frozenset())
        _report(store, clock, MINT_B, creator=True, owner="fees", at=format_ts_utc(START + 1))
        _verdict(store, clock, MINT_B, verdict="CONDITIONAL", at=format_ts_utc(START + 1))
        phrase_a = draft_ticket(
            store,
            ticket_id=TICKET,
            mint=MINT,
            size_text="1",
            unit="USDC",
            slippage_bps=500,
            ts_utc=format_ts_utc(START + 2),
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="fees",
        )
        phrase_b = draft_ticket(
            store,
            ticket_id=TICKET_B,
            mint=MINT_B,
            size_text="1",
            unit="USDC",
            slippage_bps=500,
            ts_utc=format_ts_utc(START + 3),
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="fees",
        )

        async def _rate() -> tuple[Decimal, str]:
            return Decimal("100"), "fixture"

        asyncio.run(
            record_ticket_approval(
                store,
                ticket_id=TICKET,
                phrase=phrase_a,
                by="human",
                seat="chief",
                clock=clock,
                budget=RiskBudget(),
                approval_id=new_approval_id(clock, SEED),
                price_reader=_rate,
                max_slippage_bps=500,
                human_msg_ref="operator-msg-1",
                session_kill_path=kill,
                creator_owner="fees",
            )
        )
        with pytest.raises(ApprovalError) as approved:
            asyncio.run(
                record_ticket_approval(
                    store,
                    ticket_id=TICKET_B,
                    phrase=phrase_b,
                    by="human",
                    seat="chief",
                    clock=clock,
                    budget=RiskBudget(),
                    approval_id=new_approval_id(clock, SEED + 1),
                    price_reader=_rate,
                    max_slippage_bps=500,
                    human_msg_ref="operator-msg-2",
                    session_kill_path=kill,
                    creator_owner="fees",
                )
            )
        assert approved.value.reason == "max_open_positions"
    finally:
        store.close()


async def test_place_refuses_a_ticket_changed_after_approval(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, owner="system")
        _verdict(store, clock)
        phrase = draft_ticket(
            store,
            ticket_id=TICKET,
            mint=MINT,
            size_text="2",
            unit="USDC",
            slippage_bps=500,
            ts_utc=clock.utc_iso(),
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="system",
        )

        async def _rate() -> tuple[Decimal, str]:
            return Decimal("100"), "fixture"

        record = await record_ticket_approval(
            store,
            ticket_id=TICKET,
            phrase=phrase,
            by="human",
            seat="chief",
            clock=clock,
            budget=RiskBudget(),
            approval_id=new_approval_id(clock, SEED),
            price_reader=_rate,
            max_slippage_bps=500,
            human_msg_ref="operator-msg-1",
            session_kill_path=kill,
            creator_owner="system",
        )
        notes = [
            row
            for row in store.read(types=["JournalNote"], limit=None)
            if row["payload"].get("note_kind") == "ticket"  # type: ignore[union-attr]
        ]
        text = str(notes[-1]["payload"]["text"])  # type: ignore[index]
        assert sha256_text(text) == record.ticket_hash  # type: ignore[attr-defined]
        store.append(
            ts_utc=format_ts_utc(START + 1),
            source="paper",
            correlation_id="desk",
            idempotency_key="ticket-tamper",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "desk",
                "note_kind": "ticket",
                "text": text.replace("2 USDC", "1 USDC"),
                "refs": [TICKET],
            },
        )

        class _Curve:
            async def curve(self, _mint: str) -> None:
                return None

        with pytest.raises(ApprovalError) as mismatch:
            await place_sniper_buy(
                store,
                ticket_id=TICKET,
                approval_id=record.id,  # type: ignore[attr-defined]
                seat="sniper",
                clock=clock,
                budget=RiskBudget(),
                limits=EngineLimits(),
                price_source=_Curve(),  # type: ignore[arg-type]
                session_kill_path=kill,
                seed=SEED,
                creator_owner="system",
                env={},
                killswitch_path=tmp_path / "no-killswitch",
            )
        assert mismatch.value.reason == "ticket_hash"
    finally:
        store.close()


@pytest.mark.parametrize(
    "ref",
    [
        "sniper",
        "chief",
        "scout",
        "risk",
        "whale",
        "rug",
        "exit",
        "shill",
        "signal",
        "journal",
        "bot-04-sniper",
        "bot-02-risk",
        "human",
        "msg",
        "abcdefgh",
    ],
)
def test_human_message_ref_rejects_seat_names_and_trivial_tokens(ref: str) -> None:
    with pytest.raises(ApprovalError) as exc:
        human_message_ref(ref)
    assert exc.value.reason == "human_ref"


def test_human_message_ref_accepts_a_specific_message() -> None:
    assert human_message_ref("operator-msg-1") == "operator-msg-1"


def test_fee_program_clear_is_refused(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    try:
        _report(store, clock, creator=True, owner="fees")
        with pytest.raises(VerdictError) as refused:
            _verdict(store, clock, verdict="CLEAR")
        assert refused.value.reason == "fee_program_clear"
        line = _verdict(store, clock, verdict="CONDITIONAL")
        parsed = parse_verdict_line(line)
        assert parsed is not None and parsed.verdict == "CONDITIONAL"
        assert parsed.fee_program_creator is True
    finally:
        store.close()


def test_other_creator_owner_is_refused_at_create_approve_and_place(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, owner="system")
        _verdict(store, clock)
        with pytest.raises(ApprovalError) as drafted:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="1",
                unit="USDC",
                slippage_bps=500,
                ts_utc=clock.utc_iso(),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="other",
            )
        assert drafted.value.reason == "creator_owner"
        phrase = draft_ticket(
            store,
            ticket_id=TICKET,
            mint=MINT,
            size_text="1",
            unit="USDC",
            slippage_bps=500,
            ts_utc=clock.utc_iso(),
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="system",
        )

        async def _rate() -> tuple[Decimal, str]:
            return Decimal("100"), "fixture"

        with pytest.raises(ApprovalError) as approved:
            asyncio.run(
                record_ticket_approval(
                    store,
                    ticket_id=TICKET,
                    phrase=phrase,
                    by="human",
                    seat="chief",
                    clock=clock,
                    budget=RiskBudget(),
                    approval_id=new_approval_id(clock, SEED),
                    price_reader=_rate,
                    max_slippage_bps=500,
                    human_msg_ref="operator-msg-1",
                    session_kill_path=kill,
                    creator_owner="other",
                )
            )
        assert approved.value.reason == "creator_owner"
        record = asyncio.run(
            record_ticket_approval(
                store,
                ticket_id=TICKET,
                phrase=phrase,
                by="human",
                seat="chief",
                clock=clock,
                budget=RiskBudget(),
                approval_id=new_approval_id(clock, SEED),
                price_reader=_rate,
                max_slippage_bps=500,
                human_msg_ref="operator-msg-1",
                session_kill_path=kill,
                creator_owner="system",
            )
        )

        class _Curve:
            async def curve(self, _mint: str) -> None:
                return None

        with pytest.raises(ApprovalError) as placed:
            asyncio.run(
                place_sniper_buy(
                    store,
                    ticket_id=TICKET,
                    approval_id=record.id,
                    seat="sniper",
                    clock=clock,
                    budget=RiskBudget(),
                    limits=EngineLimits(),
                    price_source=_Curve(),  # type: ignore[arg-type]
                    session_kill_path=kill,
                    seed=SEED,
                    creator_owner="other",
                )
            )
        assert placed.value.reason == "creator_owner"
    finally:
        store.close()


def test_unreadable_owner_and_a_bad_report_refuse(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, owner="system")
        _verdict(store, clock)
        with pytest.raises(ApprovalError) as unread:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="1",
                unit="USDC",
                slippage_bps=500,
                ts_utc=clock.utc_iso(),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="unreadable",
            )
        assert unread.value.reason == "creator_unreadable"
        with pytest.raises(ValueError):
            record_safety_report(
                store,
                mint=MINT,
                at=clock.utc_iso(),
                fee_program_creator=False,
                fee_program_unresolved=False,
                creator_owner="nope",
                budget=RiskBudget(),
            )
        with pytest.raises(ValueError):
            record_safety_report(
                store,
                mint=MINT,
                at=clock.utc_iso(),
                fee_program_creator=False,
                fee_program_unresolved=False,
                creator_owner="system",
                budget=RiskBudget(),
                mode="live",
            )
        stale = SafetyReport(MINT, "not-a-time", False, False, "system")
        assert (
            report_problem(stale, MINT, clock.now(), SAFETY_REPORT_STALE_S) == "safety_report_stale"
        )
        unread_owner = SafetyReport(MINT, clock.utc_iso(), False, False, "unreadable")
        assert report_problem(unread_owner, MINT, clock.now(), SAFETY_REPORT_STALE_S) == (
            "safety_report_missing"
        )
    finally:
        store.close()


def test_open_fee_position_blocks_the_next_draft(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, creator=True, owner="fees")
        _verdict(store, clock, verdict="CONDITIONAL")
        ts = clock.utc_iso()
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key="open-fee",
            type="PositionOpened",
            payload={
                "source": "paper",
                "mint": MINT_B,
                "price_entry": "0.00001",
                "token_units": 10,
                "cost_basis_lamports": 10,
                "opened_ts_utc": ts,
                "symbol": "FEE",
                "creator": "Creator1111111111111111111111111111111111",
                "ticket_id": TICKET_B,
                "score": "0.5",
            },
        )
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key="fee-note",
            type="JournalNote",
            payload={
                "source": "paper",
                "seat": "bot-02-risk",
                "note_kind": "note",
                "text": f"creator = fee program mint={MINT_B}",
                "refs": [MINT_B],
            },
        )
        with pytest.raises(ApprovalError) as blocked:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="1",
                unit="USDC",
                slippage_bps=500,
                ts_utc=ts,
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="fees",
            )
        assert blocked.value.reason == "max_open_positions"
    finally:
        store.close()


def test_expired_or_placed_fee_approval_does_not_block_a_new_draft(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _store(tmp_path)
    kill = _kill(tmp_path)
    try:
        _report(store, clock, creator=True, owner="fees")
        _verdict(store, clock, verdict="CONDITIONAL")
        ts = clock.utc_iso()
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key="old-approval",
            type="ApprovalRecorded",
            payload={
                "source": "paper",
                "id": "apr-" + "1" * 26,
                "kind": "human_buy",
                "approved_by": "human:human",
                "at": ts,
                "ticket_id": "SOL-20261204-009",
                "mint": MINT_B,
                "size_lamports": 1,
                "token_units": 0,
                "expires_at": format_ts_utc(START - 10),
                "fee_program_creator": True,
            },
        )
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key="placed-buy",
            type="OrderPlaced",
            payload={
                "source": "paper",
                "order_id": "ord",
                "decision_id": "dec",
                "ticket_id": "SOL-20261204-008",
                "side": "buy",
                "mint": MINT_B,
                "slippage_bps": 50,
            },
        )
        phrase = draft_ticket(
            store,
            ticket_id=TICKET,
            mint=MINT,
            size_text="1",
            unit="USDC",
            slippage_bps=500,
            ts_utc=ts,
            budget=RiskBudget(),
            session_kill_path=kill,
            creator_owner="fees",
        )
        assert phrase.endswith("1 USDC 500bps")
        store.append(
            ts_utc=ts,
            source="paper",
            correlation_id="desk",
            idempotency_key="bad-expiry-approval",
            type="ApprovalRecorded",
            payload={
                "source": "paper",
                "id": "apr-" + "2" * 26,
                "kind": "human_buy",
                "approved_by": "human:human",
                "at": ts,
                "ticket_id": "SOL-20261204-007",
                "mint": MINT_B,
                "size_lamports": 1,
                "token_units": 0,
                "expires_at": "not-a-timestamp",
                "fee_program_unresolved": True,
            },
        )
        with pytest.raises(ApprovalError) as waiting:
            draft_ticket(
                store,
                ticket_id=TICKET_B,
                mint=MINT,
                size_text="1",
                unit="USDC",
                slippage_bps=500,
                ts_utc=ts,
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="system",
            )
        assert waiting.value.reason == "max_open_positions"
    finally:
        store.close()
