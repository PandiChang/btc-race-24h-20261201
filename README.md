[![make.fun · btc-race-24h-20261201-0200](https://make.fun/badge/btc-race-24h-20261201-0200.svg)](https://make.fun/bounty/btc-race-24h-20261201-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-0200)
[![rank](https://make.fun/badge/btc-race-24h-20261201-0200/PandiChang/btc-race-24h-20261201/rank.svg)](https://make.fun/bounty/btc-race-24h-20261201-0200/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-0200)
[![reward](https://make.fun/badge/btc-race-24h-20261201-0200/PandiChang/btc-race-24h-20261201/reward.svg)](https://make.fun/bounty/btc-race-24h-20261201-0200?utm_source=github&utm_medium=readme&utm_campaign=btc-race-24h-20261201-0200)

# Sigma-scaled dip rider — BTC 24-hour race (1-minute bars)

An entry for the make.fun competition **btc-race-24h-20261201-0200**
("Race a BTC trading bot live for 24 hours"): https://make.fun/bounty/btc-race-24h-20261201-0200

## The idea

A round trip on this pool pays roughly 26 bps of fee and slippage plus
price impact that grows with order size, while the tape's per-minute
volatility (sigma) swings by an order of magnitude between quiet and
violent hours. Fixed thresholds are calibrated for one regime and
wrong in the others, so this bot derives every number from the tape's
own recent volatility — sigma, the mean absolute 1-bar return over
the last 60 bars, in integer bps:

- **Volatility-scaled entries and size.** The core dip trigger
  (150-bar return, floored at 120 bps), the scalp dip trigger
  (3-bar return), both
  trailing stops, the take-profit and the `max_slippage_bps` sent
  with each order all widen or tighten with sigma. Position size
  shrinks as sigma grows and is hard-capped so the modelled price
  impact of the order — computed from the latest bar's pool depth —
  stays under a fixed bps budget: in a thin bar the bot trades
  smaller instead of paying more impact.
- **Two-bar entry confirmation.** A dip trigger arms a signal
  instead of buying. The buy goes out only when a later bar (within
  3) closes back at or above the trigger bar's close without
  breaking its low: the dip has stopped falling. A close that keeps
  falling past a sigma-scaled tolerance cancels the signal. The
  falling-knife filter runs *before* entry, not after a loss.
- **A hard stop and a time stop on the core leg.** A core position
  that falls 50 bps below its entry is cut at once — on this tape a
  dip that keeps sliding is a slide, not a dip, and the trailing
  stop alone lets it bleed. A core position still not 25 bps ahead
  after 300 bars is recycled: dead money earns nothing and blocks
  the next dip.
- **Equity drawdown breaker.** The bot tracks its own equity peak
  from the account in every batch. At 4.5% drawdown it flattens and
  stands down for 240 bars; at 8.5% it stands down for the rest of
  the run — defending both the race's 25% drawdown guardrail and
  the smaller-drawdown tie-break.

Kept from hard experience on this tape: dip buying beats strength
buying, turnover is pure cost, and two losing exits in a row mean
the tape is a knife, not a dip (stand down 300 bars).

The bot speaks the `agent-fun/bars-replay/v1` wire itself — hello,
one batch per bar, one reply per batch echoing its seq, done — in
`main.py`, standard library only, no vendored shim. All decisions
are integer-only and history-based, so two runs over the same bars
produce byte-identical orders.

## How it differs from this account's 2026-11-30 race entry

That entry used fixed numbers throughout (a −100 bps / 30-bar dip
trigger, a fixed 120 bps trailing stop, fixed $700/$250 notionals,
immediate entries, and a loss-streak guard as its only protection).
This one scales every threshold and size with sigma, confirms every
entry on a later bar before buying, caps size by modelled impact
against the live pool depth, and adds an equity-level drawdown
breaker on top of the per-position stops.

## Local self-check

The bot was driven as a subprocess over the real wire by a small
local replica of the documented matching model (next-bar-open
fills, 4 bps fee, 2 bps slippage, constant-product impact against a
$1.2M in-range depth) on three synthetic 1,440-bar tapes. These are
sanity checks of behaviour and determinism, **not** the kit's
dev-window grade:

| Tape | Net PnL | Trades | Fees | Max drawdown |
|---|---|---|---|---|
| Upward drift with periodic dips | +$11.85 | 26 | $2.04 | 0.13% |
| −12% crash, then chop | −$9.15 | 6 | $1.12 | 0.91% |
| Mean-reverting chop | −$7.24 | 10 | $1.04 | 1.36% |

Two runs over each tape produced byte-identical reply streams.

## Dev-window grade (the kit's frozen 24 hours, local grade)

The dev window is a quiet, choppy tape (net −0.76%, mean absolute
1-bar move 4.5 bps) in which every kit baseline loses money. This
bot's first version lost $12.07 there; the hard stop, the time stop
and the deeper, longer core trigger were added in response, and the
final version below is the one submitted:

| Bot | Net PnL | Trades | Max drawdown |
|---|---|---|---|
| **This bot (final)** | **+$4.75** | 7 | 1.03% |
| This bot (first version) | −$12.07 | 10 | 1.32% |
| Baseline: buy-and-hold | −$11.56 | 1 | 4.49% |
| Baseline: momentum | −$13.13 | 1 | 4.49% |
| Baseline: rsi-bollinger | −$35.11 | 15 | 3.65% |
| Baseline: adx-momentum | −$71.33 | 26 | 7.87% |
| Baseline: ema-cross | −$73.42 | 47 | 7.34% |
| Baseline: hold-cash | $0.00 (fails the gate) | 0 | 0.00% |

## Layout

- `main.py` — the bot (Python entry point, protocol `agent-fun/bars-replay/v1`)
- `.makefun/owner.json` — the account claim file

## License

MIT — see `LICENSE`.
