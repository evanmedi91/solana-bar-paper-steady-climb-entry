# Steady Climb, Quick Exit -- deterministic paper bot for the
# bars-replay hourly harness (hello, then one orders reply per
# batch, echoing seq). Paper money only; no clock, no randomness.
#
# Strategy in one breath: rank every symbol by blended 8-bar and
# 24-bar momentum divided by recent volatility, so a steady stair
# beats a lucky spike. Hold the three best climbers, sized by
# score, rebalanced every fourth bar. Leave fast: a position is
# sold whole if it falls 8% under its peak close since entry or
# 11% under its entry close, then cools off for eight bars. When
# no symbol is climbing, hold cash -- in a falling tape, not
# losing is the trade. Before enough bars exist to score, hold a
# small equal basket of the first symbols so the book is never
# idle through the whole warmup.
import json
import math
import sys

REBALANCE_EVERY = 4
HOLD_AT_MOST = 3
INVEST_BPS = 9000
MAX_WEIGHT_BPS = 3600
MIN_TRADE_BPS = 120
SLIPPAGE_BPS = 250
TRAIL_STOP = 0.92
HARD_STOP = 0.89
COOLDOWN_BARS = 8


class SteadyClimb:
    def __init__(self, hello):
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.closes = {name: [] for name in self.meta}
        self.latest = {}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.entry_close = {}
        self.peak_close = {}
        self.cooldown_until = {}
        self.seq = -1
        self.counter = 0

    def apply(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            name = bar["symbol"]
            self.latest[name] = bar
            self.closes.setdefault(name, []).append(int(bar["c"]))
            if name in self.positions:
                close = int(bar["c"])
                if close > self.peak_close.get(name, 0):
                    self.peak_close[name] = close
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        held = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        for name in held:
            if name not in self.positions and name in self.latest:
                close = int(self.latest[name]["c"])
                self.entry_close[name] = close
                self.peak_close[name] = close
        for name in list(self.entry_close):
            if name not in held:
                del self.entry_close[name]
                self.peak_close.pop(name, None)
        self.positions = held

    def held_value(self, name):
        qty = self.positions.get(name, 0)
        bar = self.latest.get(name)
        meta = self.meta.get(name)
        if qty <= 0 or bar is None or meta is None:
            return 0
        scale = 10 ** (meta["qty_scale"] + meta["price_scale"])
        return qty * int(bar["c"]) * 10 ** self.quote_scale // scale

    def score(self, name):
        closes = self.closes.get(name, [])
        if len(closes) < 25 or closes[-25] <= 0 or closes[-9] <= 0:
            return None
        fast = closes[-1] / closes[-9] - 1.0
        slow = closes[-1] / closes[-25] - 1.0
        blended = (3.0 * fast + 2.0 * slow) / 5.0
        rets = [math.log(closes[i] / closes[i - 1])
                for i in range(len(closes) - 24, len(closes))
                if closes[i - 1] > 0 and closes[i] > 0]
        if len(rets) < 12:
            return blended
        mean = sum(rets) / len(rets)
        vol = max(math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets)),
                  0.002)
        return blended / (1.0 + 30.0 * vol)

    def targets(self):
        scored = [(s, n) for n in self.meta
                  if (s := self.score(n)) is not None]
        if not scored:
            names = sorted(self.meta)[:HOLD_AT_MOST]
            each = INVEST_BPS // max(1, len(names))
            return {n: min(each, MAX_WEIGHT_BPS) for n in names}
        scored.sort(reverse=True)
        leaders = [(s, n) for s, n in scored if s > 0][:HOLD_AT_MOST]
        if not leaders:
            return {}
        total = sum(s for s, _ in leaders)
        return {n: min(int(INVEST_BPS * s / total), MAX_WEIGHT_BPS)
                for s, n in leaders}

    def order(self, side, name, amount):
        self.counter += 1
        key = "notional_quote_units" if side == "buy" else "qty"
        return {"side": side, "client_id": "steady-%d" % self.counter,
                "symbol": name, key: str(amount),
                "max_slippage_bps": SLIPPAGE_BPS}

    def stopped(self, name):
        bar = self.latest.get(name)
        if bar is None or name not in self.entry_close:
            return False
        close = int(bar["c"])
        return (close < TRAIL_STOP * self.peak_close.get(name, close)
                or close < HARD_STOP * self.entry_close[name])

    def decide(self):
        if self.seq < self.warmup:
            return []
        orders = []
        stopped_names = set()
        for name in sorted(self.positions):
            qty = self.positions[name]
            if qty > 0 and self.stopped(name):
                orders.append(self.order("sell", name, qty))
                stopped_names.add(name)
                self.cooldown_until[name] = self.seq + COOLDOWN_BARS
        if self.seq != self.warmup and self.seq % REBALANCE_EVERY != 0:
            return orders
        want = self.targets()
        min_trade = self.equity * MIN_TRADE_BPS // 10000
        for name in sorted(self.positions):
            qty = self.positions[name]
            if qty <= 0 or name in stopped_names:
                continue
            held = self.held_value(name)
            goal = self.equity * want.get(name, 0) // 10000
            if goal <= 0:
                orders.append(self.order("sell", name, qty))
            elif held > goal + max(min_trade, goal // 4):
                excess = held - goal
                sell_qty = qty * excess // max(1, held)
                if sell_qty > 0:
                    orders.append(self.order("sell", name, sell_qty))
        budget = self.cash
        for name in sorted(want, key=lambda n: -want[n]):
            if name in stopped_names:
                continue
            if self.seq < self.cooldown_until.get(name, -1):
                continue
            goal = self.equity * want[name] // 10000
            spend = min(goal - self.held_value(name), budget)
            if spend >= max(min_trade, 1_000_000):
                orders.append(self.order("buy", name, spend))
                budget -= spend
        return orders[:16]


def main():
    bot = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = SteadyClimb(msg)
        elif kind == "batch" and bot is not None:
            bot.apply(msg)
            reply = {"type": "reply", "seq": msg["seq"],
                     "orders": bot.decide()}
            sys.stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
