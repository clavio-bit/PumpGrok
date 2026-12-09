"""CHIEF records a human approval. SNIPER places one paper buy. Live is refused."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from decimal import Decimal
from pathlib import Path

from pumpgrok.cli.codes import EXIT_LIVE, EXIT_OK
from pumpgrok.cli.errors import _say, _tool_error
from pumpgrok.config.settings import Settings
from pumpgrok.core.approvals import parse_trade_phrase
from pumpgrok.gateway import (
    CHIEF_SEATS,
    SNIPER_SEATS,
    ApprovalError,
    creator_owner_for_mint,
    draft_ticket,
    flow_for_verdict,
    guard_approve_drawdown,
    new_approval_id,
    place_on_curve,
    read_quoted_rate,
    record_ticket_approval,
)
from pumpgrok.ledger.paths import PAPER_LEDGER_PATH
from pumpgrok.ledger.store import LedgerStore
from pumpgrok.replay.clock import WallClock
from pumpgrok.risk.killswitch import killswitch_file
from pumpgrok.risk.safety_reports import latest_safety_report, record_safety_report
from pumpgrok.risk.session_kills import session_kill_path
from pumpgrok.risk.verdicts import (
    VerdictError,
    acting_risk_seat,
    canonical_expiry,
    parse_flags,
    record_risk_verdict,
)


def _live(verb: str) -> int:
    _say(sys.stdout, json.dumps({"ok": False, "code": "live_refused", "message": "paper only"}))
    _say(sys.stderr, f"{verb} failed: live_refused: paper only")
    return EXIT_LIVE


def _creator_owner(settings: Settings, mint: str) -> str:
    """On-chain owner class of the curve creator. Unreadable stays fail-closed."""
    return asyncio.run(
        creator_owner_for_mint(
            mint,
            endpoints=settings.rpc.endpoints,
            api_key=settings.rpc.api_key,
            api_key_hosts=settings.rpc.api_key_hosts,
            clock=WallClock(),
            seed=settings.replay.seed,
            program_id=settings.safety.pump_fees_program_id,
        )
    )


def _observed_creator(stored_creator: bool, owner: str) -> bool:
    """The chain and any earlier report can set the flag. Neither can clear it."""
    return owner == "fees" or stored_creator


def _record_observed_report(
    store: LedgerStore, settings: Settings, mint: str, owner: str, at: str
) -> None:
    """Persist the creator-owner read so the verdict has a fresh safety report."""
    stored = latest_safety_report(store, mint)
    record_safety_report(
        store,
        mint=mint,
        at=at,
        fee_program_creator=_observed_creator(
            stored is not None and stored.fee_program_creator, owner
        ),
        fee_program_unresolved=stored is not None and stored.fee_program_unresolved,
        creator_owner=owner,
        budget=settings.risk,
    )


def _refusal(verb: str, exc: ApprovalError) -> int:
    if exc.reason == "live_refused":
        return _live(verb)
    return _tool_error(verb, exc.reason, exc.detail)


def route_ticket_phrase(args: argparse.Namespace, settings: Settings) -> int | None:
    """CHIEF phrase verbs. None leaves the older ticket commands in place."""
    if args.cmd == "approve":
        return approve_ticket(args, settings)
    if args.cmd == "create" and getattr(args, "size", None) is not None:
        return draft_ticket_cli(args, settings)
    return None


def draft_ticket_cli(args: argparse.Namespace, settings: Settings) -> int:
    """Draft a ticket whose first line is the exact phrase the human must repeat."""
    verb = "ticket create"
    if settings.effective_mode != "paper":
        return _live(verb)
    if args.ticket is None or args.mint is None:
        return _tool_error(verb, "bad_phrase", "ticket and mint are required")
    if args.unit is None or args.slippage_bps is None:
        return _tool_error(verb, "bad_phrase", "size, unit and slippage-bps are required together")
    sol_price = None
    if args.unit == "SOL":
        quoted = asyncio.run(read_quoted_rate(settings.jupiter.quote_url))
        if quoted is None:
            return _tool_error(verb, "price_unread", "SOL/USDC price read failed")
        sol_price = quoted[0]
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        owner = _creator_owner(settings, str(args.mint))
        phrase = draft_ticket(
            store,
            ticket_id=args.ticket,
            mint=args.mint,
            size_text=str(args.size),
            unit=args.unit,
            slippage_bps=int(args.slippage_bps),
            ts_utc=WallClock().utc_iso(),
            budget=settings.risk,
            session_kill_path=session_kill_path(settings.safety.session_kill_file),
            sol_price_usdc=sol_price,
            expires_at=args.verdict_expires or "",
            creator_owner=owner,
            mode="paper",
        )
    except ApprovalError as exc:
        return _refusal(verb, exc)
    finally:
        store.close()
    _say(sys.stdout, json.dumps({"ok": True, "ticket_id": args.ticket, "phrase": phrase}))
    return EXIT_OK


def approve_ticket(args: argparse.Namespace, settings: Settings) -> int:
    """Record the given phrase. CHIEF does not invent it."""
    verb = "ticket approve"
    if settings.effective_mode != "paper":
        return _live(verb)
    if args.seat not in CHIEF_SEATS:
        return _tool_error(verb, "seat_refused", "ticket approve runs as CHIEF")
    clock = WallClock()

    async def _reader() -> tuple[Decimal, str] | None:
        return await read_quoted_rate(settings.jupiter.quote_url)

    try:
        minted = parse_trade_phrase(str(args.phrase)).mint
    except ValueError as exc:
        return _tool_error(verb, "bad_phrase", str(exc))
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        owner = _creator_owner(settings, minted)
        asyncio.run(
            guard_approve_drawdown(
                store,
                minted,
                endpoints=settings.rpc.endpoints,
                api_key=settings.rpc.api_key,
                api_key_hosts=settings.rpc.api_key_hosts,
                clock=clock,
                seed=settings.replay.seed,
                thresholds=settings.safety.thresholds,
            )
        )
        record = asyncio.run(
            record_ticket_approval(
                store,
                ticket_id=args.ticket,
                phrase=args.phrase,
                by=args.by,
                seat=args.seat,
                clock=clock,
                budget=settings.risk,
                approval_id=new_approval_id(clock, settings.replay.seed),
                price_reader=_reader,
                max_slippage_bps=settings.limits.max_slippage_bps,
                human_msg_ref=args.human_msg_ref,
                session_kill_path=session_kill_path(settings.safety.session_kill_file),
                creator_owner=owner,
                mode="paper",
            )
        )
    except ApprovalError as exc:
        return _refusal(verb, exc)
    finally:
        store.close()
    _say(
        sys.stdout,
        json.dumps(
            {
                "ok": True,
                "approval_id": record.id,
                "ticket_id": record.ticket_id,
                "size_lamports": record.size_lamports,
                "max_slippage_bps": record.max_slippage_bps,
                "usdc_per_sol_rate": record.usdc_per_sol_rate,
                "rate_source": record.rate_source,
                "expires_at": record.expires_at,
                "phrase_hash": record.phrase_hash,
                "ticket_hash": record.ticket_hash,
                "human_msg_ref": record.human_msg_ref,
                "fee_program_creator": record.fee_program_creator,
                "fee_program_unresolved": record.fee_program_unresolved,
            }
        ),
    )
    return EXIT_OK


async def _place(
    args: argparse.Namespace, settings: Settings, store: LedgerStore
) -> dict[str, object]:
    return await place_on_curve(
        store,
        ticket_id=args.ticket,
        approval_id=args.approval_id,
        seat=args.seat,
        clock=WallClock(),
        budget=settings.risk,
        limits=settings.limits,
        endpoints=settings.rpc.endpoints,
        api_key=settings.rpc.api_key,
        api_key_hosts=settings.rpc.api_key_hosts,
        session_kill_path=session_kill_path(settings.safety.session_kill_file),
        seed=settings.replay.seed,
        killswitch_path=killswitch_file(Path("var") / "desk"),
        pump_fees_program_id=settings.safety.pump_fees_program_id,
        thresholds=settings.safety.thresholds,
    )


def exec_verb(args: argparse.Namespace, settings: Settings) -> int:
    """SNIPER paper buy. The size is the recorded lamports, never a new quote."""
    verb = "exec place"
    if args.cmd != "place":
        return _tool_error(verb, "not_yet_implemented", "only exec place is implemented")
    if settings.effective_mode != "paper":
        return _live(verb)
    if args.seat not in SNIPER_SEATS:
        return _tool_error(verb, "seat_refused", "exec place buys only from bot-04-sniper")
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        outcome = asyncio.run(_place(args, settings, store))
    except ApprovalError as exc:
        return _refusal(verb, exc)
    finally:
        store.close()
    _say(
        sys.stdout,
        json.dumps(
            {
                "ok": True,
                "status": outcome.get("status"),
                "approval_id": outcome.get("approval_id"),
                "ticket_id": args.ticket,
                "size_lamports": outcome.get("size_lamports"),
            }
        ),
    )
    return EXIT_OK


def record_verdict_cli(args: argparse.Namespace, settings: Settings) -> int:
    """RISK records one mint verdict. Other seats and live mode are refused."""
    verb = "risk verdict"
    if settings.effective_mode != "paper":
        return _live(verb)
    clock = WallClock()
    store = LedgerStore(str(PAPER_LEDGER_PATH))
    try:
        try:
            flags = parse_flags(str(args.flags))
            expires = canonical_expiry(str(args.expires))
        except ValueError as exc:
            return _refusal(verb, ApprovalError("bad_flags", str(exc)))
        at = clock.utc_iso()
        acting_risk_seat(str(args.seat))
        if str(args.verdict) in ("CLEAR", "CONDITIONAL"):
            owner = _creator_owner(settings, str(args.mint))
            if owner not in ("fees", "system", "other"):
                return _refusal(
                    verb,
                    ApprovalError(
                        "safety_report_missing",
                        f"no fresh safety report for {args.mint}",
                    ),
                )
            _record_observed_report(store, settings, str(args.mint), owner, at)
            problem, reserve = asyncio.run(
                flow_for_verdict(
                    mint=str(args.mint),
                    verdict=str(args.verdict),
                    endpoints=settings.rpc.endpoints,
                    api_key=settings.rpc.api_key,
                    api_key_hosts=settings.rpc.api_key_hosts,
                    clock=clock,
                    seed=settings.replay.seed,
                    thresholds=settings.safety.thresholds,
                    program_id=settings.safety.pump_fees_program_id,
                    sig_page_limit=settings.safety.fee_program_sig_page_limit,
                    sig_page_budget=settings.safety.fee_program_sig_page_budget,
                )
            )
            if problem:
                return _refusal(verb, ApprovalError("flow_check", problem))
        else:
            reserve = None
        line = record_risk_verdict(
            store,
            mint=str(args.mint),
            verdict=str(args.verdict),
            flags=flags,
            at=at,
            expires=expires,
            seat=str(args.seat),
            budget=settings.risk,
            mode="paper",
            reserve_lamports=reserve,
        )
    except VerdictError as exc:
        return _refusal(verb, ApprovalError(exc.reason, exc.detail))
    finally:
        store.close()
    _say(
        sys.stdout,
        json.dumps({"ok": True, "mint": args.mint, "verdict": args.verdict, "line": line}),
    )
    return EXIT_OK
