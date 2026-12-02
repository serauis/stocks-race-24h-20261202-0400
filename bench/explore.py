"""Offline family exploration (bench only, not shipped): quick bot closures
graded by the validated simulator, to find which rule family has edge on
this window before revising main.py.
"""
import sim

BPS = 10000


def _hist():
    return {s: [] for s in sim.SYMBOLS}


def _ret(h, n):
    if len(h) <= n:
        return None
    return (h[-1] - h[-1 - n]) * BPS // h[-1 - n]


def _ema(h, n, prev):
    if prev is None:
        return float(h[-1])
    k = 2.0 / (n + 1)
    return prev + k * (h[-1] - prev)


def make_hourly_momentum(enter_bps=100, trail_bps=150, slice_bps=2500):
    """Enter when the 60-bar return tops enter_bps; exit on trailing stop
    or when the 60-bar return turns negative."""
    h = _hist()
    peak = {s: 0 for s in sim.SYMBOLS}
    cool = {s: -1 for s in sim.SYMBOLS}

    def bot(s):
        for sym in sim.SYMBOLS:
            h[sym].append(s["closes"][sym])
        orders = []
        cash = s["cash"]
        for sym in sim.SYMBOLS:
            qty, _ = s["positions"][sym]
            close = s["closes"][sym]
            if qty > 0 and close > peak[sym]:
                peak[sym] = close
            r60 = _ret(h[sym], 60)
            if qty > 0:
                if (peak[sym] and close * BPS < peak[sym] * (BPS - trail_bps)) \
                        or (r60 is not None and r60 < 0):
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + 30
            elif r60 is not None and r60 > enter_bps \
                    and s["seq"] >= cool[sym]:
                size = min(slice_bps * s["equity"] // BPS, cash)
                if size >= 1000000:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": size,
                                   "max_slippage_bps": 500})
                    cash -= size
                    peak[sym] = close
        return orders
    return bot


def make_breakout(high_bars=120, trail_bps=150, tp_bps=200, slice_bps=2500,
                  cooldown=30):
    """Enter on a new N-bar high; exit on trailing stop or take-profit."""
    h = _hist()
    peak = {s: 0 for s in sim.SYMBOLS}
    entry = {s: 0 for s in sim.SYMBOLS}
    cool = {s: -1 for s in sim.SYMBOLS}

    def bot(s):
        for sym in sim.SYMBOLS:
            h[sym].append(s["closes"][sym])
        orders = []
        cash = s["cash"]
        for sym in sim.SYMBOLS:
            qty, _ = s["positions"][sym]
            close = s["closes"][sym]
            hh = h[sym]
            if qty > 0 and close > peak[sym]:
                peak[sym] = close
            if qty > 0:
                if peak[sym] and close * BPS < peak[sym] * (BPS - trail_bps):
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + cooldown
                elif entry[sym] and close * BPS >= entry[sym] * (BPS + tp_bps):
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + cooldown
            elif len(hh) > high_bars and s["seq"] >= cool[sym] \
                    and close == max(hh[-high_bars:]):
                size = min(slice_bps * s["equity"] // BPS, cash)
                if size >= 1000000:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": size,
                                   "max_slippage_bps": 500})
                    cash -= size
                    peak[sym] = close
                    entry[sym] = close
        return orders
    return bot


def make_dip_uptrend(dip_bps=50, tp_bps=100, trail_bps=100, trend_bars=240,
                     trend_bps=50, slice_bps=2500, cooldown=15):
    """Buy a dip below the 60-bar high while the long return is positive
    and the bar closes up; peel at +tp or on the trailing stop."""
    h = _hist()
    peak = {s: 0 for s in sim.SYMBOLS}
    entry = {s: 0 for s in sim.SYMBOLS}
    cool = {s: -1 for s in sim.SYMBOLS}

    def bot(s):
        for sym in sim.SYMBOLS:
            h[sym].append(s["closes"][sym])
        orders = []
        cash = s["cash"]
        for sym in sim.SYMBOLS:
            qty, _ = s["positions"][sym]
            close = s["closes"][sym]
            hh = h[sym]
            if qty > 0 and close > peak[sym]:
                peak[sym] = close
            if qty > 0:
                if peak[sym] and close * BPS < peak[sym] * (BPS - trail_bps):
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + cooldown
                elif entry[sym] and close * BPS >= entry[sym] * (BPS + tp_bps):
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + cooldown
            elif len(hh) > trend_bars and s["seq"] >= cool[sym]:
                rlong = _ret(hh, trend_bars)
                high60 = max(hh[-60:])
                prev = hh[-2] if len(hh) >= 2 else close
                if (rlong is not None and rlong > trend_bps
                        and close * BPS < high60 * (BPS - dip_bps)
                        and close > prev):
                    size = min(slice_bps * s["equity"] // BPS, cash)
                    if size >= 1000000:
                        orders.append({"side": "buy", "symbol": sym,
                                       "notional_quote_units": size,
                                       "max_slippage_bps": 500})
                        cash -= size
                        peak[sym] = close
                        entry[sym] = close
        return orders
    return bot


def grade(bot_fn, bars, label):
    m = sim.Engine(bars, bot_fn).run()
    per = " ".join("%s:%+d" % (s, m["per_symbol"][s]) for s in sim.SYMBOLS)
    print("%-40s %s  | %s" % (label, sim.fmt(m), per))
    return m


if __name__ == "__main__":
    bars = sim.load_bars()
    grade(make_hourly_momentum(100, 150), bars, "E1 hourly-mom +100bp trail150")
    grade(make_hourly_momentum(50, 150), bars, "E1b hourly-mom +50bp trail150")
    grade(make_hourly_momentum(150, 200), bars, "E1c hourly-mom +150bp trail200")
    grade(make_breakout(120, 150, 200), bars, "E2 breakout120 trail150 tp200")
    grade(make_breakout(60, 150, 150), bars, "E2b breakout60 trail150 tp150")
    grade(make_breakout(240, 200, 300), bars, "E2c breakout240 trail200 tp300")
    grade(make_dip_uptrend(50, 100, 100), bars, "E3 dip50 tp100 trail100")
    grade(make_dip_uptrend(30, 75, 75), bars, "E3b dip30 tp75 trail75")
    grade(make_dip_uptrend(80, 150, 150), bars, "E3c dip80 tp150 trail150")
    grade(make_dip_uptrend(50, 75, 200, trend_bps=0), bars, "E3d dip50 tp75 trail200 tr0")
