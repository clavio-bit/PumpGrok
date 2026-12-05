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
Missing, KILL, expired, or a mint or flag mismatch is refused. A session
kill in `var/desk/session_kills.jsonl` still refuses the mint.

```bash
pumpgrok risk verdict --mode paper \
  --seat bot-02-risk \
  --mint 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump \
  --verdict CLEAR \
  --expires 2026-12-06T00:00:00Z \
  --flags none
```

`--flags fee_program_creator` marks a pump fee-program creator. Add
`,fee_program_unresolved` when the launcher could not be resolved. The cap
below applies whenever the creator flag is set, resolved or not.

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
including `human:<name>`, is refused. `--human-msg-ref` is required and is
stored with the verbatim phrase, the sha256 of that phrase, and the sha256 of
the ticket text.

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
slippage. Place checks the RISK verdict again, then the engine sizes the buy
against the 2 USDC bankroll cap (1 USDC when `fee_program_creator` is set),
not against 2 percent of the 10 SOL ledger. The fill is one paper buy through
PaperAdapter. A second place, a used approval id, a second open fee-program
position, a non-sniper seat, an unread curve, a session kill, or a live mode
is refused.
