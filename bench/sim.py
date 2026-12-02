"""Exact-fill simulator for the stocks-race-24h bars-replay/v1 harness.

Faithful integer replica of the harness (sim/bars/engine.ts) for the four
xStocks symbols: decision checks, CPMM fills at the next bar open, flatten
at the last close, equity marks and max drawdown. Used ONLY to grade strategy
variants locally; the entry itself is main.py, which speaks the NDJSON
protocol and never imports this file.

Units: every amount is an integer of micro-USDC (quote units, 10^6 per USDC).
Prices are integers at price_scale 7 (USDC per 10^8 raw units); quantities
are raw units at qty_scale 8. value(q, p) = q * p // 10**9.
"""
import gzip
import json
import math
import os
from fractions import Fraction

BPS = 10_000
QUOTE_SCALE = 6
PRICE_SCALE = 7
QTY_SCALE = 8
START_CASH = 1_000_000_000  # 1,000 USDC in micro-USDC
FEE_BPS = 10
SLIPPAGE_BPS = 5
MIN_NOTIONAL = 1_000_000  # $1
MAX_OPEN_POSITIONS = 10
MAX_ORDERS_PER_BAR = 16
MAX_WEIGHT_BPS = 5000

KIT = os.path.expanduser(
    "~/workspace/makefun/stocks-race-24h-20261202-0400-kit/"
    "stocks-race-24h-20261202-0400-kit"
)
SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]


def value(qty, price):
    """What qty raw units are worth at price, in quote units (truncating)."""
    return qty * price * 10**QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)


class BarsPool:
    """Constant-product pool one symbol's fills walk at one open.

    Faithful port of sim/bars/engine.ts BarsPool (single hop here, so
    D = depth * 10**quote_scale; state kept as exact fractions).
    """

    def __init__(self, depth):
        # depth: list of raw USDC depths (ints), one hop for this competition.
        d = [x * 10**QUOTE_SCALE for x in depth]
        prod = 1
        for x in d:
            prod *= x
        total = 0
        for i in range(len(d)):
            term = 1
            for j, x in enumerate(d):
                if j != i:
                    term *= x
            total += term
        g = math.gcd(prod, total)
        self.yn = prod // g
        self.yd = total // g
        self.kn = self.yn * self.yn
        self.kd = self.yd * self.yd
        self.unit = 10**6

    def buy(self, spend):
        yn2 = self.yn + spend * self.unit * self.yd
        num = self.yn * yn2 * self.kd
        den = self.yd * self.yd * self.kn
        after = BarsPool.__new__(BarsPool)
        after.yn, after.yd, after.kn, after.kd, after.unit = (
            yn2, self.yd, self.kn, self.kd, self.unit,
        )
        g = math.gcd(after.yn, after.yd)
        after.yn //= g
        after.yd //= g
        return num, den, after

    def sell(self, val):
        t = self.kn * self.yd + val * self.unit * self.yn * self.kd
        num = t * self.yd
        den = self.kd * self.yn * self.yn
        after = BarsPool.__new__(BarsPool)
        after.yn, after.yd, after.kn, after.kd, after.unit = (
            self.kn * self.yn, t, self.kn, self.kd, self.unit,
        )
        g = math.gcd(after.yn, after.yd)
        after.yn //= g
        after.yd //= g
        return num, den, after


def buy_fill(notional, open_price, pool):
    """Returns (price, spend, fee, qty, pool_after)."""
    spend = notional * (BPS - FEE_BPS) // BPS
    num, den, after = pool.buy(spend)
    price = open_price * (BPS + SLIPPAGE_BPS) * num // (BPS * den)
    qty = spend * 10 ** (QTY_SCALE + PRICE_SCALE) // (price * 10**QUOTE_SCALE)
    return price, spend, notional - spend, qty, after


def sell_fill(qty, open_price, pool):
    """Returns (price, gross, fee, proceeds, pool_after)."""
    num, den, after = pool.sell(value(qty, open_price))
    slipped = open_price * (BPS - SLIPPAGE_BPS) * den // (BPS * num)
    price = slipped if slipped >= 1 else 1
    gross = value(qty, price)
    proceeds = gross * (BPS - FEE_BPS) // BPS
    return price, gross, gross - proceeds, proceeds, after


def load_bars():
    """Returns {symbol: [bar, ...]} with ints; bar keys o,h,l,c,o_depth,c_depth,t."""
    out = {}
    for sym in SYMBOLS:
        path = os.path.join(KIT, "dataset", "bars", sym + ".ndjson.gz")
        rows = []
        with gzip.open(path, "rt") as f:
            for line in f:
                r = json.loads(line)
                rows.append({
                    "t": r["t"],
                    "o": int(r["o"]), "h": int(r["h"]),
                    "l": int(r["l"]), "c": int(r["c"]),
                    "o_depth": [int(x) for x in r["o_depth"]],
                    "c_depth": [int(x) for x in r["c_depth"]],
                })
        out[sym] = rows
    return out


class Engine:
    """One replay of the dev window against a bot function.

    bot(state, batch) -> list of order dicts, where state is a dict with:
      seq, t, cash, equity, closes {sym: int}, positions {sym: (qty, cost)},
      fills (fills reported on this batch), bars (this batch's bars).
    Orders: {"side": "buy", "symbol": S, "notional_quote_units": N,
             "max_slippage_bps": B} or {"side": "sell", "symbol": S,
             "qty": Q, "max_slippage_bps": B}. client_id auto-assigned.
    """

    def __init__(self, bars, bot, reverse=False):
        self.bars = bars
        self.bot = bot
        self.reverse = reverse
        self.n = len(bars[SYMBOLS[0]])
        self.cash = START_CASH
        self.qty = {s: 0 for s in SYMBOLS}
        self.cost = {s: 0 for s in SYMBOLS}
        self.close = {s: None for s in SYMBOLS}
        self.close_depth = {s: None for s in SYMBOLS}
        self.pending = []  # (seq, index, order, amount, reject, close_at_decision)
        self.used_ids = set()
        self.next_id = 1
        self.equity_points = [START_CASH]
        self.trades = 0
        self.rejected = 0
        self.fees = 0
        self.pnl = {s: 0 for s in SYMBOLS}
        self.fills_log = []
        self.action_log = []  # list of (seq, orders) as decided
        self.half1_pnl = None
        self.half1_trades = None

    def equity_now(self):
        e = self.cash
        for s in SYMBOLS:
            if self.qty[s] and self.close[s] is not None:
                e += value(self.qty[s], self.close[s])
        return e

    def _decide(self, seq, orders):
        t = self.bars[SYMBOLS[0]][seq]["t"]
        is_last = seq == self.n - 1
        equity = self.equity_now()
        buys = 0
        bought_by = {s: 0 for s in SYMBOLS}
        sold_by = {s: 0 for s in SYMBOLS}
        open_syms = {s for s in SYMBOLS if self.qty[s] > 0}
        for index, order in enumerate(orders):
            side = order["side"]
            sym = order["symbol"]
            written = (order["notional_quote_units"] if side == "buy"
                       else order["qty"])
            cid = order.get("client_id") or "c%d" % self.next_id
            self.next_id += 1
            # Wire amounts are U64 decimal strings (protocol.schema.json);
            # the harness reads them as BigInt, so coerce here too.
            amount = int(written)
            reject = None
            if index >= MAX_ORDERS_PER_BAR:
                reject = "max_orders_per_bar"
            elif cid in self.used_ids:
                reject = "duplicate_client_id"
            elif sym not in SYMBOLS:
                reject = "not_in_universe"
            elif written == 0:
                reject = "zero_amount"
            elif is_last:
                reject = "after_end"
            elif self.close[sym] is None:
                reject = "no_bar"
            elif side == "buy":
                cash_left = self.cash - buys
                held_value = value(self.qty[sym], self.close[sym])
                bought = bought_by[sym]
                if amount == 0:
                    reject = ("insufficient_cash" if cash_left <= 0
                              else "max_weight")
                elif amount < MIN_NOTIONAL:
                    reject = "below_min_notional"
                elif amount > cash_left:
                    reject = "insufficient_cash"
                elif sym not in open_syms and len(open_syms) >= MAX_OPEN_POSITIONS:
                    reject = "max_open_positions"
                elif ((held_value + bought + amount) * BPS
                      > MAX_WEIGHT_BPS * equity):
                    reject = "max_weight"
                if reject is None:
                    buys += amount
                    bought_by[sym] += amount
                    open_syms.add(sym)
            else:  # sell
                sold = sold_by[sym]
                available = self.qty[sym] - sold
                if amount == 0 or amount > available:
                    reject = "insufficient_position"
                elif (amount != available
                      and value(amount, self.close[sym]) < MIN_NOTIONAL):
                    reject = "below_min_notional"
                if reject is None:
                    sold_by[sym] += amount
            self.used_ids.add(cid)
            self.pending.append((seq, index, dict(order, client_id=cid),
                                 amount, reject, self.close[sym]))

    def _resolve(self, seq):
        """Resolve pending orders at bar seq's open, in reply order."""
        pools = {}
        fills = []
        for (dseq, index, order, amount, reject, close_dec) in self.pending:
            sym = order["symbol"]
            bar = self.bars[sym][seq]
            base = {"client_id": order["client_id"], "symbol": sym,
                    "side": order["side"], "decided_bar": dseq,
                    "fill_bar": bar["t"], "price": "0", "qty": "0",
                    "notional_quote_units": "0", "fee_quote_units": "0"}
            if reject is not None:
                self.rejected += 1
                fills.append(dict(base, status="rejected", reason=reject))
                continue
            pool = pools.get(sym)
            if pool is None:
                pool = BarsPool(bar["o_depth"])
                pools[sym] = pool
            max_slip = order.get("max_slippage_bps", 10000)
            if order["side"] == "buy":
                price, spend, fee, qty, after = buy_fill(
                    amount, bar["o"], pool)
                if price * BPS > close_dec * (BPS + max_slip):
                    self.rejected += 1
                    fills.append(dict(base, status="rejected",
                                      reason="max_slippage"))
                    continue
                if qty == 0:
                    self.rejected += 1
                    fills.append(dict(base, status="rejected",
                                      reason="zero_amount"))
                    continue
                pools[sym] = after
                self.cash -= amount
                self.qty[sym] += qty
                self.cost[sym] += amount
                self.trades += 1
                self.fees += fee
                self.pnl[sym] -= amount
                fills.append(dict(base, status="filled", reason=None,
                                  price=str(price), qty=str(qty),
                                  notional_quote_units=str(amount),
                                  fee_quote_units=str(fee)))
            else:
                price, gross, fee, proceeds, after = sell_fill(
                    amount, bar["o"], pool)
                if price * BPS < close_dec * (BPS - max_slip):
                    self.rejected += 1
                    fills.append(dict(base, status="rejected",
                                      reason="max_slippage"))
                    continue
                pools[sym] = after
                self.cash += proceeds
                self.cost[sym] = (self.cost[sym]
                                  * (self.qty[sym] - amount) // self.qty[sym])
                self.qty[sym] -= amount
                self.trades += 1
                self.fees += fee
                self.pnl[sym] += proceeds
                fills.append(dict(base, status="filled", reason=None,
                                  price=str(price), qty=str(amount),
                                  notional_quote_units=str(proceeds),
                                  fee_quote_units=str(fee)))
        self.pending = []
        return fills

    def run(self):
        fills = []
        for seq in range(self.n):
            # 1. resolve previous batch's orders at this bar's open
            if seq > 0:
                fills = self._resolve(seq)
            # 2. bars close
            for s in SYMBOLS:
                b = self.bars[s][seq]
                self.close[s] = b["c"]
                self.close_depth[s] = b["c_depth"]
            # 3. bot decides
            state = {
                "seq": seq, "t": self.bars[SYMBOLS[0]][seq]["t"],
                "cash": self.cash, "equity": self.equity_now(),
                "closes": dict(self.close),
                "positions": {s: (self.qty[s], self.cost[s])
                              for s in SYMBOLS},
                "fills": fills,
                "bars": {s: self.bars[s][seq] for s in SYMBOLS},
            }
            orders = self.bot(state) or []
            self.action_log.append((seq, [dict(o) for o in orders]))
            self._decide(seq, orders)
            self.equity_points.append(self.equity_now())
            if seq == self.n // 2 - 1:
                self.half1_pnl = self._unrealized_pnl()
                self.half1_trades = self.trades
        # last batch's orders are rejected (after_end) by _decide already;
        # flatten everything held at the last close.
        last = self.n - 1
        for s in SYMBOLS:
            if self.qty[s] > 0:
                price, gross, fee, proceeds, _ = sell_fill(
                    self.qty[s], self.close[s],
                    BarsPool(self.close_depth[s]))
                self.cash += proceeds
                self.fees += fee
                self.pnl[s] += proceeds
                self.qty[s] = 0
                self.cost[s] = 0
        self.equity_points.append(self.cash)
        return self.metrics()

    def _unrealized_pnl(self):
        """Cash + positions at latest close, minus start (marks only)."""
        return self.equity_now() - START_CASH

    def metrics(self):
        net = self.cash - START_CASH
        peak = 0
        worst = Fraction(0)
        for e in self.equity_points:
            if e > peak:
                peak = e
            if peak > 0:
                dd = Fraction(peak - e, peak)
                if dd > worst:
                    worst = dd
        half2_pnl = net - (self.half1_pnl or 0)
        return {
            "net_pnl": net,
            "net_usd": net / 1e6,
            "trades": self.trades,
            "rejected": self.rejected,
            "fees": self.fees,
            "max_dd": float(worst),
            "half1_pnl": self.half1_pnl,
            "half1_trades": self.half1_trades,
            "half2_pnl": half2_pnl,
            "per_symbol": dict(self.pnl),
            "final_cash": self.cash,
        }


def fmt(m):
    return ("net %+.6f USD (%+d u)  trades %d  rej %d  DD %.4f%%  "
            "H1 %+d (t%d)  H2 %+d  fees %d"
            % (m["net_usd"], m["net_pnl"], m["trades"], m["rejected"],
               100 * m["max_dd"], m["half1_pnl"] or 0,
               m["half1_trades"] or 0, m["half2_pnl"], m["fees"]))
