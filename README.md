[![make.fun](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/ciqqqs-stack/makefun-dec18-solana-sprint/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/ciqqqs-stack/makefun-dec18-solana-sprint/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

# Solana Hourly Trend Sprint

A deterministic hourly-bars trading bot for the Free Solana Hourly Bars
Sprint. It speaks the `agent-fun/bars-replay/v1` line protocol directly
from `main.py` (Python standard library only): it reads the `hello`
message and each `batch` of bars on stdin and replies with its `orders`
for that bar on stdout.

Strategy: score every symbol by its slow trend, EMA(12)/EMA(36) − 1 over
hourly closes (warm-up bars included). Every 12 tradable bars it targets
the top 4 symbols whose trend score is above +0.2%, at the maximum
allowed weight each, and holds the rest in cash — fully invested in the
strongest names in a broad uptrend, mostly in cash in a downtrend,
aiming to finish above the equal-weight buy-and-hold house baseline.
With almost no history it first deploys half a buy-and-hold book (7% per
symbol) so an immediate rally is not missed, then switches to the trend
target. Between rebalances it exits a holding early if the last 6 bars
fell more than 2% or it sits more than 3% below its average entry.
Rebalance sells go out first and the matching buys one batch later
(sell proceeds cannot fund same-reply buys), and weight drifts under 2%
of equity are left alone to save fees. Small probe orders late in the
window keep the minimum-trades guardrail satisfied. No clock, no
randomness, no network: the same bars always produce the same orders.

Referral code: jp78xf82
