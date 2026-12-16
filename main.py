"""Solana hourly bars bot: market-trend exposure timing with concentrated leaders.

Protocol: agent-fun/bars-replay/v1 (hello / batch / done JSON lines on stdin,
one reply line per batch on stdout). Python standard library only, fully
deterministic: no clock, no environment, no randomness.

Strategy (chosen by backtesting on the kit dev window, rolling 72h windows,
a mirrored uptrend version, and drift-neutral block-bootstrap paths, with
next-open fills, 10bps fee, 5bps slippage and pool-depth price impact):

- Bar 0 (first scored bar): buy a small equal-weight basket of every symbol
  with 20% of capital. This keeps some participation if the market rips
  immediately (buy-and-hold captures that move from bar 1) and guarantees
  trade count, while risking only a fifth of capital before any signal.
- Every 12 bars (scored bars 12, 24, 36, 48, 60): read the market trend as
  the equal-weight mean 12-bar return across the universe.
  - Trend up (mean return > +0.15%): go fully invested, concentrated in the
    top 4 symbols by trailing 24-bar return at ~24.5% of equity each
    (just under the 25% weight cap). Concentration in leaders is how the
    bot can beat equal-weight buy-and-hold in an up market.
  - Trend down (mean return < -0.15%): cut exposure to 25% of equity spread
    equally over all symbols; the rest sits in cash. Avoiding most of a
    downtrend is how the bot beats buy-and-hold in a down market.
  - In between: keep the current exposure (hysteresis band, cuts whipsaw).
- Sells are sent first; buys that need the proceeds go on the next bar
  (a sell's proceeds never fund a buy in the same reply), with up to two
  retries if a buy is refused or only partly reaches its target weight.
- No new regime changes after scored bar 60, so the last rotation has time
  to work before the harness flattens positions at the end of the 72h window.
- Safety fallback: if fewer than 8 fills have happened by scored bar 60
  (the guardrail minimum), buy small slices of symbols not held.

Short-horizon (6h) momentum, EMA crosses, breakouts and dip-buying were all
backtested and rejected: they churned (round-trip cost is roughly 40-70bps
with fees, slippage and pool impact) and lagged buy-and-hold badly in the
mirrored uptrend. The 12h market-timing signal with 12h checks was the
robust plateau across regimes, not a single-window optimum.
"""

import json
import sys

INIT_FRACTION = 0.20       # initial equal-weight basket, share of capital
DOWN_EXPOSURE = 0.25       # exposure kept in a downtrend, share of equity
BAND = 0.0015              # hysteresis band on the 12-bar index return
CHECK_EVERY = 12           # bars between regime checks
FIRST_CHECK = 12           # first scored bar a regime check runs on
LAST_CHECK = 60            # last scored bar a regime check runs on
TOP_K = 4                  # symbols held at full exposure
TARGET_WEIGHT = 0.245      # per-symbol target at full exposure (< 25% cap)
MAX_SLIPPAGE_BPS = 1000    # generous: fills matter more than gap protection
MIN_TRADES = 8             # guardrail minimum


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.warmup = hello.get("warmup_bars", 0)
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.closes = {s: [] for s in self.symbols}   # float closes, oldest first
        self.latest = {}                              # symbol -> last bar dict
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}                           # symbol -> qty (int, qty_scale)
        self.exposure = INIT_FRACTION
        self.pending = None                           # {symbol: target weight}
        self.pending_tries = 0
        self.fills = 0
        self.started = False
        self.order_seq = 0

    # -- accounting helpers -------------------------------------------------
    def value(self, symbol, qty=None):
        """Position value in quote units at the latest close (0 if unknown)."""
        if qty is None:
            qty = self.positions.get(symbol, 0)
        bar = self.latest.get(symbol)
        if not qty or bar is None:
            return 0
        meta = self.meta[symbol]
        return (qty * int(bar["c"]) * 10 ** self.quote_scale
                // 10 ** (meta["qty_scale"] + meta["price_scale"]))

    def weight_room(self, symbol):
        room = self.max_weight_bps * self.equity // 10000 - self.value(symbol)
        return room if room > 0 else 0

    def trailing_return(self, symbol, bars):
        closes = self.closes[symbol]
        if len(closes) < 2:
            return None
        n = min(bars, len(closes) - 1)
        base = closes[-1 - n]
        if base <= 0 or closes[-1] <= 0:
            return None          # missing/bad bar: no signal, never divide by 0
        return closes[-1] / base - 1.0

    def index_return(self, bars=12):
        vals = [self.trailing_return(s, bars) for s in self.symbols]
        vals = [v for v in vals if v is not None]
        return sum(vals) / len(vals) if vals else None

    # -- order construction ---------------------------------------------------
    def _cid(self):
        self.order_seq += 1
        return "o%d" % self.order_seq

    def buy_order(self, symbol, notional):
        return {"side": "buy", "client_id": self._cid(), "symbol": symbol,
                "notional_quote_units": str(int(notional)),
                "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def sell_order(self, symbol, qty):
        return {"side": "sell", "client_id": self._cid(), "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def buys_toward(self, target):
        """Buy orders moving each symbol in target {symbol: weight} up to weight."""
        orders = []
        if self.equity <= 0 or self.cash <= 0:
            return orders        # nothing sane to size against / spend
        cash_left = self.cash
        for symbol in self.symbols:
            if symbol not in target or len(orders) >= self.max_orders:
                continue
            bar = self.latest.get(symbol)
            if bar is None or int(bar["c"]) <= 0:
                continue         # no valid price yet: don't buy blind
            want = int(target[symbol] * self.equity) - self.value(symbol)
            notional = min(want, self.weight_room(symbol), cash_left)
            if notional >= self.min_notional:
                orders.append(self.buy_order(symbol, notional))
                cash_left -= notional
        return orders

    def target_weights(self, exposure):
        if exposure <= 0:
            return {}
        if exposure >= 1.0:
            ranked = sorted(
                self.symbols,
                key=lambda s: (-(self.trailing_return(s, 24) or -9.0),
                               self.symbols.index(s)))
            return {s: TARGET_WEIGHT for s in ranked[:TOP_K]}
        return {s: exposure / len(self.symbols) for s in self.symbols}

    # -- main decision --------------------------------------------------------
    def on_batch(self, batch):
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.meta:
                self.latest[symbol] = bar
                scale = 10 ** self.meta[symbol]["price_scale"]
                self.closes[symbol].append(int(bar["c"]) / scale)
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {p["symbol"]: int(p["qty"]) for p in account["positions"]}
        self.fills += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")

        seq = batch["seq"]
        if seq < self.warmup:
            return []                      # warm-up: build history only
        i = seq - self.warmup              # scored bar index

        if not self.started:
            self.started = True
            slice_units = int(INIT_FRACTION * self.cash) // len(self.symbols)
            if slice_units >= self.min_notional:
                return [self.buy_order(s, slice_units)
                        for s in self.symbols if s in self.latest][:self.max_orders]
            return []

        # Buys queued behind last bar's sells (proceeds have now landed).
        if self.pending is not None:
            target = self.pending
            orders = self.buys_toward(target)
            self.pending_tries += 1
            reached = all(self.value(s) >= 0.9 * w * self.equity
                          for s, w in target.items())
            if reached or self.pending_tries >= 3 or not orders:
                self.pending = None
                self.pending_tries = 0
            return orders

        # Regime check every 12 scored bars.
        if FIRST_CHECK <= i <= LAST_CHECK and (i - FIRST_CHECK) % CHECK_EVERY == 0:
            signal = self.index_return(12)
            if signal is None:
                return []
            if signal > BAND:
                new_exposure = 1.0
            elif signal < -BAND:
                new_exposure = DOWN_EXPOSURE
            else:
                new_exposure = self.exposure
            if abs(new_exposure - self.exposure) < 1e-9:
                return []
            self.exposure = new_exposure
            target = self.target_weights(new_exposure)
            orders = []
            for symbol in self.symbols:
                qty = self.positions.get(symbol, 0)
                if not qty:
                    continue
                current = self.value(symbol)
                target_value = target.get(symbol, 0.0) * self.equity
                if target_value <= 0:
                    orders.append(self.sell_order(symbol, qty))
                elif current > target_value * 1.25 and current > 0:
                    sell_qty = qty - int(qty * target_value / current)
                    if sell_qty > 0:
                        orders.append(self.sell_order(symbol, sell_qty))
            orders = orders[:self.max_orders]
            if orders:
                self.pending = target
                self.pending_tries = 0
                return orders
            return self.buys_toward(target)

        # Guardrail fallback: make sure at least MIN_TRADES fills happen.
        if i >= LAST_CHECK and self.fills < MIN_TRADES:
            orders = []
            for symbol in self.symbols:
                if len(orders) >= self.max_orders or self.fills + len(orders) >= MIN_TRADES:
                    break
                if symbol not in self.positions and symbol in self.latest:
                    notional = min(self.cash // 20, self.weight_room(symbol))
                    if notional >= self.min_notional:
                        orders.append(self.buy_order(symbol, notional))
            return orders

        return []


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
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
