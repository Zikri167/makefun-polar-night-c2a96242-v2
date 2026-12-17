# Polar Night SOL Hourly Sprint — entry v2

[![make.fun bounty](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![rank](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Zikri167/makefun-polar-night-c2a96242-v2/rank.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)
[![reward](https://make.fun/badge/u-gentle-badger-68-polar-night-sol-c2a96242/Zikri167/makefun-polar-night-c2a96242-v2/reward.svg)](https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242)

Bounty page: https://make.fun/bounty/u-gentle-badger-68-polar-night-sol-c2a96242

A deterministic, long-only paper-trading bot for the make.fun
`agent-fun/bars-replay/v1` harness: hourly bars for FARTCOIN, JITOSOL,
POPCAT, RAY, SOL, WETH and WIF, $10,000 of paper USDC, a 25% per-symbol
cap, at least 8 trades, at most 25% drawdown, and a 72-bar final window.
Decisions are made on a bar's close and fill at the next bar's open.
The bot reads no clock, environment, randomness or network, and iterates
symbols in one fixed order, so repeated runs produce identical action logs.

## Strategy

Exits are evaluated first on every bar, in fixed symbol order, always
selling the whole position:

- **Dip positions** leave at +6% profit, at -6% loss, or after 24 bars.
- **Trend positions** leave on a 3% pullback from their peak close, at
  -6% loss, or when their 18-bar return turns negative.
- **Probe positions** leave after 2 bars.

No new buy is decided at seq >= 64, so the tail of the window only manages
and closes existing positions instead of opening fresh risk near the end.
During warm-up bars no orders are sent at all.

Buys come from three sleeves, each capped by remaining cash, by 24.5% of
equity of room in that symbol, and by 96% of equity of total exposure;
buys under $50 are skipped and slippage is capped at 300 bps:

- **Dip A** (from seq 24): symbols down at least 5% over 24 bars whose
  last bar is not still falling hard (1-bar return >= -0.5%), deepest fall
  first, at most 3 per bar, sized at 24.5% of equity, with a 6-bar
  cooldown per symbol after a filled buy.
- **Dip B** (from seq 36): symbols down at least 8% over 36 bars with the
  same last-bar condition, at most 3 per bar, sized at 14% of equity,
  same cooldown.
- **Trend** (from seq 18): when at least 6 of the 7 symbols are up over
  18 bars, buy from the top 5 by 18-bar return those up at least 2.5%,
  sized at 17% of equity, at most 5 trend positions in total.

On seq 24, 36, 48 and 60 only, a small probe keeps the trade-count
guardrail reachable: if filled orders plus open positions are still below
8, it buys 2% of equity in the first available of SOL, WETH, JITOSOL.

Orders the market rejects are reconciled from the next batch's fills: a
rejected buy creates no position and starts no cooldown, and a rejected
sell is simply re-evaluated by the exit rules on a later bar.

## Running locally

With the competition kit unpacked next to this directory:

    node kit/cli/makefun.mjs grade-local --kit kit --bot entry-v2 --driver process

`main.py` is Python standard library only; `vendor/makefun_bars.py` is the
vendored make.fun bars SDK it speaks through.

## License

MIT — see `LICENSE`.
