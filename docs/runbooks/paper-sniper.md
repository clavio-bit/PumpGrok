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

## 1. CHIEF drafts the ticket

The first line of the ticket is the phrase the human must repeat, token for
token. Size is the text the human will type (`2`, not a converted SOL amount).

```bash
pumpgrok ticket create --mode paper \
  --ticket SOL-20261204-002 \
  --mint 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump \
  --size 2 --unit USDC --slippage-bps 500
```

Optional `--verdict-expires <UTC ISO-8601>` records a RISK window. Approve
refuses the phrase after that time.

## 2. CHIEF records the human phrase

CHIEF copies the human's message. The command does not invent a phrase.
`--by human` is stored as `human:human`. `human:<name>` is stored as given.
A seat id is refused.

```bash
pumpgrok ticket approve --mode paper \
  --seat chief \
  --ticket SOL-20261204-002 \
  --by human \
  --phrase 'approve SOL-20261204-002 8r3FDeVYT8jqxd4FeAoGwgGGrJ8aLYVih4cjrGaHpump 2 USDC 500bps'
```

The command prints `approval_id` (`apr-<ULID>`), `size_lamports`, the
SOL/USDC rate, the source (`jupiter_swap_v2`), and the expiry. The rate is
read once, here, from the Jupiter Swap V2 order quote (no execute). A failed
quote refuses the approval and writes no `human_buy` row. SNIPER later uses
`size_lamports` and does not quote a new size.

A SOL phrase is also accepted:

```text
approve SOL-20261204-002 <mint> 0.02 SOL 500bps
```

The older five-token SOL form (`approve <ticket> <mint> <size-sol> <slippage>`)
still parses, and the drafted ticket line must match it exactly.

A mismatch on the ticket, mint, size, unit, or slippage is refused. An
unknown ticket, a second approval of the same ticket, or an expired RISK
window is refused.

## 3. SNIPER places one paper buy

```bash
pumpgrok exec place --mode paper \
  --seat sniper \
  --ticket SOL-20261204-002 \
  --approval-id apr-<ULID printed above>
```

There is no size flag. The order is the recorded lamports and the recorded
slippage. The risk engine checks the order again at execution. The fill is
one paper buy through PaperAdapter. A second place, a used approval id, a
non-sniper seat, an unread curve, or a live mode is refused.
