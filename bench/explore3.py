"""Round 3: diagnose the QQQX leak in the pyramid family and test fixes:
strict new highs (flat bars must not re-trigger adds), minimum progress
between adds, and a range filter (only trade assets whose recent range can
cover the ~42 bps round-trip cost).
"""
import sim
from explore2 import make_pyramid, grade

BPS = 10000


def diag_qqqx():
    bars = sim.load_bars()
    # Re-run P1, dump every QQQX fill.
    bot_fn = make_pyramid()
    eng = sim.Engine(bars, bot_fn)
    m = eng.run()
    print("P1 total:", sim.fmt(m))
    print("QQQX fills (seq, side, price, qty, notional/fee):")
    for (seq, orders) in eng.action_log:
        pass
    # fills are in state; re-derive from engine internals: use a fresh bot
    # wrapped to record its fills.
    rec = []
    bot_fn2 = make_pyramid()

    def wrap(state):
        for f in state["fills"]:
            if f["symbol"] == "QQQX":
                rec.append((state["seq"], f["side"], f["status"],
                            f.get("reason"), f["price"], f["qty"],
                            f["notional_quote_units"]))
        return bot_fn2(state)

    eng2 = sim.Engine(bars, wrap)
    eng2.run()
    for r in rec:
        print("  ", r)
    print("QQQX fills:", len(rec))
    # QQQX 240-bar range profile
    h = [b["c"] for b in bars["QQQX"]]
    import statistics
    rng = [(max(h[i - 240:i]) - min(h[i - 240:i])) * BPS // h[i]
           for i in range(240, 1440, 60)]
    print("QQQX 240-bar range (bps, hourly):", rng)
    h2 = [b["c"] for b in bars["NVDAX"]]
    rng2 = [(max(h2[i - 240:i]) - min(h2[i - 240:i])) * BPS // h2[i]
            for i in range(240, 1440, 60)]
    print("NVDAX 240-bar range (bps, hourly):", rng2)


if __name__ == "__main__":
    diag_qqqx()
