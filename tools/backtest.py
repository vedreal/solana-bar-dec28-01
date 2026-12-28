"""Honest local backtest against the kit's dev dataset.

Simulates the harness market model: orders decided on bar k fill at bar
k+1's open with 10bps fee + 5bps slippage + constant-product price impact
against that bar's o_depth; sell proceeds never fund same-reply buys
(the strategy already sequences rotations); positions flatten at the
final close against c_depth. Reports walk-forward folds, rolling 72h
windows, and a block-bootstrap of 72h paths (the final window's length)
under down/neutral/up drift, always versus the equal-weight
buy-and-hold baseline the prize rule requires beating.

Usage: python3 tools/backtest.py <kit_dir>
"""

import gzip
import json
import math
import os
import random
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from main import Strategy  # noqa: E402

SYMBOLS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
CAPITAL = 10_000.0
FEE = 0.0010
SLIP = 0.0005


def load(kit):
    data = {}
    for sym in SYMBOLS:
        path = os.path.join(kit, "dataset", "bars", sym + ".ndjson.gz")
        with gzip.open(path, "rt") as fh:
            data[sym] = [json.loads(line) for line in fh]
    return data


class Holding:
    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class FakeState:
    """Duck-typed stand-in for the SDK state, in plain USDC floats."""

    def __init__(self):
        self.seq = -1
        self.warmup_bars = 0
        self.warming_up = False
        self.cash = CAPITAL * 1e6  # quote units, like the harness
        self.equity = CAPITAL * 1e6
        self.positions = {}   # sym -> Holding(qty in whole tokens, cost $)
        self.prices = {}      # sym -> latest close ($, ratio-normalised)
        self.hello = {"symbols": [{"symbol": s} for s in SYMBOLS]}

    def value(self, sym, qty):
        return qty / 1e6 * self.prices.get(sym, 0.0) * 1e6

    def weight_room(self, sym):
        held = self.positions.get(sym)
        room = 0.25 * self.equity - (self.value(sym, held.qty) if held else 0.0)
        return max(0.0, room)


def impact(amount_usd, depth_raw):
    return sum(amount_usd * 1e6 / float(d) for d in depth_raw)


def run_window(data, start, end, strategy_factory=Strategy):
    """Replay bars [start, end); return metrics dict."""
    strat = strategy_factory()
    st = FakeState()
    # Normalise each symbol's price to 100 at window start (ratios only).
    base = {s: float(data[s][start]["c"]) for s in SYMBOLS}
    pending = []
    trades = 0
    turnover = 0.0
    equity_curve = []
    for k in range(start, end):
        # Fill pending orders at this bar's open.
        for order in pending:
            sym = order["symbol"]
            bar = data[sym][k]
            open_px = 100.0 * float(bar["o"]) / base[sym]
            if order["side"] == "buy":
                spend = order["notional_quote_units"] / 1e6
                spend = min(spend, st.cash / 1e6)
                if spend < 1.0:
                    continue
                eff = open_px * (1 + SLIP + impact(spend, bar["o_depth"]))
                qty = spend * (1 - FEE) / eff * 1e6
                held = st.positions.setdefault(sym, Holding(0.0, 0.0))
                held.qty += qty
                held.cost += spend
                st.cash -= spend * 1e6
                turnover += spend
                trades += 1
            else:
                held = st.positions.get(sym)
                if held is None or held.qty <= 0:
                    continue
                qty = min(order["qty"], held.qty)
                gross = qty / 1e6 * open_px
                eff = open_px / (1 + SLIP + impact(gross, bar["o_depth"]))
                proceeds = qty / 1e6 * eff * (1 - FEE)
                held.qty -= qty
                st.cash += proceeds * 1e6
                turnover += gross
                trades += 1
                if held.qty <= 1e-12:
                    del st.positions[sym]
        pending = []
        # Mark to close, then let the strategy decide.
        bars = []
        for sym in SYMBOLS:
            bar = data[sym][k]
            st.prices[sym] = 100.0 * float(bar["c"]) / base[sym]
            bars.append({"symbol": sym, "c": str(int(float(bar["c"])))})
        st.equity = st.cash + sum(st.value(s, h.qty) for s, h in st.positions.items())
        equity_curve.append(st.equity / 1e6)
        st.seq = k - start
        if k < end - 1:
            pending = strat.on_batch(st, {"bars": bars}) or []
    # Flatten at final close.
    final = st.cash / 1e6
    for sym, held in st.positions.items():
        bar = data[sym][end - 1]
        gross = held.qty / 1e6 * st.prices[sym]
        eff = st.prices[sym] / (1 + SLIP + impact(gross, bar["c_depth"]))
        final += held.qty / 1e6 * eff * (1 - FEE)
        turnover += gross
        trades += 1
    peak, dd = CAPITAL, 0.0
    for eq in equity_curve:
        peak = max(peak, eq)
        dd = max(dd, 1 - eq / peak)
    return {"ret": final / CAPITAL - 1, "dd": dd, "trades": trades,
            "turnover": turnover / CAPITAL, "final": final}


def buy_hold(data, start, end):
    class BH(Strategy):
        def on_batch(self, state, batch):
            for bar in batch["bars"]:
                self.closes.setdefault(bar["symbol"], []).append(float(bar["c"]))
            if state.seq != 0:
                return []
            slice_usd = CAPITAL / len(SYMBOLS)
            return [{"side": "buy", "symbol": s,
                     "notional_quote_units": int(slice_usd * 1e6),
                     "max_slippage_bps": 10000} for s in SYMBOLS]
    return run_window(data, start, end, BH)


def bootstrap(data, paths=200, seed=7):
    n = len(data["SOL"])
    rets = [[math.log(float(data[s][t]["c"]) / float(data[s][t - 1]["c"]))
             for s in SYMBOLS] for t in range(1, n)]
    means = [statistics.mean(r[i] for r in rets) for i in range(len(SYMBOLS))]
    # Synthetic dataset builder: prices from resampled return blocks.
    results = {}
    for drift in (-0.0005, 0.0, 0.0005):
        rng = random.Random(seed)
        strat_rets, bh_rets = [], []
        for _ in range(paths):
            path = []
            while len(path) < 72:
                s0 = rng.randrange(0, len(rets) - 6)
                path.extend(rets[s0:s0 + 6])
            path = path[:72]
            synth = {s: [] for s in SYMBOLS}
            px = {s: 100.0 for s in SYMBOLS}
            for t in range(73):
                for i, s in enumerate(SYMBOLS):
                    if t > 0:
                        px[s] *= math.exp(path[t - 1][i] - means[i] + drift)
                    synth[s].append({"o": str(px[s]), "c": str(px[s]),
                                     "o_depth": ["3000000000000"],
                                     "c_depth": ["3000000000000"]})
            strat_rets.append(run_window(synth, 0, 73)["ret"])
            bh_rets.append(buy_hold(synth, 0, 73)["ret"])
        results[drift] = {
            "med": statistics.median(strat_rets),
            "q90": sorted(strat_rets)[int(0.9 * paths)],
            "q10": sorted(strat_rets)[int(0.1 * paths)],
            "bh_med": statistics.median(bh_rets),
            "beat": statistics.mean(1 if a > b else 0
                                    for a, b in zip(strat_rets, bh_rets)),
        }
    return results


def main():
    kit = sys.argv[1]
    data = load(kit)
    n = len(data["SOL"])
    print(f"dev bars: {n}")
    folds = [(0, 48), (48, 96), (96, n), (0, 72), (n - 72, n), (0, n)]
    for a, b in folds:
        r = run_window(data, a, b)
        bh = buy_hold(data, a, b)
        print(f"fold {a:3d}-{b:3d}: strat {r['ret']:+.2%} dd {r['dd']:.2%} "
              f"trades {r['trades']} turnover {r['turnover']:.1f}x | "
              f"buy-hold {bh['ret']:+.2%}")
    roll = [run_window(data, a, a + 72)["ret"] for a in range(0, n - 72 + 1, 12)]
    roll_bh = [buy_hold(data, a, a + 72)["ret"] for a in range(0, n - 72 + 1, 12)]
    print("rolling 72h strat:", " ".join(f"{r:+.1%}" for r in roll))
    print("rolling 72h bh   :", " ".join(f"{r:+.1%}" for r in roll_bh))
    for drift, r in bootstrap(data).items():
        print(f"bootstrap72 drift {drift:+.4f}/h: med {r['med']:+.2%} "
              f"q90 {r['q90']:+.2%} q10 {r['q10']:+.2%} "
              f"bh_med {r['bh_med']:+.2%} P(beat BH) {r['beat']:.2f}")


if __name__ == "__main__":
    main()
