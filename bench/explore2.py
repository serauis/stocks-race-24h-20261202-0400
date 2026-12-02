"""Exploration round 2: slice-pyramid inside a long-trend gate. The gate
(ret240 > threshold) keeps the bot out of the half-2 fade on any window;
inside the gate, small slices are bought on new highs / dips and peeled at
a target, so trade count accumulates during the rally leg.
"""
import sim

BPS = 10000


def make_pyramid(gate_bars=240, gate_bps=50, slice_bps=1250, max_slices=4,
                 add_gap=10, tp_bps=100, trail_bps=150, dip_bps=0,
                 exit_on_gate_down=True, range_bps=0, add_progress_bps=0,
                 fade_bars=0, fade_bps=0, recent_bars=0, recent_bps=0):
    h = {s: [] for s in sim.SYMBOLS}
    peak = {s: 0 for s in sim.SYMBOLS}
    slices = {s: [] for s in sim.SYMBOLS}  # [qty, fill_price]
    last_add = {s: -10 ** 9 for s in sim.SYMBOLS}
    last_add_price = {s: 0 for s in sim.SYMBOLS}
    cool = {s: -1 for s in sim.SYMBOLS}

    def ret(hh, n):
        if len(hh) <= n:
            return None
        return (hh[-1] - hh[-1 - n]) * BPS // hh[-1 - n]

    def rng(hh, n):
        if len(hh) < n:
            return 0
        w = hh[-n:]
        return (max(w) - min(w)) * BPS // hh[-1]

    def bot(s):
        for sym in sim.SYMBOLS:
            h[sym].append(s["closes"][sym])
        # reconcile slice book from fills
        for f in s["fills"]:
            if f["status"] != "filled":
                continue
            sym = f["symbol"]
            if f["side"] == "buy":
                slices[sym].append([int(f["qty"]), int(f["price"])])
            else:
                qty = int(f["qty"])
                while qty > 0 and slices[sym]:
                    take = min(qty, slices[sym][0][0])
                    slices[sym][0][0] -= take
                    if slices[sym][0][0] == 0:
                        slices[sym].pop(0)
                    qty -= take
        orders = []
        cash = s["cash"]
        for sym in sim.SYMBOLS:
            qty, _ = s["positions"][sym]
            close = s["closes"][sym]
            hh = h[sym]
            if qty > 0 and close > peak[sym]:
                peak[sym] = close
            gate = ret(hh, gate_bars)
            gate_up = gate is not None and gate > gate_bps
            ranged = range_bps == 0 or rng(hh, 240) > range_bps
            recent_ok = (recent_bars == 0 or
                         (lambda r: r is not None and r > recent_bps)(
                             ret(hh, recent_bars)))
            if qty > 0:
                trail_hit = (peak[sym] and
                             close * BPS < peak[sym] * (BPS - trail_bps))
                gate_down = (exit_on_gate_down and gate is not None
                             and gate < 0)
                fade_hit = (fade_bars > 0
                            and (lambda r: r is not None and r < -fade_bps)(
                                ret(hh, fade_bars)))
                if trail_hit or gate_down or fade_hit:
                    orders.append({"side": "sell", "symbol": sym, "qty": qty,
                                   "max_slippage_bps": 500})
                    cool[sym] = s["seq"] + 15
                    slices[sym] = []
                    peak[sym] = 0
                    continue
                peeled = False
                for sl in list(slices[sym]):
                    if sl[0] > 0 and (close - sl[1]) * BPS // sl[1] >= tp_bps:
                        orders.append({"side": "sell", "symbol": sym,
                                       "qty": sl[0],
                                       "max_slippage_bps": 500})
                        peeled = True
                        break
                if peeled:
                    continue
                # add a slice: new 30-bar high, or a dip with uptick
                new_high = len(hh) >= 30 and close == max(hh[-30:])
                progressed = (add_progress_bps == 0 or not last_add_price[sym]
                              or close * BPS >= last_add_price[sym]
                              * (BPS + add_progress_bps))
                dipped = (dip_bps > 0 and len(hh) >= 60
                          and close * BPS < max(hh[-60:]) * (BPS - dip_bps)
                          and len(hh) >= 2 and close > hh[-2])
                if (gate_up and ranged and recent_ok and len(slices[sym]) < max_slices
                        and s["seq"] - last_add[sym] >= add_gap
                        and progressed
                        and (new_high or dipped)):
                    room = slice_bps * s["equity"] // BPS
                    held = qty * close // 10 ** 9
                    wroom = 5000 * s["equity"] // BPS - held
                    size = min(room, wroom, cash)
                    if size >= 1000000:
                        orders.append({"side": "buy", "symbol": sym,
                                       "notional_quote_units": size,
                                       "max_slippage_bps": 500})
                        cash -= size
                        last_add[sym] = s["seq"]
                        last_add_price[sym] = close
                continue
            # flat: first slice needs the gate up + a trigger
            if not gate_up or not ranged or not recent_ok or s["seq"] < cool[sym]:
                continue
            new_high = len(hh) >= 30 and close == max(hh[-30:])
            dipped = (dip_bps > 0 and len(hh) >= 60
                      and close * BPS < max(hh[-60:]) * (BPS - dip_bps)
                      and len(hh) >= 2 and close > hh[-2])
            if new_high or dipped:
                size = min(slice_bps * s["equity"] // BPS, cash)
                if size >= 1000000:
                    orders.append({"side": "buy", "symbol": sym,
                                   "notional_quote_units": size,
                                   "max_slippage_bps": 500})
                    cash -= size
                    peak[sym] = close
                    last_add[sym] = s["seq"]
                    last_add_price[sym] = close
        return orders
    return bot


def grade(bot_fn, bars, label):
    m = sim.Engine(bars, bot_fn).run()
    per = " ".join("%s:%+d" % (s, m["per_symbol"][s]) for s in sim.SYMBOLS)
    print("%-44s %s  | %s" % (label, sim.fmt(m), per))
    return m


if __name__ == "__main__":
    bars = sim.load_bars()
    grade(make_pyramid(), bars, "P1 gate240>50 tp100 trail150 s12.5 x4")
    grade(make_pyramid(range_bps=100), bars, "Q1 P1 + range>100bp")
    grade(make_pyramid(range_bps=150), bars, "Q2 P1 + range>150bp")
    grade(make_pyramid(range_bps=120), bars, "Q3 P1 + range>120bp")
    grade(make_pyramid(add_progress_bps=50), bars, "Q4 P1 + addprog50")
    grade(make_pyramid(range_bps=120, add_progress_bps=50), bars,
          "Q5 P1 + range120 + addprog50")
    grade(make_pyramid(range_bps=120, tp_bps=75, trail_bps=100), bars,
          "Q6 range120 tp75 trail100")
    grade(make_pyramid(range_bps=120, tp_bps=150, trail_bps=200), bars,
          "Q7 range120 tp150 trail200")
    grade(make_pyramid(range_bps=120, gate_bps=0), bars,
          "Q8 range120 gate>0 tp100 trail150")
    grade(make_pyramid(range_bps=120, slice_bps=2500, max_slices=2), bars,
          "Q9 range120 s25 x2 tp100 trail150")
    grade(make_pyramid(range_bps=120, tp_bps=100, trail_bps=150,
                       exit_on_gate_down=False), bars,
          "Q10 range120 no-gate-exit")
    grade(make_pyramid(range_bps=120, dip_bps=50), bars,
          "Q11 range120 +dip50 tp100 trail150")
