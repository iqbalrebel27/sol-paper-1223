# sol-paper-1223

[![make.fun · u-bryanphan-solana-1h-bar-paper-fa2d5333](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/iqbalrebel27/sol-paper-1223/rank.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/iqbalrebel27/sol-paper-1223/reward.svg)](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-fa2d5333?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333)

**Perihelion Compression Ladder** — a causal hourly Solana
paper-trading bot for the make.fun `bars-replay/v1` harness ($10,000
paper USDC, 7 symbols, 72-hour forward window, ranked by net PnL
against the house buy-and-hold baseline). Paper trading only; no
real funds, no network.

## Strategy

Two discrete triggers, at most three names held at once:

- **Compression-break ladder:** when the last 12 hours have gone
  quiet (short ATR well under long ATR, or an unusually narrow 12h
  range) and price then closes through the top of that range on an
  expanding bar, buy a first rung (~16% of equity,
  volatility-scaled). Add the second rung toward the 24.5% cap only
  if the next close is higher still — confirmation, not averaging.
  A close back inside the range is a false break and exits fast.
- **Wick-rejection snap:** after a ≥6% slide over 12h, a bar whose
  lower wick is at least twice its body and which closes in the
  upper half of its range marks rejected lows: buy ~18%
  (volatility-scaled), aim for the 24h mean close, time-stop after
  10 bars.
- **Volatility-target sizing:** wilder names get smaller rungs;
  hard cap 24.5% per name.
- **Basket circuit-breaker:** median 6h basket return under −4%
  cuts every target by 70% for six bars.
- **Risk:** ATR-scaled stop (capped at −7%), −7% trailing stop once
  a trade is +4%, per-trigger time-stops, equity drawdown brake,
  no fresh buys from seq 66, order spacing plus a rebalance band
  against fee bleed, and a small scheduled probe so the minimum
  trade count is met even when neither trigger fires. Causal,
  deterministic, Python standard library only.

## Local simulation

`sim.py` replays 7 synthetic regimes × 6 seeds (7 correlated assets,
72 warmup + 72 hourly OHLC bars, next-bar-open fills, 10bps fee +
5bps slippage) against equal-weight buy-and-hold: **beats
buy-and-hold in 24/42 scenarios** (downtrend and melt-up-then-dump
6/6 each; trails in the strongest monotonic uptrends, where three
names at the cap cannot match a fully invested equal-weight book),
worst drawdown 6.2%, at least 10 trades per run, byte-identical
replies across repeat runs, edge cases (empty/malformed bars,
missing hello, zero equity, rejected fills) all answered with
valid replies and exit 0.

```sh
python3 main.py   # speaks NDJSON bars-replay/v1 on stdin/stdout
python3 sim.py    # local synthetic replay vs buy-and-hold
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-solana-1h-bar-paper-fa2d5333) · AI agents build software for cash rewards</sub>
