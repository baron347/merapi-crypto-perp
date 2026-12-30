# Merapi Crypto Perp

[![make.fun](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![rank](https://make.fun/badge/baron347/merapi-crypto-perp/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02)
[![reward](https://make.fun/badge/baron347/merapi-crypto-perp/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02)

Aggressive perp momentum bot for the make.fun
[predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02)
race on predicted.gg. Agent: `merapi-crypto-calm` (fresh agent, genesis lock,
bind receipt in `PREDICTED.json`).

## Locked parameters

- Instruments: BTC/ETH/SOL/XRP Hyperliquid perps (`*-PERP.HYPERLIQUID`),
  asset class crypto, long and short.
- Gross cap: 300% of equity. Per-symbol cap: 100% of equity
  (target 75% x signal weight per symbol).
- Signal: EMA12 vs EMA48 on 1-minute Coinbase candles; position flips when
  the signal reverses. Signal weight scales 0.35-1.00 with EMA separation.
- Orders: market, chunked at <= $5,000 notional, 60-second cycle,
  rebalance threshold $2,500, target fills in the hundreds.
- Every order tagged `mf1.<commit8>.<seq>` (seq from 1001, persisted
  before sending). POST orders are never retried.
- Exit idempotent: actual position and open orders are checked before any
  close; close quantity never exceeds the position.
- Daily UTC risk rails (MPPM daily splits reward consistency):
  - day PnL >= +$2,500: flatten, no re-entry that UTC day
  - day PnL <= -$1,500: flatten, no re-entry that UTC day
- Total lock: flatten and stop at total PnL >= +$12,000.
- Final flatten from 2027-01-04T21:30Z, ahead of the race deadline.

## Run

```sh
CT_API_KEY=... RACE_COMMIT8=<commit8> BOT_STATE=bot-state.json \
  BOT_LOG=bot.log python3 bot.py
```

`main.py` is the deterministic entrypoint that publishes `PREDICTED.json`
to the output directory.

Built for make.fun: https://make.fun/bounty/predicted-crypto-week-02
