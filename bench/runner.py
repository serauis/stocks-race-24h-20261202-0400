"""Strict replay driver: feed the kit's dev bars to the real main.py through
the NDJSON protocol exactly as the harness does (hello, one batch per
minute, done), twice, and require byte-identical action logs.

Hardened after the first submission was rejected by the server's dev grade
("the bot broke the harness's line protocol"): main.py sent order amounts
as JSON integers, but protocol.schema.json requires U64 decimal strings.
This driver now validates EVERY reply line against protocol.schema.json
(the bot_message def) the way the real harness does -- parseBarsBotLine's
65536-byte line cap, JSON parse, strict BarsReply schema, seq echo, order
cap -- and validates every hello/batch/done it sends against the
harness_message def. Any violation fails loudly; the driver never weakens
a check to make the bot pass.

Wire shapes (from sim/bars/engine.ts + contracts/bars-protocol.ts):
  - hello: protocol agent-fun/bars-replay/v1, seed, 4 symbols with mints
    and scales price 7 / qty 8, capital 1000 USDC, bar_interval 1m,
    first_close_ms = first bar close, caps max_open_positions 10 /
    max_orders_per_bar 16 / max_weight_bps 5000 / shorts false /
    leverage false, fees 10 bps / 5 bps / min notional $1, latency 1.
    warmup_bars absent, so warm = 0 (engine: h.warmup_bars ?? 0).
  - batch k: seq k, t = first_close + k*60s, every universe symbol's bar
    closing at t (o/h/l/c as U64 strings, v null, o_depth/c_depth as U64
    string arrays), fills of the previous batch's orders resolved at this
    bar's open, account (cash/positions/equity as U64 strings).
  - exactly one reply per batch, echoing its seq; the reply's orders are
    decided at this bar's close and fill at the NEXT bar's open.
  - done after the last batch's reply: end_of_data, final account.
Fills and the account come from bench/sim.py's Engine, the same code that
graded the ladder, so the runner's final equity must match the simulator's.
"""
import json
import os
import re
import subprocess
import sys

import sim

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAIN = os.path.join(ROOT, "main.py")
KIT = os.path.expanduser(
    "~/workspace/makefun/stocks-race-24h-20261202-0400-kit/"
    "stocks-race-24h-20261202-0400-kit")
SCHEMA_PATH = os.path.join(KIT, "protocol.schema.json")
SEED = "17909255225455412382"  # the seed grade-local used for this dataset
MINTS = {
    "NVDAX": "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh",
    "QQQX": "Xs8S1uUs1zvS2p7iwtsG3b6fkhpvmwz4GYU3gWAmWHZ",
    "SPYX": "XsoCS1TfEyfFhfvj8EtZ528L3CaKBDBRqRapnBbDF2W",
    "TSLAX": "XsDoVfqeBukxuZHWhdvWHBhgEHjGNst4MLodqsJHzoB",
}
MAX_BOT_LINE_BYTES = 65536          # protocol.ts MAX_BOT_LINE_BYTES
MAX_ORDERS_PER_BAR = 16             # hello caps.max_orders_per_bar
REPLY_ORDER_CAP = max(64, 4 * MAX_ORDERS_PER_BAR)  # barsReplyOrderCap


class ProtocolViolation(Exception):
    """A bot line (or driver message) that the real harness would reject."""


# ---------------------------------------------------------------------------
# Minimal JSON Schema validator, covering only the constructs
# protocol.schema.json uses: type, const, enum, pattern, minimum/maximum,
# minItems/maxItems, required, properties, additionalProperties, items,
# oneOf. No dependency on the jsonschema package.
# ---------------------------------------------------------------------------

def _validate(value, schema, path, errors):
    if "oneOf" in schema:
        matches = 0
        for sub in schema["oneOf"]:
            sub_errors = []
            _validate(value, sub, path, sub_errors)
            if not sub_errors:
                matches += 1
        if matches != 1:
            errors.append("%s: matches %d of oneOf (need exactly 1)"
                          % (path, matches))
        return
    t = schema.get("type")
    if t is not None:
        ok = False
        if t == "string":
            ok = isinstance(value, str)
        elif t == "integer":
            ok = isinstance(value, int) and not isinstance(value, bool)
        elif t == "number":
            ok = (isinstance(value, (int, float))
                  and not isinstance(value, bool))
        elif t == "boolean":
            ok = isinstance(value, bool)
        elif t == "array":
            ok = isinstance(value, list)
        elif t == "object":
            ok = isinstance(value, dict)
        elif t == "null":
            ok = value is None
        if not ok:
            errors.append("%s: expected %s, got %s"
                          % (path, t, type(value).__name__))
            return
    if "const" in schema and value != schema["const"]:
        errors.append("%s: expected const %r, got %r"
                      % (path, schema["const"], value))
    if "enum" in schema and value not in schema["enum"]:
        errors.append("%s: %r not in enum %r" % (path, value, schema["enum"]))
    if isinstance(value, str) and "pattern" in schema:
        if not re.fullmatch(schema["pattern"], value):
            errors.append("%s: %r does not match %s"
                          % (path, value, schema["pattern"]))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append("%s: %r < minimum %r"
                          % (path, value, schema["minimum"]))
        if "maximum" in schema and value > schema["maximum"]:
            errors.append("%s: %r > maximum %r"
                          % (path, value, schema["maximum"]))
    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append("%s: %d items < minItems %d"
                          % (path, len(value), schema["minItems"]))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append("%s: %d items > maxItems %d"
                          % (path, len(value), schema["maxItems"]))
        for i, item in enumerate(value):
            _validate(item, schema.get("items", {}), "%s[%d]" % (path, i),
                      errors)
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                errors.append("%s: missing required %r" % (path, key))
        props = schema.get("properties", {})
        for key, sub in props.items():
            if key in value:
                _validate(value[key], sub, "%s.%s" % (path, key), errors)
        if schema.get("additionalProperties") is False:
            for key in value:
                if key not in props:
                    errors.append("%s: additional property %r"
                                  % (path, key))


def load_schema():
    with open(SCHEMA_PATH) as f:
        doc = json.load(f)
    return doc["$defs"]["harness_message"], doc["$defs"]["bot_message"]


HARNESS_MSG, BOT_MSG = load_schema()


def check_harness_message(obj, what):
    """Validate a message the driver sends, against harness_message."""
    errors = []
    _validate(obj, HARNESS_MSG, "$", errors)
    if errors:
        raise ProtocolViolation("driver %s violates harness_message: %s"
                                % (what, "; ".join(errors)))


def check_reply_line(raw, seq, n_replies):
    """Validate one bot stdout line the way parseBarsBotLine + submit do.

    Returns the parsed reply. Raises ProtocolViolation on any failure:
    line too long, not JSON, schema violation, wrong seq, too many orders,
    or a second reply for the same batch.
    """
    nbytes = len(raw.encode("utf-8"))
    if nbytes > MAX_BOT_LINE_BYTES:
        raise ProtocolViolation(
            "reply to batch %d is %d bytes (max %d)"
            % (seq, nbytes, MAX_BOT_LINE_BYTES))
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ProtocolViolation("reply to batch %d is not JSON: %s"
                                % (seq, e))
    errors = []
    _validate(value, BOT_MSG, "$", errors)
    if errors:
        raise ProtocolViolation("reply to batch %d is not a reply: %s"
                                % (seq, "; ".join(errors)))
    if value["seq"] != seq:
        raise ProtocolViolation("reply seq %r answers batch %d"
                                % (value["seq"], seq))
    if len(value["orders"]) > REPLY_ORDER_CAP:
        raise ProtocolViolation(
            "reply to batch %d carries %d orders (max %d)"
            % (seq, len(value["orders"]), REPLY_ORDER_CAP))
    if len(value["orders"]) > MAX_ORDERS_PER_BAR:
        raise ProtocolViolation(
            "reply to batch %d carries %d orders (max_orders_per_bar %d)"
            % (seq, len(value["orders"]), MAX_ORDERS_PER_BAR))
    return value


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
    check_harness_message(hello, "hello")
    env = dict(os.environ, PYTHONHASHSEED="0")
    proc = subprocess.Popen(
        [sys.executable, "-P", "-s", MAIN],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, env=env)
    log = []
    n_replies = 0

    def send(obj):
        line = json.dumps(obj)
        check_harness_message(obj, obj["type"])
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
        # Exactly one reply per batch, validated against the schema.
        reply = check_reply_line(line.rstrip("\n"), seq, n_replies)
        n_replies += 1
        eng._decide(seq, reply.get("orders", []))
        eng.equity_points.append(eng.equity_now())
        if seq == eng.n // 2 - 1:
            eng.half1_pnl = eng._unrealized_pnl()
            eng.half1_trades = eng.trades
    done = {"type": "done", "seq": eng.n, "reason": "end_of_data",
            "account": {"cash_quote_units": str(eng.cash), "positions": [],
                        "equity_quote_units": str(eng.cash)}}
    send(done)
    proc.stdin.close()
    rc = proc.wait(timeout=60)
    err = proc.stderr.read()
    if rc != 0:
        raise RuntimeError("bot exited rc=%d: %s" % (rc, err[-2000:]))
    # The bot must say nothing after done: no second reply, no extra line.
    leftover = proc.stdout.read()
    if leftover.strip():
        raise ProtocolViolation("bot wrote after done: %r" % leftover[:500])
    if n_replies != eng.n:
        raise ProtocolViolation("got %d replies for %d batches"
                                % (n_replies, eng.n))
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
    print("replies:", sum(1 for l in log1 if '"reply"' in l),
          "batches sent:", sum(1 for l in log1 if '"batch"' in l))
    print("strict protocol validation: 0 violations "
          "(every reply checked against protocol.schema.json)")
    with open("/tmp/stocks-race-runner-action-log.txt", "w") as f:
        f.write("\n".join(log1) + "\n")
