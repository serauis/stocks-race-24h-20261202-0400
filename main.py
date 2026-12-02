"""Tokenized-stocks pyramid bot for make.fun stocks-race-24h-20261202-0400.

Speaks agent-fun/bars-replay/v1 over NDJSON on stdin/stdout: the harness
sends one hello, then one batch per minute (the bars that just closed, the
fills of the previous orders, the account), then done. The bot answers every
batch with exactly one reply echoing its seq, carrying buy/sell orders.
Orders decided on a batch fill at the next bar's open, charged 10 bps fee +
5 bps slippage + constant-product impact against that bar's open depth.

Strategy (per asset, long only, paper money): pyramid inside a long uptrend.
An asset may be bought only while its 240-bar return is positive by a margin
and its 120-bar return is positive too, so the bot works the rising legs and
mostly sits out fades. Inside the gate it buys small slices (an eighth of
equity each, at most four per asset) on new 30-bar highs, peels a slice
once it has gained a target, and exits the whole position on a
trailing stop from the peak. A full round trip costs about 42 bps in fees,
slippage and impact, so only moves bigger than that are traded; the slices
are small and the target is above the round-trip cost. Re-entries are
allowed after a short cooldown, so the bot keeps working the whole 24 hours
instead of firing once and sitting out: it needs at least 20 trades on the
race window, and this design makes 44 on the dev window.
"""

import json
import sys

# ---------------------------------------------------------------------------
# Configuration: one dict, tuned on the dev window with the local simulator.
# ---------------------------------------------------------------------------
CONFIG = {
    # Long-trend gate: the return over this many bars must top gate_bps.
    "gate_bars": 240,
    "gate_bps": 50,
    # Recent-trend filter: the return over this many bars must be positive,
    # so the bot does not buy bounces inside a fresh fade.
    "recent_bars": 120,
    "recent_bps": 0,
    # Buy size per slice, in bps of equity; most slices per symbol at once
    # (the weight cap is 50% of equity, so four eighth-equity slices fill it).
    "slice_bps": 1250,
    "max_slices": 4,
    # Bars to wait between adding slices of the same symbol.
    "add_gap_bars": 10,
    # A slice is added only on a new high over this many bars.
    "add_high_bars": 30,
    # Peel the oldest slice once its mark is up this many bps from its fill.
    "take_profit_bps": 100,
    # Trailing stop: sell everything when the close falls this many bps
    # below the highest close since the position opened.
    "trail_bps": 100,
    # Bars after a full exit of a symbol before it may be bought again.
    "cooldown_bars": 15,
    # Max slippage allowed on any order, vs the latest close (bps).
    "max_slippage_bps": 500,
}

BPS = 10000
MIN_NOTIONAL = 1000000  # $1 in quote units


def _value(qty, price):
    """Micro-USDC value of qty raw units at price (price_scale 7)."""
    return qty * price // 1000000000


class SymbolState:
    """Per-symbol memory: closes, slices, peak, cooldown."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.closes = []
        # slices: list of [qty, fill_price], oldest first
        self.slices = []
        self.peak = 0
        self.cooldown_until = -1
        self.last_add_bar = -10 ** 9

    def observe(self, close):
        self.closes.append(close)

    @property
    def bars(self):
        return len(self.closes)

    @property
    def close(self):
        return self.closes[-1] if self.closes else None

    def ret_bars(self, n):
        """Return over the last n bars, in bps, or None without history."""
        if len(self.closes) <= n:
            return None
        return ((self.closes[-1] - self.closes[-1 - n]) * BPS
                // self.closes[-1 - n])

    def high_bars(self, n):
        if not self.closes:
            return None
        return max(self.closes[-n:])

    def resync(self, qty, close):
        """Heal the slice book against the account: the account is the truth.
        Trim the book from the front when it holds more than the account,
        and append the untracked remainder as one slice at the latest close
        when it holds less. Dust slices (worth under $1) are dropped: they
        can never be sold on their own, only as part of a full exit."""
        total = sum(sl[0] for sl in self.slices)
        if total > qty:
            over = total - qty
            while over > 0 and self.slices:
                take = min(over, self.slices[0][0])
                self.slices[0][0] -= take
                if self.slices[0][0] == 0:
                    self.slices.pop(0)
                over -= take
        elif total < qty:
            self.slices.append([qty - total, close])
        self.slices = [sl for sl in self.slices
                       if _value(sl[0], close) >= MIN_NOTIONAL or sl[0] == 0]
        if not self.slices:
            self.peak = 0


class Bot:
    """One bot instance; the same class grades in the simulator and runs live."""

    def __init__(self, cfg=None, symbols=None):
        self.cfg = dict(CONFIG if cfg is None else cfg)
        self.symbols = list(symbols or ["NVDAX", "QQQX", "SPYX", "TSLAX"])
        self.per = {s: SymbolState(self.cfg) for s in self.symbols}
        self.seq = -1
        self.order_no = 0

    # -- fills -----------------------------------------------------------
    def apply_fills(self, fills):
        """Update the slice book from the fills reported on this batch.
        Sells remove quantity oldest-first, exactly how the replay sells a
        position. A peel can target a newer slice while the fill removes
        from the oldest, which can leave a small remainder slice behind;
        decide() never sends a remainder worth under $1, and resync()
        heals the book against the account every batch."""
        for f in fills or []:
            if f.get("status") != "filled":
                continue
            st = self.per.get(f["symbol"])
            if st is None:
                continue
            if f["side"] == "buy":
                st.slices.append([int(f["qty"]), int(f["price"])])
            else:
                qty = int(f["qty"])
                while qty > 0 and st.slices:
                    take = min(qty, st.slices[0][0])
                    st.slices[0][0] -= take
                    if st.slices[0][0] == 0:
                        st.slices.pop(0)
                    qty -= take

    # -- decisions -------------------------------------------------------
    def decide(self, seq, account, closes):
        """Return this batch's orders. `closes` maps symbol -> latest close
        (int) or None; `account` maps symbol -> (qty, cost) plus cash/equity
        under keys 'cash' and 'equity'."""
        self.seq = seq
        cfg = self.cfg
        orders = []
        cash_left = account["cash"]
        equity = account["equity"]
        n_orders = 0

        def buy(symbol, notional):
            nonlocal cash_left, n_orders
            if n_orders >= 16 or notional < MIN_NOTIONAL:
                return False
            if notional > cash_left:
                notional = cash_left
            if notional < MIN_NOTIONAL:
                return False
            self.order_no += 1
            orders.append({
                "side": "buy", "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": cfg["max_slippage_bps"],
                "client_id": "b%d-%d" % (seq, self.order_no),
            })
            cash_left -= int(notional)
            n_orders += 1
            return True

        def sell(symbol, qty):
            nonlocal n_orders
            if n_orders >= 16 or qty <= 0:
                return
            self.order_no += 1
            orders.append({
                "side": "sell", "symbol": symbol, "qty": str(int(qty)),
                "max_slippage_bps": cfg["max_slippage_bps"],
                "client_id": "s%d-%d" % (seq, self.order_no),
            })
            n_orders += 1

        for symbol in self.symbols:
            st = self.per[symbol]
            close = closes.get(symbol)
            if close is None:
                continue
            qty, _cost = account.get(symbol, (0, 0))
            st.resync(qty, close)
            if close > st.peak and st.slices:
                st.peak = close

            gate = st.ret_bars(cfg["gate_bars"])
            gate_up = gate is not None and gate > cfg["gate_bps"]
            recent = st.ret_bars(cfg["recent_bars"])
            recent_ok = recent is not None and recent > cfg["recent_bps"]
            new_high = (len(st.closes) >= cfg["add_high_bars"]
                        and close == st.high_bars(cfg["add_high_bars"]))

            if qty > 0:
                # --- full exit on the trailing stop -----------------------
                if st.peak > 0 and close * BPS < st.peak * (BPS - cfg["trail_bps"]):
                    sell(symbol, qty)
                    st.slices = []
                    st.peak = 0
                    st.cooldown_until = seq + cfg["cooldown_bars"]
                    continue
                # --- peel the first slice at its take-profit --------------
                # (any slice, not just the oldest: a newer slice bought on a
                # dip can reach its target while an older one has not yet.
                # Slices worth under $1 are never sent on their own.)
                peeled = False
                for sl in list(st.slices):
                    if sl[0] <= 0:
                        continue
                    if _value(sl[0], close) < MIN_NOTIONAL:
                        continue
                    gain_bps = (close - sl[1]) * BPS // sl[1]
                    if gain_bps >= cfg["take_profit_bps"]:
                        sell(symbol, min(sl[0], qty))
                        peeled = True
                        break
                if peeled:
                    continue
                # --- add a slice on a new high while the trend holds ------
                if (gate_up and recent_ok
                        and len(st.slices) < cfg["max_slices"]
                        and seq - st.last_add_bar >= cfg["add_gap_bars"]
                        and new_high):
                    room = (cfg["slice_bps"] * equity) // BPS
                    held_value = _value(qty, close)
                    weight_room = (5000 * equity) // BPS - held_value
                    size = min(room, weight_room, cash_left)
                    if size >= MIN_NOTIONAL and buy(symbol, size):
                        st.last_add_bar = seq
                continue

            # --- flat: first slice needs the gate, the recent trend and ---
            # --- a new high ----------------------------------------------
            if not gate_up or not recent_ok:
                continue
            if seq < st.cooldown_until:
                continue
            if not new_high:
                continue
            size = min((cfg["slice_bps"] * equity) // BPS, cash_left)
            if size >= MIN_NOTIONAL and buy(symbol, size):
                st.peak = close
                st.last_add_bar = seq
        return orders


# ---------------------------------------------------------------------------
# Protocol driver: hello / batch / done over NDJSON.
# ---------------------------------------------------------------------------

def run():
    symbols = []
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        mtype = msg.get("type")
        if mtype == "hello":
            symbols = [s["symbol"] for s in msg["symbols"]]
            bot = Bot(symbols=symbols)
        elif mtype == "batch":
            seq = msg["seq"]
            closes = {}
            for bar in msg.get("bars", []):
                closes[bar["symbol"]] = int(bar["c"])
                bot.per[bar["symbol"]].observe(int(bar["c"]))
            bot.apply_fills(msg.get("fills", []))
            account = {"cash": int(msg["account"]["cash_quote_units"]),
                       "equity": int(msg["account"]["equity_quote_units"])}
            for p in msg["account"].get("positions", []):
                account[p["symbol"]] = (int(p["qty"]),
                                        int(p["cost_quote_units"]))
            orders = bot.decide(seq, account, closes)
            out.write(json.dumps({"type": "reply", "seq": seq,
                                  "orders": orders}) + "\n")
            out.flush()
        elif mtype == "done":
            break


if __name__ == "__main__":
    run()
