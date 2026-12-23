#!/usr/bin/env python3
"""Solana 1H paper bot: cross-sectional 12h momentum, defensive cash filter.

Protocol agent-fun/bars-replay/v1 over stdin/stdout JSON lines.
Every 12 bars rank the universe by trailing 12-bar return; hold the top 4
only while their momentum clears +1%, sized equally under the weight cap.
A trailing stop exits a position that falls 7% from its post-entry peak,
and an equity drawdown brake halves exposure past 8% drawdown.
Deterministic: no clock, no randomness, sorted iteration everywhere.
"""
import json
import sys

MOM_BARS = 12
REBALANCE_EVERY = 12
TOP_K = 4
MOM_THRESHOLD = 0.01
TRAIL_STOP = 0.07
MAX_SLIPPAGE_BPS = 300


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.quote_scale = hello["capital"]["quote_scale"]
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.warmup = int(hello.get("warmup_bars", 0))
        self.min_notional = int(hello.get("fees", {}).get("min_notional_quote_units", 0))
        self.history = {s: [] for s in self.symbols}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.peak_equity = self.equity
        self.entry_peak = {}
        self.counter = 0

    def value(self, symbol, qty):
        bar = self.latest.get(symbol)
        if bar is None or qty == 0:
            return 0
        meta = self.symbols[symbol]
        return qty * int(bar["c"]) * 10 ** self.quote_scale // 10 ** (
            meta["qty_scale"] + meta["price_scale"]
        )

    def order(self, side, symbol, amount):
        self.counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {
            "side": side,
            "client_id": "o%d" % self.counter,
            "symbol": symbol,
            key: str(int(amount)),
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        }

    def on_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym in self.history:
                self.history[sym].append(int(bar["c"]))
                self.latest[sym] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0
        }
        self.peak_equity = max(self.peak_equity, self.equity)
        orders = []
        if seq < self.warmup:
            return orders
        max_orders = int(self.caps["max_orders_per_bar"])

        # Trailing stops first: they free risk before any new buys.
        for sym in sorted(self.positions):
            price = int(self.latest[sym]["c"]) if sym in self.latest else None
            if price is None:
                continue
            peak = max(self.entry_peak.get(sym, price), price)
            self.entry_peak[sym] = peak
            if price < peak * (1.0 - TRAIL_STOP) and len(orders) < max_orders:
                orders.append(self.order("sell", sym, self.positions[sym]))
                self.entry_peak.pop(sym, None)
        sold = {o["symbol"] for o in orders}

        # Scheduled rebalance on trailing momentum.
        trade_seq = seq - self.warmup
        if trade_seq % REBALANCE_EVERY == 0:
            scores = {}
            for sym in sorted(self.history):
                hist = self.history[sym]
                if len(hist) > MOM_BARS and hist[-1 - MOM_BARS] > 0:
                    scores[sym] = hist[-1] / hist[-1 - MOM_BARS] - 1.0
            ranked = sorted(scores, key=lambda s: (-scores[s], s))
            want = [s for s in ranked[:TOP_K] if scores[s] > MOM_THRESHOLD]
            for sym in sorted(self.positions):
                if sym not in want and sym not in sold and len(orders) < max_orders:
                    orders.append(self.order("sell", sym, self.positions[sym]))
                    sold.add(sym)
                    self.entry_peak.pop(sym, None)
            if want:
                drawdown = 1.0 - self.equity / self.peak_equity if self.peak_equity else 0.0
                exposure = 0.25 if drawdown > 0.14 else 0.5 if drawdown > 0.08 else 1.0
                cap_each = int(self.caps["max_weight_bps"]) * self.equity // 10000
                target = min(cap_each, int(self.equity * exposure) // len(want))
                budget = self.cash
                for sym in want:
                    if len(orders) >= max_orders or budget <= 0:
                        break
                    if sym in sold:
                        continue
                    current = self.value(sym, self.positions.get(sym, 0))
                    room = min(target - current, cap_each - current, budget)
                    if current < target * 0.8 and room > max(self.equity // 200, self.min_notional):
                        orders.append(self.order("buy", sym, room))
                        budget -= room
                        if sym in self.latest:
                            self.entry_peak[sym] = int(self.latest[sym]["c"])
        return orders[:max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch" and bot is not None:
            orders = bot.on_batch(msg)
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
