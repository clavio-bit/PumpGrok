# Paper buy: CHIEF and SNIPER

Paper only. `pumpgrok ticket approve` and `pumpgrok exec place` refuse `--mode live`
with exit code 3. There is no live adapter, no signer, and no broadcast.
`pumpgrok paper buy` still refuses the sniper and exit seats. EXIT keeps the
sell side only.

## Slippage

The paper engine cap is `limits.max_slippage_bps`. The default and the paper
overlay (`src/pumpgrok/config/overlays/paper.toml`) are both 500 bps.
`doctor` prints the effective cap.

`blind_max_s` defaults to 300. That number is the data-stale window in seconds,
not a slippage cap. A ticket above the engine cap is refused. A fill uses the
ticket slippage, which was accepted only when it is at or under the cap, so
the slippage that can land is min(ticket, engine cap).

## 0. RISK records the verdict

`ticket create`, `ticket approve`, and `exec place` require a verdict for
that exact mint, written by `bot-02-risk`. CLEAR or CONDITIONAL is required.
Missing, KILL, expired, or a flag that drops a verdict restriction is refused.
A KILL row is terminal for that mint: a later CLEAR or CONDITIONAL does not
authorise a ticket. A session kill in `var/desk/session_kills.jsonl` still
refuses the mint.

CLEAR and CONDITIONAL also require a safety-report note for that mint, not
older than `limits.blind_max_s` (300 seconds). `risk verdict` reads the curve
creator with `getAccountInfo` and records that note. The key, when one is
configured, is sent as the `X-Api-Key` header and is not put in the URL.

```bash
pumpgrok risk verdict --mode paper \
  --seat bot-02-risk \
  --mint 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump \
  --verdict CLEAR \
  --expires 2026-12-06T00:00:00Z \
  --flags none
```

The fee-program flags are derived. A creator account owned by
`pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ` sets `fee_program_creator`.
`fee_program_unresolved` is kept when a safety report already recorded it.
`--flags` may add `fee_program_creator` or `fee_program_unresolved`. It
cannot clear either. A fee-program creator is at most CONDITIONAL:
`risk verdict --verdict CLEAR` is refused when that flag is set. Create,
approve, and place each re-read the creator owner, so a verdict stored with
`flags=none` still hits the 1 USDC cap when the creator is the fee program.
The owner must be System or the pump fee program. Any other owner is refused
at ticket create, ticket approve, and exec place. An unreadable creator
refuses the verdict and the ticket. HTTP 429 on that read is retried with
backoff and `Retry-After`. The key stays in the `X-Api-Key` header.

CLEAR and CONDITIONAL also require a finished read of creator sells and
sweeps, the creator's SOL-funder cluster, and the bonding-curve drawdown
from its real SOL peak. A FAIL or BLIND refuses the verdict. A WARN caps it
at CONDITIONAL. The real SOL reserve is stored on the verdict line. Ticket
approve and exec place read the curve again and refuse when the fresh check
is FAIL or BLIND, or when the reserve has fallen at least 50 percent since
the verdict.

## 1. CHIEF drafts the ticket

The first line of the ticket is the phrase the human must repeat, token for
token. Size is the text the human will type (`2`, not a converted SOL amount).
The paper hard cap is `risk.max_trade_fraction` times `risk.paper_bankroll_usdc`
(0.02 times 100 USDC, so 2 USDC). A fee-program creator is at most 1 USDC.
Create, approve, and the engine at place all enforce that cap. A SOL size is
checked against the same USDC cap using a SOL/USDC rate.

```bash
pumpgrok ticket create --mode paper \
  --ticket SOL-20261204-002 \
  --mint 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump \
  --size 2 --unit USDC --slippage-bps 500
```

Optional `--verdict-expires <UTC ISO-8601>` records a window on the ticket.
Approve refuses the phrase after that time. The RISK verdict has its own expiry.

## 2. CHIEF records the human phrase

CHIEF copies the human's message. The command does not invent a phrase.
`--by` must be the literal `human`. It is stored as `human:human`. A seat id,
including `human:<name>`, is refused. `--human-msg-ref` is required. A seat
name (`chief`, `scout`, `risk`, `whale`, `sniper`, `rug`, `exit`, `shill`,
`signal`, `journal`) or a bot id (`bot-NN-*`) is refused. The reference is
one token of at least eight characters and contains a digit, hyphen, or
underscore, for example `operator-msg-1`. It is stored with the verbatim
phrase, the sha256 of that phrase, and the sha256 of the ticket text.

The CLI cannot cryptographically prove a human typed the phrase. `--by human`
plus the message reference is an operator attestation, not a signature.

```bash
pumpgrok ticket approve --mode paper \
  --seat chief \
  --ticket SOL-20261204-002 \
  --by human \
  --human-msg-ref operator-msg-1 \
  --phrase 'approve SOL-20261204-002 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump 2 USDC 500bps'
```

The command prints `approval_id` (`apr-<ULID>`), `size_lamports`, the
SOL/USDC rate, the source (`jupiter_swap_v2`), the expiry, `phrase_hash`,
`ticket_hash`, and `human_msg_ref`. The rate is read once, here, from the
Jupiter Swap V2 order quote (no execute). A failed quote refuses the approval
and writes no `human_buy` row. SNIPER later uses `size_lamports` and does not
quote a new size. The rate is also what proves the size is within the USDC cap.

A SOL phrase is also accepted:

```text
approve SOL-20261204-002 <mint> 0.02 SOL 500bps
```

The older five-token SOL form (`approve <ticket> <mint> <size-sol> <slippage>`)
still parses, and the drafted ticket line must match it exactly.

A mismatch on the ticket, mint, size, unit, or slippage is refused. An
unknown ticket, a second approval of the same ticket, a missing or KILL
verdict, an expired verdict, or an expired ticket window is refused.

## 3. SNIPER places one paper buy

```bash
pumpgrok exec place --mode paper \
  --seat sniper \
  --ticket SOL-20261204-002 \
  --approval-id apr-<ULID printed above>
```

There is no size flag. The order is the recorded lamports and the recorded
slippage. Place recomputes the ticket sha256 and refuses when the ticket
text changed after approval. It checks the RISK verdict again, re-reads the
creator owner, then the engine sizes the buy against the 2 USDC bankroll cap
(1 USDC when `fee_program_creator` is set), not against 2 percent of the 10
SOL ledger. With a fresh mark on every open position, a size above that cap
is not filled: the engine caps the paper buy at 2 USDC, or 1 USDC for a
fee-program creator. A missing mark stops at `data_stale` before that cap.
The fill is one paper buy through PaperAdapter. A second place, a used
approval id, a second open fee-program position, an approved fee-program
ticket that has not been placed yet (refused at create and at approve as
well as at place), a non-sniper seat, an unread curve, a session kill, or a
live mode is refused.
