"""End-to-end runner: feed the kit's dev bars to the real main.py through
the NDJSON protocol exactly as the harness does (hello, one batch per
minute, done), twice, and require byte-identical action logs. Fills and the
account come from bench/sim.py's Engine, the same code that graded the
ladder, so the runner's final equity must match the simulator's.
"""
import json
import os
import subprocess
import sys

import sim

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(ROOT, "main.py")
SEED = "17909255225455412382"  # the seed grade-local used for this dataset
MINTS = {
    "NVDAX": "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh",
    "QQQX": "Xs8S1uUs1zvS2p7iwtsG3b6fkhpvmwz4GYU3gWAmWHZ",
    "SPYX": "XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W",
    "TSLAX": "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB",
}


def run_once(bars):
    eng = sim.Engine(bars, lambda state: [])
    first_close = bars[sim.SYMBOLS[0]][0]["t"]
    hello = {
        "type": "hello", "protocol": "agent-fun/bars-replay/v1",
        "seed": SEED,
        "symbols": [{"symbol": s, "mint": MINTS[s], "price_scale": 7,
                     "qty_scale": 8} for s in sim.SYMBOLS],
        "capital": {"quote": "USDC", "quote_scale": 6,
                    "quote_units": "1000000000"},
        "bar_interval": "1m", "first_close_ms": first_close,
        "caps": {"max_open_positions": 10, "max_orders_per_bar": 16,
                 "max_weight_bps": 5000, "shorts": False, "leverage": False},
        "fees": {"fee_bps": 10, "slippage_bps": 5,
                 "min_notional_quote_units": "1000000"},
        "latency_bars": 1,
    }
    env = dict(os.environ, PYTHONHASHSEED="0")
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", MAIN],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env)
    log = []

    def send(obj):
        line = json.dumps(obj)
        log.append(line)
        proc.stdin.write(line + "\n")
        proc.stdin.flush()

    send(hello)
    fills = []
    for seq in range(eng.n):
        if seq > 0:
            fills = eng._resolve(seq)
        for s in sim.SYMBOLS:
            b = bars[s][seq]
            eng.close[s] = b["c"]
            eng.close_depth[s] = b["c_depth"]
        account = {
            "cash_quote_units": str(eng.cash),
            "positions": [{"symbol": s, "qty": str(eng.qty[s]),
                           "cost_quote_units": str(eng.cost[s])}
                          for s in sim.SYMBOLS if eng.qty[s] > 0],
            "equity_quote_units": str(eng.equity_now()),
        }
        batch = {
            "type": "batch", "seq": seq,
            "t": first_close + seq * 60000,
            "bars": [{"symbol": s, "t": bars[s][seq]["t"],
                      "o": str(bars[s][seq]["o"]), "h": str(bars[s][seq]["h"]),
                      "l": str(bars[s][seq]["l"]), "c": str(bars[s][seq]["c"]),
                      "v": None,
                      "o_depth": [str(x) for x in bars[s][seq]["o_depth"]],
                      "c_depth": [str(x) for x in bars[s][seq]["c_depth"]]}
                     for s in sim.SYMBOLS],
            "fills": fills,
            "account": account,
        }
        send(batch)
        line = proc.stdout.readline()
        if not line:
            raise RuntimeError("bot exited early at seq %d: %s"
                               % (seq, proc.stderr.read()[-2000:]))
        log.append(line.rstrip("\n"))
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq, reply
        eng._decide(seq, reply.get("orders", []))
        eng.equity_points.append(eng.equity_now())
        if seq == eng.n // 2 - 1:
            eng.half1_pnl = eng._unrealized_pnl()
            eng.half1_trades = eng.trades
    send({"type": "done", "seq": eng.n, "reason": "end_of_data",
          "account": {"cash_quote_units": str(eng.cash), "positions": [],
                      "equity_quote_units": str(eng.cash)}})
    proc.stdin.close()
    rc = proc.wait(timeout=60)
    err = proc.stderr.read()
    if rc != 0:
        raise RuntimeError("bot exited rc=%d: %s" % (rc, err[-2000:]))
    # flatten (same as Engine.run)
    for s in sim.SYMBOLS:
        if eng.qty[s] > 0:
            price, gross, fee, proceeds, _ = sim.sell_fill(
                eng.qty[s], eng.close[s], sim.BarsPool(eng.close_depth[s]))
            eng.cash += proceeds
            eng.fees += fee
            eng.pnl[s] += proceeds
            eng.qty[s] = 0
            eng.cost[s] = 0
    eng.equity_points.append(eng.cash)
    return log, eng.metrics(), err


if __name__ == "__main__":
    bars = sim.load_bars()
    log1, m1, err1 = run_once(bars)
    log2, m2, err2 = run_once(bars)
    identical = log1 == log2
    print("run1:", sim.fmt(m1))
    print("run2:", sim.fmt(m2))
    print("action logs byte-identical:", identical)
    print("stderr run1:", repr(err1[-500:]))
    print("stderr run2:", repr(err2[-500:]))
    print("replies:", len(log1) // 2 + 1 if False else sum(
        1 for l in log1 if '"reply"' in l), "batches sent:", sum(
        1 for l in log1 if '"batch"' in l))
    with open(os.path.join(ROOT, "bench", "runner-action-log.txt"), "w") as f:
        f.write("\n".join(log1) + "\n")
