"""BTC scalp race bot (btc-race-4h-20261201-1000) — core rider + gentle trim.

Strategy (validated in a local exact simulator against grade-local):
  * Build a $900 core in $100 slices on dips: price at least 50bp below the
    60-bar high, or 25bp below SMA20, or 20bp below SMA10. First entry buys
    3 slices at once, then 1 slice per further dip (3-bar cooldown).
  * Hold the leg with a LATCHED trailing stop: once the leg is +40bp above
    its average cost, exit everything if the price falls 100bp below the
    leg's running peak. In a steady climb the peak keeps rising and the
    pullbacks stay under 100bp, so the leg rides to the end; in a breakdown
    it exits fast. Hard stop -400bp.
  * Trim: sell 1 slice at +70bp above average cost, re-arming every 45 bars.
    Banks a little and keeps trade count up in choppy windows.
  * After a trailing-stop exit, a new leg needs the regime filter
    (SMA20 >= SMA60) before re-entering, so a steady decline is not
    rebought. A timed probe buys $300 after 70 flat bars so the bot never
    sits idle for a whole window. At most 3 legs per window.
  * Position is always read from the harness account (state.positions), so
    a rejected order can never desync the strategy state. Deterministic:
    no clock, no randomness, no files, no network.

Backtest (local simulator, exact integer port of the harness engine,
verified identical to grade-local to the cent on this bot):
  dev 24h: +$22.50 net, 53 trades, max DD 3.10%, fees $2.33
  OOS 24h (22 Nov kit): +$16.30 net, 52 trades, max DD 1.28%
  29 Nov 4h race window: -$4.60 net, 25 trades, max DD 1.25%
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
LOT = 100_000_000            # $100 in quote units (min buy / min notional)
SIZE = 900_000_000           # $900 leg target
FIRST_LOTS = 3               # slices bought on the first dip of a leg
PROBE_SIZE = 300_000_000     # $300 timed probe buy
DIP_BP = 50                  # dip vs 60-bar high (bp)
ARM_BP = 40                  # trailing stop arms once leg gain >= this
TRAIL_BP = 100               # trailing stop: peak - this (bp)
STOP_BP = 400                # hard stop vs average cost (bp)
TIME_STOP = 10000            # bars (effectively off for 240/1440-bar windows)
TRIM_BP = 70                 # trim rung: sell 1 slice at this gain (bp)
TRIM_N = 1                   # slices sold per trim
TRIM_COOL_BARS = 45          # bars before the trim re-arms
MAX_LEGS = 3
PROBE_BARS = 70              # flat bars before the timed probe fires
SLIP = 300                   # max_slippage_bps on every order
MIN_NOTIONAL = 100_000_000   # $100


class Bot:
    def __init__(self):
        self.closes = []
        self.cool = 0
        self.flat_bars = 0
        self.legs = 0
        self.peak = None
        self.first_seq = None
        self.armed = False
        self.broken = False
        self.trim_cool = 0
        self.qty_scale = 8
        self.price_scale = 5
        self.quote_scale = 6

    # ---- helpers ------------------------------------------------------
    def value(self, qty, price):
        return qty * price * 10 ** self.quote_scale // 10 ** (self.qty_scale + self.price_scale)

    def avg_price(self, holding):
        return holding.cost * 10 ** (self.qty_scale + self.price_scale) // (holding.qty * 10 ** self.quote_scale)

    def dip(self, price):
        c = self.closes
        s20 = sum(c[-20:]) // 20
        s10 = sum(c[-10:]) // 10
        hi60 = max(c[-60:])
        return ((price - hi60) * 10000 // hi60 <= -DIP_BP
                or (price - s20) * 10000 // s20 <= -25
                or (price - s10) * 10000 // s10 <= -20)

    def buy_lots(self, amount):
        n = max(1, amount // LOT)
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": LOT, "max_slippage_bps": SLIP}
                for _ in range(n)]

    def sell_lots(self, price, n, qty):
        # Sell ~$102 of qty per lot; a remainder below $100 notional is only
        # sold when it is the whole remaining position (the engine exempts a
        # full-position sell from the min-notional rule).
        orders = []
        remaining = qty
        for _ in range(n):
            if remaining <= 0:
                break
            q = (LOT + 2_000_000) * 10 ** (self.qty_scale + self.price_scale) // (price * 10 ** self.quote_scale)
            q = min(q, remaining)
            if q != remaining and self.value(q, price) < MIN_NOTIONAL:
                q = remaining
            orders.append({"side": "sell", "symbol": SYMBOL,
                           "qty": q, "max_slippage_bps": SLIP})
            remaining -= q
        return orders

    def close_leg(self, state, price, qty):
        self.peak = None
        self.first_seq = None
        self.armed = False
        self.legs += 1
        self.broken = True
        return self.sell_lots(price, 99, qty)

    def start_leg(self, state):
        self.flat_bars = 0
        self.cool = 3
        self.peak = state.close(SYMBOL)
        self.first_seq = None
        self.armed = False
        self.broken = False

    # ---- per-batch decision -------------------------------------------
    def on_batch(self, state, batch):
        # Read the harness scales once (fixed for this bounty, but read them
        # from hello rather than assuming them).
        sym = state.symbols.get(SYMBOL)
        if sym is not None:
            self.qty_scale = sym["qty_scale"]
            self.price_scale = sym["price_scale"]
        self.quote_scale = state.hello["capital"]["quote_scale"]

        price = state.close(SYMBOL)
        if price is None:
            return []
        self.closes.append(price)
        if len(self.closes) < 61:
            return []

        seq = state.seq
        if self.cool > 0:
            self.cool -= 1
        held = state.positions.get(SYMBOL)
        qty = held.qty if held else 0
        sma20 = sum(self.closes[-20:]) // 20
        sma60 = sum(self.closes[-60:]) // 60
        filt_ok = (not self.broken) or sma20 >= sma60

        if qty > 0:
            if self.peak is None or price > self.peak:
                self.peak = price
            if self.first_seq is None:
                self.first_seq = seq
            avg = self.avg_price(held)
            gain = (price - avg) * 10000 // avg
            if gain <= -STOP_BP or seq - self.first_seq >= TIME_STOP:
                return self.close_leg(state, price, qty)
            if gain >= ARM_BP:
                self.armed = True
            if self.armed and (self.peak - price) * 10000 // self.peak >= TRAIL_BP:
                return self.close_leg(state, price, qty)
            # Gentle trim: bank 1 slice at +60bp, re-arming every 30 bars.
            if self.trim_cool > 0:
                self.trim_cool -= 1
            if gain >= TRIM_BP and self.trim_cool <= 0:
                self.trim_cool = TRIM_COOL_BARS
                orders = self.sell_lots(price, TRIM_N, qty)
                if qty - sum(o["qty"] for o in orders) <= 0:
                    return self.close_leg(state, price, qty)
                return orders
            # Keep building the leg on further dips.
            if self.cool <= 0 and self.value(qty, price) < SIZE and self.dip(price):
                self.cool = 3
                return self.buy_lots(min(LOT, state.cash // LOT * LOT))
            return []

        # Flat: probe may fire even after a breakdown; full legs need the
        # regime filter once a leg has closed on a breakdown.
        self.flat_bars += 1
        if self.legs >= MAX_LEGS:
            return []
        if PROBE_BARS and self.flat_bars >= PROBE_BARS and self.cool <= 0:
            self.start_leg(state)
            return self.buy_lots(min(PROBE_SIZE, state.cash // LOT * LOT))
        if not filt_ok:
            return []
        if self.dip(price) and self.cool <= 0:
            self.start_leg(state)
            n = min(FIRST_LOTS, state.cash // LOT)
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": LOT, "max_slippage_bps": SLIP}
                    for _ in range(max(1, n))]
        return []


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
