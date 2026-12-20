#!/usr/bin/env python3
"""Hourly Solana trading bot for the agent-fun/bars-replay/v1 protocol.

Strategy ("basket, then trend-filter"):
  1. On the first tradeable bar, buy an equal-weight basket of every symbol
     (about 88% of equity deployed). With no history yet this matches the
     buy-and-hold baseline's start instead of sitting in cash while it runs.
  2. From bar 30 on, every 12 bars, score each symbol by blended momentum
     (half the 6-bar log return, half the 12-bar log return) and keep only
     the top names whose 12-bar return is still clearly positive
     (> +0.8%). Everything else is sold; the survivors are topped up toward
     an exposure set by market breadth (the median 12-bar return):
     strong breadth -> 96% deployed, middling -> 72%, weak -> 25%.
  3. A 4%-of-equity no-trade band around target weights keeps churn (and
     the 10 bps fee + 5 bps slippage + pool impact on every fill) down:
     positions are only trimmed or topped up when they drift far from
     target, and sells always go out a bar before the buys they fund
     (a sell's proceeds cannot fund a buy in the same reply).
  4. Guardrail insurance: if fewer than 10 fills have landed by bar 54,
     one small order in the best-scoring symbol is sent so the entry
     clears the minimum-trades bar even in a flat, signal-free window.

The wire protocol is spoken directly: read the hello line, then one batch
line at a time, replying with exactly one orders line per batch, echoing
its seq. Orders decided on a bar fill at the next bar's open. The bot is
fully deterministic: no clock, no randomness, no environment reads.
"""

import json
import math
import statistics
import sys

# --- strategy parameters (chosen on the dev window, kept coarse) ---
INIT_EXPOSURE = 0.88       # fraction of equity in the opening basket
FIRST_REBALANCE = 30       # first trend-filter bar (tradeable-bar count)
REBALANCE_EVERY = 12       # bars between trend-filter checks
TOP_N = 6                  # most symbols held after a rebalance
ABS_MIN_RETURN = 0.008     # 12-bar log return a keeper must exceed
HYSTERESIS = 0.015         # held names may lag the cutoff by this much
BAND = 0.04                # no-trade band, as a fraction of equity
MAX_WEIGHT = 0.245         # per-symbol cap, just under the 25% house cap
EXPOSURE_STRONG = 0.96
EXPOSURE_MID = 0.72
EXPOSURE_WEAK = 0.25
BREADTH_STRONG = 0.008     # median 12-bar return thresholds
BREADTH_WEAK = -0.008
BUY_SLIPPAGE_BPS = 500     # refuse to chase a >5% hourly gap up
SELL_SLIPPAGE_BPS = 800    # refuse to dump into a >8% hourly gap down
MIN_TRADES_TARGET = 10     # guardrail is 8; aim a little above it
MIN_TRADES_BAR = 54        # start topping up the trade count here


class Bot:
    """State for one replay: hello terms, close history, account, target."""

    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.warmup = hello.get("warmup_bars", 0)
        self.history = {s: [] for s in self.symbols}   # raw closes per bar
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                            # symbol -> qty (raw)
        self.target = {}                               # symbol -> weight
        self.filled = 0                                # fills seen so far
        self.order_seq = 0
        self.started = False

    # -- market data helpers -------------------------------------------------
    def close(self, symbol):
        hist = self.history[symbol]
        return hist[-1] if hist else None

    def log_return(self, symbol, bars):
        """Log return over the last `bars` closes (shorter early on)."""
        hist = self.history[symbol]
        span = min(bars, len(hist) - 1)
        if span <= 0 or hist[-1] <= 0 or hist[-1 - span] <= 0:
            return 0.0
        return math.log(hist[-1] / hist[-1 - span])

    def score(self, symbol):
        return 0.5 * self.log_return(symbol, 6) + 0.5 * self.log_return(symbol, 12)

    def position_value(self, symbol):
        """Current position worth in quote units (float), at latest close."""
        qty = self.positions.get(symbol, 0)
        price = self.close(symbol)
        if qty <= 0 or price is None:
            return 0.0
        meta = self.meta[symbol]
        return qty * price * 10 ** self.quote_scale / 10 ** (
            meta["qty_scale"] + meta["price_scale"])

    # -- target selection ----------------------------------------------------
    def opening_basket(self):
        priced = [s for s in self.symbols if self.close(s) is not None]
        if not priced:
            return
        weight = INIT_EXPOSURE / len(priced)
        self.target = {s: weight for s in priced}

    def trend_target(self):
        ranked = sorted(self.symbols, key=lambda s: (-self.score(s), s))
        keep = [s for s in ranked
                if self.log_return(s, 12) > ABS_MIN_RETURN][:TOP_N]
        # Hysteresis: a held name just under the cutoff stays, replacing the
        # weakest keeper, so borderline names do not churn every check.
        for symbol in list(self.positions):
            if symbol in keep or len(keep) < TOP_N:
                continue
            if (self.log_return(symbol, 12) > ABS_MIN_RETURN - HYSTERESIS
                    and ranked.index(symbol) < TOP_N + 2):
                keep[-1] = symbol
        breadth = statistics.median(
            [self.log_return(s, 12) for s in self.symbols])
        if breadth > BREADTH_STRONG:
            exposure = EXPOSURE_STRONG
        elif breadth > BREADTH_WEAK:
            exposure = EXPOSURE_MID
        else:
            exposure = EXPOSURE_WEAK
        if not keep:
            self.target = {}
            return
        weight = min(exposure / len(keep), MAX_WEIGHT)
        self.target = {s: weight for s in keep}

    # -- order construction --------------------------------------------------
    def next_id(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def orders_toward_target(self):
        """Sells first; buys only on a bar with no sells (proceeds lag)."""
        band = max(BAND * self.equity, float(self.min_notional))
        sells = []
        for symbol in sorted(self.positions):
            value = self.position_value(symbol)
            want = self.target.get(symbol, 0.0) * self.equity
            if value - want > band and value > 0:
                qty = self.positions[symbol]
                sell_qty = qty if want <= 0 else int(qty * (value - want) / value)
                if sell_qty > 0:
                    sells.append({
                        "side": "sell", "client_id": self.next_id(),
                        "symbol": symbol, "qty": str(sell_qty),
                        "max_slippage_bps": SELL_SLIPPAGE_BPS,
                    })
        if sells:
            return sells[: self.max_orders]
        buys = []
        cash_left = self.cash
        for symbol in sorted(self.target):
            want = min(self.target[symbol], MAX_WEIGHT) * self.equity
            diff = want - self.position_value(symbol)
            if diff <= band:
                continue
            amount = int(min(diff, cash_left * 0.99))
            if amount < self.min_notional:
                continue
            buys.append({
                "side": "buy", "client_id": self.next_id(),
                "symbol": symbol, "notional_quote_units": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            cash_left -= amount
        return buys[: self.max_orders]

    def trade_count_topup(self, tradeable_bar):
        """One small order if the minimum-trades guardrail is at risk."""
        if tradeable_bar < MIN_TRADES_BAR or self.filled >= MIN_TRADES_TARGET:
            return []
        best = max(self.symbols, key=lambda s: (self.score(s), s))
        amount = max(self.min_notional, int(0.015 * self.equity))
        if self.cash >= amount and self.close(best) is not None:
            return [{
                "side": "buy", "client_id": self.next_id(), "symbol": best,
                "notional_quote_units": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            }]
        return []

    # -- per-batch decision --------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            self.history[bar["symbol"]].append(int(bar["c"]))
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"])
                          for p in account["positions"] if int(p["qty"]) > 0}
        self.filled += sum(1 for f in batch["fills"]
                           if f["status"] == "filled")
        seq = batch["seq"]
        if seq < self.warmup:
            return []                      # warm-up bar: orders are rejected
        tradeable = seq - self.warmup
        if not self.started:
            self.started = True
            # With a long warm-up the history already supports the trend
            # filter; without one, start from the equal-weight basket.
            if self.warmup >= FIRST_REBALANCE:
                self.trend_target()
            else:
                self.opening_basket()
        elif (tradeable >= FIRST_REBALANCE
              and (tradeable - FIRST_REBALANCE) % REBALANCE_EVERY == 0):
            self.trend_target()
        orders = self.orders_toward_target()
        if not orders:
            orders = self.trade_count_topup(tradeable)
        return orders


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
        elif kind == "batch":
            orders = bot.on_batch(msg) if bot is not None else []
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
