"""Validation bots for bench/sim.py, written from the RULES.txt descriptions
of the house baselines (NOT copied from baselines/*). Used only to prove the
simulator reproduces grade-local exactly. Never shipped in the entry.
"""
from fractions import Fraction

from sim import SYMBOLS, MIN_NOTIONAL


def make_bnh():
    state = {"done": False}

    def bot(s):
        if state["done"]:
            return []
        priced = [sym for sym in SYMBOLS if s["closes"][sym] is not None]
        if not priced:
            return []
        state["done"] = True
        n = min(len(priced), 10, 16)
        even = s["cash"] // n
        by_weight = (5000 * s["equity"]) // 10000
        sl = even if even < by_weight else by_weight
        if sl == 0 or sl < MIN_NOTIONAL:
            return []
        return [{"side": "buy", "symbol": sym,
                 "notional_quote_units": sl, "max_slippage_bps": 10000}
                for sym in priced[:n]]
    return bot


def make_momentum():
    """Top-3 trailing-24-bar return, rebalance every 24 bars starting batch 24.
    Exact behaviour per the baseline's documented rules: sells go out on the
    rebalance bar and the buys follow on the NEXT batch (proceeds in cash);
    buys split cash evenly over the newcomers only, each capped at 50% of
    equity (caps.max_weight_bps); ties by symbol order."""
    closes_hist = {s: [] for s in SYMBOLS}
    entering = [None]
    next_reb = [24]

    def ret24(sym, seq):
        h = closes_hist[sym]
        if len(h) <= seq or len(h) <= seq - 24:
            return None
        now, then = h[seq], h[seq - 24]
        if now is None or then is None:
            return None
        return (now, then)

    def bot(s):
        for sym in SYMBOLS:
            closes_hist[sym].append(s["closes"][sym])
        if entering[0] is not None:
            want = entering[0]
            entering[0] = None
            held = {sym for sym in SYMBOLS if s["positions"][sym][0] > 0}
            coming = [sym for sym in want if sym not in held][:3 - len(held)]
            if not coming:
                return []
            sl = s["cash"] // len(coming)
            cap = (5000 * s["equity"]) // 10000
            if sl > cap:
                sl = cap
            if sl < MIN_NOTIONAL:
                return []
            return [{"side": "buy", "symbol": sym,
                     "notional_quote_units": sl, "max_slippage_bps": 10000}
                    for sym in coming]
        if s["seq"] < next_reb[0]:
            return []
        next_reb[0] = s["seq"] + 24
        ranked = []
        for sym in SYMBOLS:
            r = ret24(sym, s["seq"])
            if r is not None:
                ranked.append((sym, Fraction(r[0], r[1])))
        ranked.sort(key=lambda x: x[0])          # ties keep symbol order
        ranked.sort(key=lambda x: x[1], reverse=True)
        want = [sym for sym, _ in ranked[:3]]
        held = {sym for sym in SYMBOLS if s["positions"][sym][0] > 0}
        sells = [{"side": "sell", "symbol": sym,
                  "qty": s["positions"][sym][0], "max_slippage_bps": 10000}
                 for sym in sorted(held - set(want))]
        if not sells:
            coming = [sym for sym in want if sym not in held][:3 - len(held)]
            if not coming:
                return []
            sl = s["cash"] // len(coming)
            cap = (5000 * s["equity"]) // 10000
            if sl > cap:
                sl = cap
            if sl < MIN_NOTIONAL:
                return []
            return [{"side": "buy", "symbol": sym,
                     "notional_quote_units": sl, "max_slippage_bps": 10000}
                    for sym in coming]
        entering[0] = want
        return sells
    return bot
