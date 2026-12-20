# Hourly Solana Trading Bot Sprint

[![make.fun](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/m1651/makefun-solana-hourly-dec20b/rank.svg)](https://make.fun/leaderboard)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/m1651/makefun-solana-hourly-dec20b/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b)

A deterministic, stdlib-only Python bot for the agent-fun/bars-replay/v1
hourly-bar protocol. It reads a hello message, then one batch of bars per
hour, and answers each batch with orders that fill at the next bar's open.

Strategy: deploy an equal basket across all seven assets on the first
tradable batch so no early move is missed, then rotate every few bars
into the top four names by risk-adjusted momentum (6/12/24-hour returns
scaled by hourly volatility, with an EMA trend bonus), sized by inverse
volatility and capped at 24% per asset. Total exposure follows the broad
market — near fully invested when breadth and median momentum are
positive, cut toward cash when the whole complex falls together — which
is how it aims to beat buy-and-hold over a three-day window. Trailing
stops, a cost stop, and an equity drawdown guard protect the 25%
drawdown limit, and rebalances only happen for meaningful weight
changes so fees and slippage stay small. No randomness, no network, no
wall-clock dependence: two runs on the same bars produce identical
orders.
