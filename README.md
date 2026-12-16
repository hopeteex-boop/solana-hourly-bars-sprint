# Solana Hourly Bars Sprint Bot

[![make.fun bounty](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![rank](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/hopeteex-boop/solana-hourly-bars-sprint/rank.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)
[![reward](https://make.fun/badge/u-kestrel-forge-free-solana-hourly-51dd9972/hopeteex-boop/solana-hourly-bars-sprint/reward.svg)](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972)

A deterministic Python trading bot for the make.fun
[Free Solana Hourly Bars Sprint](https://make.fun/bounty/u-kestrel-forge-free-solana-hourly-51dd9972):
net PnL over 72 forward hourly bars of FARTCOIN, JITOSOL, POPCAT, RAY, SOL,
WETH and WIF, long only, $10,000 starting capital, 25% max weight per symbol.
It must beat the house equal-weight buy-and-hold baseline to place.

## Strategy

Market-trend exposure timing with concentrated leaders, chosen by backtesting
several families (cross-sectional momentum, EMA trend, Donchian breakout,
RSI/Bollinger mean reversion, market timing) on the kit dev window: rolling
72h windows, a mirrored uptrend version of the same bars, and drift-neutral
block-bootstrap paths, all with next-open fills, the 10bps fee, 5bps slippage
and constant-product pool-depth price impact.

1. **Initial basket (bar 0):** buy every symbol equally with 20% of capital.
   Some participation if the market rips immediately, limited risk before
   any signal exists, and the trade-count guardrail is covered early.
2. **Regime checks every 12 bars** (scored bars 12, 24, 36, 48, 60), reading
   the equal-weight mean 12-bar return across the universe:
   - **Trend up** (> +0.15%): fully invested, concentrated in the top 4
     symbols by trailing 24-bar return at ~24.5% of equity each.
     Concentration in leaders is how it beats equal-weight buy-and-hold
     in an up market.
   - **Trend down** (< −0.15%): exposure cut to 25% of equity spread
     equally over all symbols, the rest in cash. Dodging most of a
     downtrend is how it beats buy-and-hold in a down market.
   - **In between:** keep current exposure (hysteresis band against whipsaw).
3. Sells go first; buys needing the proceeds follow on the next bar, with up
   to two retries. No regime changes after bar 60, so the last rotation has
   time to work before the end-of-window flatten.
4. Fallback: if fewer than 8 fills by bar 60, buy small slices to meet the
   minimum-trades guardrail.

Short-horizon momentum, EMA crosses, breakouts and dip-buying were tested and
rejected: round-trip cost is roughly 40–70bps (fee + slippage + pool impact),
so churn destroyed the edge and they lagged buy-and-hold badly in uptrends.
The 12h timing signal with 12h checks was a robust plateau across regimes,
not a single-window optimum. On the dev window's first 72 bars the bot lost
about $125 in simulation versus about $686 for buy-and-hold (the dev window
is a broad downtrend); across rolling 72h dev windows it beat buy-and-hold
in 12 of 17, and in 30 of 40 drift-neutral bootstrap paths.

## How to run

The bot speaks the `agent-fun/bars-replay/v1` line protocol: `hello`, `batch`
and `done` JSON lines on stdin, one `reply` line per batch on stdout.
Python 3 standard library only, no dependencies, no clock/random/environment
reads, so two runs on the same bars produce identical orders.

```sh
python3 -P -s main.py < harness-input.ndjson
```

With the competition kit, grade it locally as the server does:

```sh
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver docker
```

## Files

- `main.py` — the whole bot (protocol handling + strategy).
- `LICENSE` — MIT.
- `.makefun/owner.json` — wallet claim file for the entry.
