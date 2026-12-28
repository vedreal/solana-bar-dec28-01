"""Solana 1H bar paper-trading bot (make.fun bars-replay/v1, paper only).

Strategy: regime-scaled cross-sectional momentum.
  - Score each symbol by the mean of its 6h/12h/24h log returns, each scaled
    by sqrt(lookback) so horizons are comparable, plus a small beta tilt:
    in an up market prefer the more volatile names (upside convexity for a
    winner-take-most ranking), in a down market prefer the calmer ones.
  - Total exposure follows the median score (the market regime): near-full
    when the tape is rising, fading toward a small defensive stake when it
    is falling, so a down window is mostly sat out in cash instead of
    riding buy-and-hold down.
  - Hold the top 5 scoring symbols, softmax-tilted, each capped at 24% of
    equity (under the 25% harness cap). Rebalance every 12 bars; hourly
    rebalancing only paid fees and whipsawed in walk-forward tests.
  - First trade is a diversified 25% probe across the whole universe
    (no history yet); it also guarantees the minimum-trade guardrail.
  - A drawdown brake caps exposure at 25% if equity falls 18% from its
    peak, keeping clear of the 25% max-drawdown guardrail.
  - Rotations sell first and buy on the next bar, because sell proceeds do
    not fund buys in the same reply.

Deterministic: no clock, no environment, no randomness. Stdlib only.
Parameters sit on a sensitivity plateau (see NOTES.md), not at a
full-sample optimum: neighbours move results by tenths of a percent.
"""

import math
import os
import statistics
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

LOOKBACKS = (6, 12, 24)
REBALANCE_EVERY = 12
TOP_K = 5
INIT_EXPOSURE = 0.25
BASE_EXPOSURE = 0.82
EXPOSURE_SLOPE = 1.2
SCORE_FLOOR = -0.001
DEFENSIVE_EXPOSURE = 0.12
BETA_TILT = 0.05
SOFTMAX_TILT = 0.15
MAX_WEIGHT = 0.24
BAND = 0.08          # skip a rebalance that moves < 8% of equity in total
MIN_ADJUST = 0.004   # ignore per-symbol adjustments under 0.4% of equity
MAX_SLIPPAGE_BPS = 250
DD_BRAKE = 0.18
DD_BRAKE_EXPOSURE = 0.25


class Strategy:
    def __init__(self):
        self.closes = {}        # symbol -> list of closes (floats, ratio only)
        self.pending = None     # target weights awaiting next-bar buys
        self.peak_equity = 0
        self.orders_sent = 0

    # -- signal ---------------------------------------------------------
    def _scores(self, symbols):
        scores = {}
        vols = {}
        for sym in symbols:
            hist = self.closes.get(sym, [])
            rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist))]
            if not rets:
                scores[sym] = 0.0
                vols[sym] = 0.0
                continue
            parts = []
            for look in LOOKBACKS:
                window = rets[-look:]
                parts.append(sum(window) / math.sqrt(len(window)))
            scores[sym] = sum(parts) / len(parts)
            tail = rets[-24:]
            mean = sum(tail) / len(tail)
            vols[sym] = math.sqrt(sum((r - mean) ** 2 for r in tail) / len(tail))
        market = statistics.median(scores.values())
        ranked_vol = sorted(symbols, key=lambda s: vols[s])
        vol_rank = {s: (i / max(1, len(symbols) - 1) - 0.5) for i, s in enumerate(ranked_vol)}
        sign = 1.0 if market > 0 else -1.0
        for sym in symbols:
            scores[sym] += BETA_TILT * sign * vol_rank[sym] * 0.01
        return scores, market

    def target_weights(self, symbols):
        longest = max((len(self.closes.get(s, [])) for s in symbols), default=0)
        if longest <= 6:  # not enough history to rank: diversified probe
            return {s: INIT_EXPOSURE / len(symbols) for s in symbols}
        scores, market = self._scores(symbols)
        exposure = BASE_EXPOSURE + EXPOSURE_SLOPE * market * 100.0
        exposure = max(0.0, min(1.0, exposure))
        ranked = sorted(symbols, key=lambda s: (-scores[s], s))
        picks = [s for s in ranked[:TOP_K] if scores[s] > SCORE_FLOOR]
        if not picks:
            picks = [ranked[0]]
            exposure = min(exposure, DEFENSIVE_EXPOSURE)
        raw = {s: math.exp(SOFTMAX_TILT * (scores[s] - scores[picks[-1]]) * 100.0)
               for s in picks}
        total = sum(raw.values())
        return {s: min(MAX_WEIGHT, exposure * raw[s] / total) for s in picks}

    # -- order construction ---------------------------------------------
    def _orders_to(self, state, targets, buys_only=False):
        equity = state.equity
        if equity <= 0:
            return []
        current = {}
        for sym, held in state.positions.items():
            current[sym] = state.value(sym, held.qty) / equity
        symbols = sorted(set(current) | set(targets))
        sells, buys = [], []
        cash = state.cash
        for sym in symbols:
            delta = targets.get(sym, 0.0) - current.get(sym, 0.0)
            if abs(delta) < MIN_ADJUST:
                continue
            if delta < 0 and not buys_only:
                held = state.positions.get(sym)
                if held is None or held.qty <= 0:
                    continue
                frac = min(1.0, -delta / current[sym]) if current[sym] > 0 else 1.0
                qty = int(held.qty * frac)
                if qty > 0:
                    sells.append({"side": "sell", "symbol": sym, "qty": qty,
                                  "max_slippage_bps": MAX_SLIPPAGE_BPS})
            elif delta > 0:
                notional = int(delta * equity)
                notional = min(notional, cash, state.weight_room(sym))
                if notional >= 1_000_000:  # harness minimum notional ($1)
                    buys.append({"side": "buy", "symbol": sym,
                                 "notional_quote_units": notional,
                                 "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    cash -= notional
        orders = sells + buys
        self.orders_sent += len(orders)
        return orders, bool(sells)

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
        self.peak_equity = max(self.peak_equity, state.equity)
        if state.warming_up:
            return []
        trade_seq = state.seq - state.warmup_bars
        symbols = [s["symbol"] for s in state.hello["symbols"]]

        if self.pending is not None:
            targets, self.pending = self.pending, None
            orders, _ = self._orders_to(state, targets, buys_only=True)
            return orders
        if trade_seq % REBALANCE_EVERY != 0:
            return []

        targets = self.target_weights(symbols)
        if self.peak_equity and state.equity < (1.0 - DD_BRAKE) * self.peak_equity:
            scale = DD_BRAKE_EXPOSURE / max(sum(targets.values()), 1e-9)
            if scale < 1.0:
                targets = {s: w * scale for s, w in targets.items()}

        equity = state.equity
        current = {sym: state.value(sym, held.qty) / equity
                   for sym, held in state.positions.items()} if equity else {}
        drift = sum(abs(targets.get(s, 0.0) - current.get(s, 0.0))
                    for s in set(targets) | set(current))
        if drift < BAND and trade_seq > 0:
            return []
        orders, sold = self._orders_to(state, targets)
        if sold:
            # Proceeds land at the next open; top up to target next bar.
            self.pending = targets
        return orders


def main():
    import makefun_bars

    strategy = Strategy()
    makefun_bars.run(strategy.on_batch)


if __name__ == "__main__":
    main()
