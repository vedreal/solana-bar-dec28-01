# Solana 1H Bar Paper Sprint bot

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7.svg)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/vedreal/solana-bar-dec28-01/rank.svg)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-4f6b32c7)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-4f6b32c7/vedreal/solana-bar-dec28-01/reward.svg)](https://make.fun/competitions/u-bryanphan-solana-1h-bar-paper-4f6b32c7)

Deterministic paper-trading bot for make.fun's `solana-bars-1h` template
(`bars-forward-72h`, ranked by net PnL). Paper money only; no real funds.

## Strategy

Regime-scaled cross-sectional momentum over FARTCOIN, JITOSOL, POPCAT,
RAY, SOL, WETH and WIF on 1-hour bars:

- Score: mean of 6h/12h/24h log returns, each scaled by sqrt(lookback),
  plus a small volatility (beta) tilt that prefers volatile names in an
  up market and calm names in a down market.
- Exposure: total invested fraction follows the median score (market
  regime), from near-full in a rising tape down to a small defensive
  stake when the tape falls, so down windows are mostly sat out in cash.
- Portfolio: top 5 scoring symbols, softmax-tilted, each capped at 24%
  of equity (harness cap is 25%). Rebalance every 12 bars.
- First trade is a diversified 25% probe across the universe (no history
  yet); rotations sell first and buy next bar because sell proceeds do
  not fund same-reply buys. A drawdown brake caps exposure at 25% after
  an 18% peak-to-trough fall.

## Layout

- `main.py` — the bot (stdlib only, deterministic).
- `vendor/makefun_bars.py` — the kit's protocol shim, copied as the kit
  instructs.
- `tools/backtest.py` — local backtest vs buy-and-hold on the kit's dev
  dataset: `python3 tools/backtest.py <kit_dir>`.
- `NOTES.md` — scoring map, walk-forward and bootstrap results.
