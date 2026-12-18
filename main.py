"""Free Solana Hourly Bars Sprint entry.

Speaks the agent-fun/bars-replay/v1 line protocol directly: reads the
hello message, then one batch of hourly bars at a time on stdin, and
answers each batch with one reply line holding its orders on stdout.

Strategy (deterministic, no clock, no randomness, no network):
  * Score every symbol by its slow trend: EMA(12) / EMA(36) - 1 over
    hourly bar closes (warm-up bars included in the history).
  * Every 12 tradable bars, target the top 4 symbols whose trend score
    is above +0.2%, at the maximum allowed weight each (25% here), and
    hold the rest in cash.  In a broad uptrend this is fully invested
    in the strongest names; in a downtrend it sits mostly in cash,
    which is how it aims to finish above the equal-weight
    buy-and-hold house baseline.
  * With almost no history yet (no warm-up), first deploy half of a
    buy-and-hold book (7% per symbol) so an immediate rally is not
    missed entirely, then switch to the trend target at bar 12.
  * Between rebalances, exit a holding early if its last 6 bars fell
    more than 2% or it is more than 3% below its average entry price.
  * Rebalance sells go out first and the matching buys one batch
    later, because a sell's proceeds cannot fund a buy in the same
    reply.  Small weight drifts (under 2% of equity) are left alone
    to save fees.
  * If fewer than 8 trades have filled by tradable bar 54, small
    probe orders are placed so the minimum-trades guardrail is met.

Structure:
  * ``ema`` -- the only indicator helper.
  * ``Bot`` -- protocol state (history, account, entries) plus the
    decision logic, split into target selection, buy sizing, and the
    per-batch ``decide`` orchestration.
  * ``main`` -- the stdin/stdout line loop.
"""

import json
import sys

# --- Strategy parameters -------------------------------------------------
# Portfolio construction.
TOP_K = 4                # maximum names held at full weight
TREND_THRESHOLD = 0.002  # minimum EMA trend score to qualify (+0.2%)
REBALANCE_EVERY = 12     # tradable bars between rebalances
DRIFT_BAND = 0.02        # ignore weight drifts below 2% of equity
INITIAL_WEIGHT = 0.07    # cold-start weight per symbol before bar 12

# Early-exit stops, checked on every bar.
STOP_6BAR = -0.02        # exit if the last 6 bars fell more than 2%
STOP_ENTRY = 0.97        # exit if more than 3% below average entry

# Order protection.
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 1000


def ema(values, span):
    """Exponential moving average of ``values`` with the given span."""
    alpha = 2.0 / (span + 1)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


class Bot:
    """Stateful strategy bot for one bars-replay session."""

    def __init__(self, hello):
        self.hello = hello

        # Universe and fixed-point scales from the hello message.
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.price_scale = {s["symbol"]: s["price_scale"] for s in hello["symbols"]}
        self.qty_scale = {s["symbol"]: s["qty_scale"] for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = int(hello.get("warmup_bars", 0) or 0)

        # Caps and fee floor.
        self.max_weight = hello["caps"]["max_weight_bps"] / 10000.0
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.max_positions = int(hello["caps"]["max_open_positions"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])

        # Mutable session state.
        self.history = {symbol: [] for symbol in self.symbols}
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.entry_price = {}
        self.filled_trades = 0
        self.pending_target = None
        self.counter = 0

    # -- unit conversion --------------------------------------------------
    def price(self, symbol, raw):
        """Convert a raw fixed-point price to a float."""
        return int(raw) / (10 ** self.price_scale[symbol])

    def position_value(self, symbol):
        """Current value of a holding, in quote units."""
        qty = self.positions.get(symbol, 0)
        if qty <= 0 or not self.history[symbol]:
            return 0.0
        units = qty / (10 ** self.qty_scale[symbol])
        return units * self.history[symbol][-1] * (10 ** self.quote_scale)

    # -- signal ------------------------------------------------------------
    def trend_score(self, symbol):
        """EMA(12)/EMA(36) - 1 over closes; 0 until enough history."""
        closes = self.history[symbol]
        if len(closes) < 8:
            return 0.0
        slow = ema(closes, 36)
        if slow <= 0:
            return 0.0
        return ema(closes, 12) / slow - 1.0

    # -- inbound state -------------------------------------------------------
    def apply_batch(self, batch):
        """Fold one batch (bars, fills, account snapshot) into state."""
        # Append closes, keeping at most the last 240 per symbol.
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.history:
                self.history[symbol].append(self.price(symbol, bar["c"]))
                if len(self.history[symbol]) > 240:
                    del self.history[symbol][:-240]

        # Track fills; buys update the quantity-weighted entry price.
        for fill in batch["fills"]:
            if fill["status"] != "filled":
                continue
            self.filled_trades += 1
            symbol = fill["symbol"]
            if fill["side"] == "buy":
                qty = int(fill["qty"])
                fill_price = self.price(symbol, fill["price"])
                held = self.positions.get(symbol, 0)
                if held > 0 and symbol in self.entry_price:
                    self.entry_price[symbol] = (
                        self.entry_price[symbol] * held + fill_price * qty
                    ) / (held + qty)
                else:
                    self.entry_price[symbol] = fill_price

        # The account snapshot is authoritative for cash/equity/positions.
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: int(p["qty"]) for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in list(self.entry_price):
            if symbol not in self.positions:
                del self.entry_price[symbol]

    # -- order construction --------------------------------------------------
    def make_order(self, side, symbol, amount):
        """Build one order dict; buys carry notional, sells carry qty."""
        self.counter += 1
        order = {
            "side": side,
            "client_id": f"o{self.counter}",
            "symbol": symbol,
            "max_slippage_bps": BUY_SLIPPAGE_BPS if side == "buy" else SELL_SLIPPAGE_BPS,
        }
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
        else:
            order["qty"] = str(int(amount))
        return order

    # -- target portfolio ------------------------------------------------------
    def target_weights(self):
        """Desired weight per symbol for the next rebalance."""
        priced = [s for s in self.symbols if self.history[s]]
        if not priced:
            return {}
        # Cold start: half a buy-and-hold book until bar 12.
        if len(self.history[priced[0]]) < REBALANCE_EVERY:
            weight = min(INITIAL_WEIGHT, self.max_weight)
            return {symbol: weight for symbol in priced}
        # Trend book: top-K qualifiers at maximum weight, rest in cash.
        ranked = sorted(priced, key=lambda s: (-self.trend_score(s), s))
        chosen = [s for s in ranked if self.trend_score(s) > TREND_THRESHOLD]
        chosen = chosen[: min(TOP_K, self.max_positions)]
        return {symbol: self.max_weight for symbol in chosen}

    def buy_orders(self, target, orders):
        """Append buys that move holdings up toward ``target`` weights."""
        cash_left = int(self.cash * 0.99)
        for symbol in sorted(target):
            if len(orders) >= self.max_orders or cash_left < self.min_notional:
                break
            need = target[symbol] * self.equity - self.position_value(symbol)
            if need <= DRIFT_BAND * self.equity:
                continue
            amount = min(int(need), cash_left)
            if amount < self.min_notional:
                continue
            orders.append(self.make_order("buy", symbol, amount))
            cash_left -= amount
        return orders

    # -- per-batch decision -----------------------------------------------------
    def decide(self, batch):
        seq = int(batch["seq"])
        if seq < self.warmup or self.equity <= 0:
            return []
        tradable = seq - self.warmup
        orders = []
        exited = set()

        # Early exits, checked on every bar.
        for symbol in sorted(self.positions):
            closes = self.history[symbol]
            if len(closes) > 6 and closes[-7] > 0:
                drop6 = closes[-1] / closes[-7] - 1.0
            else:
                drop6 = 0.0
            entry = self.entry_price.get(symbol)
            below_entry = entry is not None and closes and closes[-1] < entry * STOP_ENTRY
            if drop6 < STOP_6BAR or below_entry:
                orders.append(self.make_order("sell", symbol, self.positions[symbol]))
                exited.add(symbol)

        # Rebalance flow: sells first, matching buys one batch later.
        if self.pending_target is not None:
            target = {
                s: w for s, w in self.pending_target.items() if s not in exited
            }
            self.pending_target = None
            orders = self.buy_orders(target, orders)
        elif tradable % REBALANCE_EVERY == 0:
            target = self.target_weights()
            sells = []
            for symbol in sorted(self.positions):
                if symbol in exited or len(orders) + len(sells) >= self.max_orders:
                    continue
                current = self.position_value(symbol) / self.equity
                wanted = target.get(symbol, 0.0)
                if current - wanted > DRIFT_BAND and current > 0:
                    qty = int(self.positions[symbol] * (current - wanted) / current)
                    if qty > 0:
                        sells.append(self.make_order("sell", symbol, qty))
            if sells:
                orders.extend(sells)
                self.pending_target = target
            else:
                orders = self.buy_orders(target, orders)

        # Minimum-trades guardrail: small probes late in the window.
        if tradable in (54, 60) and self.filled_trades < 8:
            ranked = sorted(
                (s for s in self.symbols if self.history[s]),
                key=lambda s: (-self.trend_score(s), s),
            )
            probe = 250 * (10 ** self.quote_scale)
            for symbol in ranked[:4]:
                if len(orders) >= self.max_orders:
                    break
                if symbol in exited:
                    continue
                if symbol in self.positions:
                    qty = self.positions[symbol] // 2
                    if qty > 0:
                        orders.append(self.make_order("sell", symbol, qty))
                elif self.cash > probe and probe >= self.min_notional:
                    orders.append(self.make_order("buy", symbol, probe))

        return orders[: self.max_orders]


def main():
    """Line-protocol loop: hello, then reply to each batch until done."""
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        message = json.loads(line)
        kind = message.get("type")
        if kind == "hello":
            bot = Bot(message)
        elif kind == "batch" and bot is not None:
            bot.apply_batch(message)
            reply = {
                "type": "reply",
                "seq": int(message["seq"]),
                "orders": bot.decide(message),
            }
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
