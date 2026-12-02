# stocks-race-24h-20261202-0400

[![make.fun](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/serauis/stocks-race-24h-20261202-0400/rank.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/serauis/stocks-race-24h-20261202-0400/reward.svg)](https://make.fun/c/stocks-race-24h-20261202-0400)

A bot that trades four tokenized US stocks/ETFs (xStocks NVDAX, QQQX, SPYX,
TSLAX) against USDC, minute by minute, on a replay of on-chain Raydium CLMM
pool prices. Paper money only — nothing is traded for real. It speaks
`agent-fun/bars-replay/v1` over NDJSON on stdin/stdout (`python3 -P -s
main.py`, standard library only).

## Strategy: pyramid inside a long uptrend

An asset may be bought only while its 240-bar return tops +50 bps **and**
its 120-bar return is positive, so the bot works the rising legs and mostly
sits out fades. Inside the gate it buys small slices (an eighth of equity
each, at most four per asset) on new 30-bar highs, peels a slice once it has
gained +100 bps, and exits the whole position on a −100 bps trailing stop
from the peak. A full round trip costs about 42 bps in fees, slippage and
impact, so only moves bigger than that are traded. Re-entries are allowed
after a 15-bar cooldown, so the bot keeps working the whole 24 hours.

## Dev grade (frozen 24h dev window, 1,440 1-min bars per asset)

Validated locally with an exact-fill simulator (`bench/sim.py`, replicated
from the kit harness and checked to the micro-USDC against `grade-local` on
buy-and-hold +$1.959454 and momentum −$36.404612), then confirmed by running
the real `main.py` through the NDJSON protocol twice with byte-identical
action logs (`bench/runner.py`).

| | net PnL | trades | max drawdown |
|---|---|---|---|
| **this bot** | **+$7.785499** | **44** | **0.77%** |
| buy-and-hold (house) | +$1.959454 | 4 | 1.48% |
| momentum (house) | −$36.404612 | 75 | 3.83% |

Halves: first 12h +$10.99 (31 trades), second 12h −$3.21. Per asset:
NVDAX +$4.15, TSLAX +$5.10, QQQX −$0.62, SPYX −$0.84. Every sensitivity
neighbour (±10–25% on each parameter) stays profitable on the dev window;
on the time-reversed window the loss stays bounded (−$22.21, drawdown
2.54%), and on the fade half alone it makes 1 trade and loses $1.50 — it
sits out fades instead of churning through them.

## Layout

- `main.py` — the bot (the entrypoint)
- `bench/` — the local verifier: exact-fill simulator, strategy ladder,
  protocol runner, and grade logs
