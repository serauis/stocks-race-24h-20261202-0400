"""Strategy ladder for stocks-race-24h: grade variants of main.py's Bot on
the dev window with the validated exact-fill simulator (bench/sim.py).

Each variant is a CONFIG override. The adapter feeds the sim's batches
through the SAME Bot class main.py ships, so ladder numbers are the bot's
numbers, not a re-implementation.
"""
import importlib.util

import sim

ROOT = sim.os.path.dirname(sim.os.path.dirname(sim.os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("entry_main",
                                              sim.os.path.join(ROOT, "main.py"))
main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(main)


def make_bot(cfg):
    bot = main.Bot(cfg=cfg)

    def run(state):
        seq = state["seq"]
        for sym in sim.SYMBOLS:
            bot.per[sym].observe(state["closes"][sym])
        bot.apply_fills(state["fills"])
        account = {"cash": state["cash"], "equity": state["equity"]}
        for sym in sim.SYMBOLS:
            account[sym] = state["positions"][sym]
        return bot.decide(seq, account, state["closes"])
    return run


def grade(cfg, bars, label=""):
    eng = sim.Engine(bars, make_bot(cfg))
    m = eng.run()
    per = " ".join("%s:%+d" % (s, m["per_symbol"][s]) for s in sim.SYMBOLS)
    print("%-28s %s  | %s" % (label, sim.fmt(m), per))
    return m


VARIANTS = [
    ("U3 chosen (gate240>50 rec120>0)",
     {}),
    ("U3 tp90", {"take_profit_bps": 90}),
    ("U3 tp110", {"take_profit_bps": 110}),
    ("U3 trail90", {"trail_bps": 90}),
    ("U3 trail110", {"trail_bps": 110}),
    ("U3 gate25", {"gate_bps": 25}),
    ("U3 gate75", {"gate_bps": 75}),
    ("U3 recent60", {"recent_bars": 60}),
    ("U3 recent240", {"recent_bars": 240}),
    ("U3 slice1500", {"slice_bps": 1500}),
    ("U3 slice1000", {"slice_bps": 1000}),
    ("U3 max3", {"max_slices": 3}),
    ("U3 gap15", {"add_gap_bars": 15}),
    ("U3 cooldown30", {"cooldown_bars": 30}),
]

if __name__ == "__main__":
    bars = sim.load_bars()
    print("baseline buy-and-hold: net +1.959454 USD, 4 trades, DD 1.477%")
    for label, over in VARIANTS:
        cfg = dict(main.CONFIG)
        cfg.update(over)
        grade(cfg, bars, label)
    print("--- stress: chosen config ---")
    rev = {s: list(reversed(bars[s])) for s in sim.SYMBOLS}
    grade(dict(main.CONFIG), rev, "U3 reversed window")
    h1 = {s: bars[s][:720] for s in sim.SYMBOLS}
    grade(dict(main.CONFIG), h1, "U3 half1-only")
    h2 = {s: bars[s][720:] for s in sim.SYMBOLS}
    grade(dict(main.CONFIG), h2, "U3 half2-only")
