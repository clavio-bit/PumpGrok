"""Paper grant: CHIEF records a human phrase, SNIPER places one buy.

These tests use a temp ledger and an explicit session-kill file. They do not
open the operator ledger or the default kill registry.
"""

from __future__ import annotations

import json
import tomllib
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from pumpgrok.cli import main
from pumpgrok.core.approvals import parse_human_phrase, parse_trade_phrase, sha256_text
from pumpgrok.core.risk_budget import RiskBudget
from pumpgrok.core.units import sol_to_lamports
from pumpgrok.execution.paper_adapter.models import CurveSnapshot
from pumpgrok.gateway import (
    ApprovalError,
    draft_ticket,
    new_approval_id,
    place_sniper_buy,
    record_ticket_approval,
)
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import FixtureClock, format_ts_utc
from pumpgrok.risk.limits import EngineLimits
from pumpgrok.risk.safety_reports import record_safety_report
from pumpgrok.risk.verdicts import FLAG_CREATOR, FLAG_UNRESOLVED, record_risk_verdict

START = 1_769_900_000.0
SEED = 7
TICKET = "SOL-20261204-002"
MINT = "8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump"
PHRASE = f"approve {TICKET} {MINT} 2 USDC 500bps"
SOL_PHRASE = f"approve {TICKET} {MINT} 0.02 SOL 500bps"
S0 = 42_000_000_000
T0 = 766_428_571_428_571
ROOT = Path(__file__).resolve().parents[1]


class _Hold:
    def __init__(self, snap: CurveSnapshot) -> None:
        self._snap = snap

    async def curve(self, mint: str) -> CurveSnapshot:
        return self._snap


def _snap() -> CurveSnapshot:
    return CurveSnapshot(mint=MINT, s_lamports=S0, t_units=T0, source="fixture")


def _kill(tmp: Path, text: str = "") -> Path:
    path = tmp / "session_kills.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _open(tmp: Path) -> LedgerStore:
    return LedgerStore(str(tmp / "ledger.sqlite"))


def _rows(store: LedgerStore, kind: str) -> list[dict[str, object]]:
    return [row for row in store.read(limit=None) if row["type"] == kind]


def _kill_for(store: LedgerStore) -> Path:
    """Empty registry beside the temp ledger. Never the operator file."""
    path = store.path.parent / "session_kills.jsonl"
    if not path.exists():
        path.write_text("", encoding="utf-8")
    return path


def _seed(
    store: LedgerStore,
    clock: FixtureClock,
    *,
    mint: str = MINT,
    verdict: str = "CLEAR",
    flags: frozenset[str] = frozenset(),
    ttl_s: float = 86_400.0,
) -> None:
    at = clock.utc_iso()
    if verdict != "KILL":
        record_safety_report(
            store,
            mint=mint,
            at=at,
            fee_program_creator=FLAG_CREATOR in flags or FLAG_UNRESOLVED in flags,
            fee_program_unresolved=FLAG_UNRESOLVED in flags,
            creator_owner="fees" if FLAG_CREATOR in flags or FLAG_UNRESOLVED in flags else "system",
            budget=RiskBudget(),
        )
    record_risk_verdict(
        store,
        mint=mint,
        verdict=verdict,  # type: ignore[arg-type]
        flags=flags,
        at=at,
        expires=format_ts_utc(clock.now() + ttl_s),
        seat="bot-02-risk",
        budget=RiskBudget(),
    )


def _draft(
    store: LedgerStore,
    clock: FixtureClock,
    phrase: str = PHRASE,
    expires: str = "",
    *,
    flags: frozenset[str] = frozenset(),
    sol_price: Decimal | None = None,
    size: str | None = None,
    unit: str | None = None,
    slippage: int = 500,
) -> None:
    chosen_size, chosen_unit = "2", "USDC"
    if phrase == SOL_PHRASE:
        chosen_size, chosen_unit = "0.02", "SOL"
    if size is not None:
        chosen_size = size
    if unit is not None:
        chosen_unit = unit
    _seed(store, clock, flags=flags)
    price = sol_price
    if chosen_unit == "SOL" and price is None:
        price = Decimal("100")
    draft_ticket(
        store,
        ticket_id=TICKET,
        mint=MINT,
        size_text=chosen_size,
        unit=chosen_unit,
        slippage_bps=slippage,
        ts_utc=clock.utc_iso(),
        budget=RiskBudget(),
        session_kill_path=_kill_for(store),
        sol_price_usdc=price,
        expires_at=expires,
        creator_owner="system",
    )


async def _rate() -> tuple[Decimal, str]:
    return Decimal("100"), "fixture"


async def _approve(
    store: LedgerStore,
    clock: FixtureClock,
    phrase: str = PHRASE,
    *,
    cap: int = 500,
    reader: object | None = _rate,
    by: str = "human",
    seat: str = "chief",
    mode: str = "paper",
    human_msg_ref: str = "operator-msg-1",
) -> object:
    return await record_ticket_approval(
        store,
        ticket_id=TICKET,
        phrase=phrase,
        by=by,
        seat=seat,
        clock=clock,
        budget=RiskBudget(),
        approval_id=new_approval_id(clock, SEED),
        price_reader=reader,  # type: ignore[arg-type]
        max_slippage_bps=cap,
        human_msg_ref=human_msg_ref,
        session_kill_path=_kill_for(store),
        creator_owner="system",
        mode=mode,
    )


async def _place(
    store: LedgerStore,
    clock: FixtureClock,
    approval_id: str,
    kill: Path,
    *,
    seat: str = "sniper",
    cap: int = 500,
    mode: str = "paper",
) -> dict[str, object]:
    return await place_sniper_buy(
        store,
        ticket_id=TICKET,
        approval_id=approval_id,
        seat=seat,
        clock=clock,
        budget=RiskBudget(),
        limits=EngineLimits(max_slippage_bps=cap),
        price_source=_Hold(_snap()),
        session_kill_path=kill,
        seed=SEED,
        creator_owner="system",
        mode=mode,
        env={},
        killswitch_path=kill.parent / "no-killswitch",
    )


def test_slippage_cap_is_paper_overlay_500() -> None:
    """500 bps is the engine default and the paper overlay. 300 is blind_max_s."""
    overlay = tomllib.loads(
        (ROOT / "src/pumpgrok/config/overlays/paper.toml").read_text(encoding="utf-8")
    )
    assert EngineLimits().max_slippage_bps == 500
    assert overlay["limits"]["max_slippage_bps"] == 500
    assert EngineLimits().blind_max_s == 300.0


def test_six_token_phrase_parses_and_five_token_parser_stays_strict() -> None:
    parsed = parse_trade_phrase(PHRASE)
    assert (parsed.ticket_id, parsed.mint, parsed.size_text, parsed.unit, parsed.slippage_bps) == (
        TICKET,
        MINT,
        "2",
        "USDC",
        500,
    )
    with pytest.raises(ValueError):
        parse_human_phrase(
            PHRASE,
            kind="human_buy",
            by="human:human",
            approval_id="apr-" + "1" * 26,
            at=datetime.now(UTC),
        )


async def test_happy_path_records_rate_and_one_fill(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        _draft(store, clock)
        record = await _approve(store, clock)
        assert record.raw_message == PHRASE  # type: ignore[attr-defined]
        assert record.phrase_hash == sha256_text(PHRASE)  # type: ignore[attr-defined]
        assert record.human_msg_ref == "operator-msg-1"  # type: ignore[attr-defined]
        assert record.approved_by == "human:human"  # type: ignore[attr-defined]
        assert record.size_lamports == sol_to_lamports(Decimal("2") / Decimal("100"))  # type: ignore[attr-defined]
        assert record.usdc_per_sol_rate == "100"  # type: ignore[attr-defined]
        assert record.rate_source == "fixture"  # type: ignore[attr-defined]
        notes = _rows(store, "JournalNote")
        assert any("rate 100 source fixture" in str(row["payload"]) for row in notes)  # type: ignore[operator]
        outcome = await _place(store, clock, record.id, _kill(tmp_path))  # type: ignore[attr-defined]
        assert outcome["status"] == "filled"
        assert outcome["size_lamports"] == record.size_lamports  # type: ignore[attr-defined]
        fills = _rows(store, "FillRecorded")
        assert len(fills) == 1
        orders = _rows(store, "OrderPlaced")
        assert len(orders) == 1
        assert orders[0]["payload"]["size_lamports"] == record.size_lamports  # type: ignore[index]
        assert orders[0]["payload"]["slippage_bps"] == 500  # type: ignore[index]
    finally:
        store.close()


async def test_sol_phrase_keeps_phrase_lamports_and_checks_the_usdc_cap(tmp_path: Path) -> None:
    """0.02 SOL stays 0.02 SOL. The rate is read only to prove the 2 USDC cap."""
    clock = FixtureClock(START)
    store = _open(tmp_path)

    async def _fifty() -> tuple[Decimal, str]:
        return Decimal("50"), "fixture"

    try:
        _draft(store, clock, SOL_PHRASE, sol_price=Decimal("50"))
        record = await _approve(store, clock, SOL_PHRASE, reader=_fifty)
        assert record.size_lamports == sol_to_lamports(Decimal("0.02"))  # type: ignore[attr-defined]
        assert record.usdc_per_sol_rate == "50"  # type: ignore[attr-defined]
        assert record.size_lamports != sol_to_lamports(Decimal("0.02") / Decimal("50"))  # type: ignore[attr-defined]
    finally:
        store.close()


@pytest.mark.parametrize(
    ("phrase", "token"),
    [
        (f"approve SOL-20261204-003 {MINT} 2 USDC 500bps", "ticket"),
        (f"approve {TICKET} {'A' * 32} 2 USDC 500bps", "mint"),
        (f"approve {TICKET} {MINT} 3 USDC 500bps", "size"),
        (f"approve {TICKET} {MINT} 2 SOL 500bps", "unit"),
        (f"approve {TICKET} {MINT} 2 USDC 400bps", "slippage"),
    ],
)
async def test_phrase_mismatch_on_each_field(tmp_path: Path, phrase: str, token: str) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        _draft(store, clock)
        with pytest.raises(ApprovalError) as exc:
            await _approve(store, clock, phrase)
        assert exc.value.reason == "phrase_mismatch"
        assert token in exc.value.detail
        assert _rows(store, "ApprovalRecorded") == []
    finally:
        store.close()


async def test_price_read_failure_writes_no_approval(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)

    async def _none() -> None:
        return None

    try:
        _draft(store, clock)
        with pytest.raises(ApprovalError) as exc:
            await _approve(store, clock, reader=_none)
        assert exc.value.reason == "price_unread"
        assert _rows(store, "ApprovalRecorded") == []
    finally:
        store.close()


async def test_unknown_ticket_and_expired_window_and_reuse(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        with pytest.raises(ApprovalError) as missing:
            await _approve(store, clock)
        assert missing.value.reason == "unknown_ticket"
        past = FixtureClock(START - 10).utc_iso()
        _draft(store, clock, expires=past)
        with pytest.raises(ApprovalError) as expired:
            await _approve(store, clock)
        assert expired.value.reason == "verdict_expired"
        store.close()
        store = _open(tmp_path / "fresh")
        clock = FixtureClock(START)
        _draft(store, clock)
        await _approve(store, clock)
        with pytest.raises(ApprovalError) as again:
            await _approve(store, clock)
        assert again.value.reason == "approval_used"
        assert len(_rows(store, "ApprovalRecorded")) == 1
    finally:
        store.close()


async def test_expired_approval_and_second_place_and_reused_id(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    deadline = FixtureClock(START + 5).utc_iso()
    try:
        _draft(store, clock, expires=deadline)
        record = await _approve(store, clock)
        clock.advance_to(START + 6)
        with pytest.raises(ApprovalError) as expired:
            await _place(store, clock, record.id, _kill(tmp_path))  # type: ignore[attr-defined]
        assert expired.value.reason == "approval_expired"
        assert _rows(store, "FillRecorded") == []
        store.close()
        clock = FixtureClock(START)
        store = _open(tmp_path / "fill")
        _draft(store, clock)
        record = await _approve(store, clock)
        kill = _kill(tmp_path / "fill")
        await _place(store, clock, record.id, kill)  # type: ignore[attr-defined]
        with pytest.raises(ApprovalError) as second:
            await _place(store, clock, record.id, kill)  # type: ignore[attr-defined]
        assert second.value.reason == "ticket_already_placed"
        assert len(_rows(store, "FillRecorded")) == 1
        payload = _rows(store, "ApprovalRecorded")[-1]["payload"]
        assert isinstance(payload, dict)
        consumed = dict(payload)
        consumed["consumed"] = True
        store.append(
            ts_utc=clock.utc_iso(),
            source="paper",
            correlation_id="desk",
            idempotency_key=f"approval-consumed|{record.id}",  # type: ignore[attr-defined]
            type="ApprovalRecorded",
            payload=consumed,
        )
        # The buy is already placed, so the ticket check wins over the consumed flag.
        with pytest.raises(ApprovalError):
            await _place(store, clock, record.id, kill)  # type: ignore[attr-defined]
    finally:
        store.close()


async def test_reused_approval_without_a_fill_is_refused(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        _draft(store, clock)
        record = await _approve(store, clock)
        payload = dict(_rows(store, "ApprovalRecorded")[-1]["payload"])  # type: ignore[arg-type]
        payload["consumed"] = True
        store.append(
            ts_utc=clock.utc_iso(),
            source="paper",
            correlation_id="desk",
            idempotency_key="approval-consumed|only",
            type="ApprovalRecorded",
            payload=payload,
        )
        with pytest.raises(ApprovalError) as exc:
            await _place(store, clock, record.id, _kill(tmp_path))  # type: ignore[attr-defined]
        assert exc.value.reason == "approval_used"
        assert _rows(store, "FillRecorded") == []
    finally:
        store.close()


async def test_non_sniper_engine_fail_live_and_slippage(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        _draft(store, clock)
        record = await _approve(store, clock)
        kill = _kill(tmp_path)
        with pytest.raises(ApprovalError) as seat:
            await _place(store, clock, record.id, kill, seat="exit")  # type: ignore[attr-defined]
        assert seat.value.reason == "seat_refused"
        killed = _kill(tmp_path / "killed", json.dumps({"mint": MINT, "reason": "test"}) + "\n")
        with pytest.raises(ApprovalError) as engine:
            await _place(store, clock, record.id, killed)  # type: ignore[attr-defined]
        assert engine.value.reason == "breaker_open"
        assert _rows(store, "FillRecorded") == []
        with pytest.raises(ApprovalError) as live:
            await _place(store, clock, record.id, kill, mode="live")  # type: ignore[attr-defined]
        assert live.value.reason == "live_refused"
        with pytest.raises(ApprovalError) as capped:
            await _place(store, clock, record.id, kill, cap=400)  # type: ignore[attr-defined]
        assert capped.value.reason == "slippage_cap"
        assert _rows(store, "FillRecorded") == []
    finally:
        store.close()


async def test_approve_refuses_live_seat_and_over_cap(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    try:
        with pytest.raises(ApprovalError) as live:
            await _approve(store, clock, mode="live")
        assert live.value.reason == "live_refused"
        _draft(store, clock)
        with pytest.raises(ApprovalError) as seat:
            await _approve(store, clock, seat="sniper")
        assert seat.value.reason == "seat_refused"
        with pytest.raises(ApprovalError) as signer:
            await _approve(store, clock, by="bot-04-sniper")
        assert signer.value.reason == "not_human"
        wide = f"approve {TICKET} {MINT} 2 USDC 600bps"
        with pytest.raises(ApprovalError) as named:
            await _approve(store, clock, by="human:alice")
        assert named.value.reason == "not_human"
        store.close()
        store = _open(tmp_path / "wide")
        _draft(store, clock, wide, slippage=600)
        with pytest.raises(ApprovalError) as cap:
            await _approve(store, clock, wide, cap=500)
        assert cap.value.reason == "slippage_cap"
        assert _rows(store, "ApprovalRecorded") == []
    finally:
        store.close()


async def test_two_runs_record_the_same_lamports_and_fill(tmp_path: Path) -> None:
    async def _once(path: Path) -> tuple[int, str, int]:
        clock = FixtureClock(START)
        store = _open(path)
        try:
            _draft(store, clock)
            record = await _approve(store, clock)
            outcome = await _place(store, clock, record.id, _kill(path))  # type: ignore[attr-defined]
            return (
                int(record.size_lamports),  # type: ignore[attr-defined]
                str(record.id),  # type: ignore[attr-defined]
                int(outcome["size_lamports"]),  # type: ignore[arg-type]
            )
        finally:
            store.close()

    assert await _once(tmp_path / "a") == await _once(tmp_path / "b")


def test_cli_live_and_non_sniper_do_not_open_a_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    assert (
        main(
            [
                "ticket",
                "approve",
                "--mode",
                "live",
                "--ticket",
                TICKET,
                "--phrase",
                PHRASE,
                "--by",
                "human",
                "--human-msg-ref",
                "operator-msg-1",
            ]
        )
        == 3
    )
    assert "live_refused" in capsys.readouterr().out
    assert (
        main(
            [
                "exec",
                "place",
                "--mode",
                "paper",
                "--ticket",
                TICKET,
                "--approval-id",
                "apr-" + "1" * 26,
                "--seat",
                "exit",
            ]
        )
        == 1
    )
    captured = capsys.readouterr().out
    assert "seat_refused" in captured
    assert not (tmp_path / "var").exists()


def test_create_refuses_a_missing_or_killed_verdict_and_an_oversized_ticket(tmp_path: Path) -> None:
    clock = FixtureClock(START)
    store = _open(tmp_path)
    kill = _kill_for(store)
    try:
        with pytest.raises(ApprovalError) as missing:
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
                creator_owner="system",
            )
        assert missing.value.reason == "verdict_missing"
        _seed(store, clock, verdict="KILL")
        with pytest.raises(ApprovalError) as killed:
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
                creator_owner="system",
            )
        assert killed.value.reason == "verdict_kill"
        store.close()
        store = _open(tmp_path / "cap")
        kill = _kill_for(store)
        _seed(store, clock)
        with pytest.raises(ApprovalError) as sized:
            draft_ticket(
                store,
                ticket_id=TICKET,
                mint=MINT,
                size_text="3",
                unit="USDC",
                slippage_bps=500,
                ts_utc=clock.utc_iso(),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="system",
            )
        assert sized.value.reason == "size_cap"
        _seed(store, clock, verdict="CONDITIONAL", flags=frozenset({FLAG_CREATOR}))
        with pytest.raises(ApprovalError) as fee:
            draft_ticket(
                store,
                ticket_id="SOL-20261204-003",
                mint=MINT,
                size_text="2",
                unit="USDC",
                slippage_bps=500,
                ts_utc=format_ts_utc(clock.now() + 1),
                budget=RiskBudget(),
                session_kill_path=kill,
                creator_owner="system",
            )
        assert fee.value.reason == "size_cap"
    finally:
        store.close()
