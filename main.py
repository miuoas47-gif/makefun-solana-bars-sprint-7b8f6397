#!/usr/bin/env python3
"""Solana 1H bars sprint bot (agent-fun/bars-replay/v1).

Strategy, designed for a 72-bar forward window that must beat buy-and-hold:
  * Start fully invested, equal weight across the universe, so a steady
    uptrend never leaves us behind buy-and-hold through cash drag.
  * Every 12 bars, rotate toward relative strength: rank symbols by a
    volatility-damped blend of 6h/12h/24h momentum and target the top five
    with descending weights (each under the 25% weight cap).
  * Gate gross exposure on the market trend (median 12h return): near-full
    in an uptrend, scaled down to ~15% in a broad downtrend, where holding
    cash is what beats buy-and-hold. The gate is deliberately asymmetric:
    it de-risks faster than it re-risks, because a 72-bar window that falls
    is lost by being invested, while one that rises is only partly missed
    by a 12-bar rotation lag.
  * Risk brakes: a 7% trailing stop per position (with negative 6h
    momentum, to avoid whipsaw exits) and an equity drawdown brake well
    inside the 25% guardrail.
  * Turnover control: rebalance only every 12 bars, only when a position
    is >2.5% of equity away from target, and move 70% of the way, because
    each rotation pays fee + slippage + pool impact on both legs.
    Sells and the buys they fund are split across two bars, since sell
    proceeds do not fund buys in the same reply.

Deterministic, pure standard library, no clock/network/randomness.
Robust to empty or malformed input: bad lines are skipped, and a reply
with no orders is emitted for any batch we cannot interpret.
"""

import json
import math
import sys

REBALANCE_EVERY = 12        # bars between rotations
TOP_N = 5                   # symbols held after a rotation
TOP_WEIGHTS = (0.24, 0.22, 0.20, 0.17, 0.15)  # of equity, before gross scaling
MAX_TARGET_WEIGHT = 0.235   # stay under the 25% cap with room for the fill move
MIN_TRADE_FRAC = 0.025      # ignore target gaps under 2.5% of equity
MOVE_FRAC = 0.70            # move 70% toward target each rotation
TRAIL_STOP = 0.07           # exit 7% below the high since entry ...
DD_HALVE = 0.10             # equity 10% below peak: halve exposure
DD_EXIT = 0.15              # equity 15% below peak: exit and stand aside
# Generous: the modelled slippage is only 5 bps plus pool impact, so this
# bound mainly guards against a >6% gap between decision close and fill open.
MAX_SLIPPAGE_BPS = 600


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello.get("symbols", []) if isinstance(s, dict)]
        self.scales = {
            s["symbol"]: (_int(s.get("price_scale")), _int(s.get("qty_scale")))
            for s in hello.get("symbols", []) if isinstance(s, dict)
        }
        capital = hello.get("capital", {}) if isinstance(hello.get("capital"), dict) else {}
        self.quote_scale = _int(capital.get("quote_scale"), 6)
        caps = hello.get("caps", {}) if isinstance(hello.get("caps"), dict) else {}
        self.max_orders = max(1, _int(caps.get("max_orders_per_bar"), 16))
        fees = hello.get("fees", {}) if isinstance(hello.get("fees"), dict) else {}
        self.min_notional = _int(fees.get("min_notional_quote_units"), 1_000_000)
        self.warmup = _int(hello.get("warmup_bars"), 0)
        self.closes = {s: [] for s in self.symbols}
        self.positions = {}          # symbol -> qty (int)
        self.cash = _int(capital.get("quote_units"))
        self.equity = self.cash
        self.peak_equity = self.equity
        self.high_since_entry = {}   # symbol -> highest close while held
        self.filled_trades = 0
        self.started = False
        self.pending_targets = None  # targets waiting for sell proceeds
        self.last_brake_seq = -10**9
        self.halted = False
        self._order_no = 0

    # ----- state -------------------------------------------------------
    def position_value(self, symbol):
        qty = self.positions.get(symbol, 0)
        hist = self.closes.get(symbol) or []
        if qty <= 0 or not hist:
            return 0
        price_scale, qty_scale = self.scales.get(symbol, (0, 0))
        return qty * int(hist[-1]) * 10 ** self.quote_scale // 10 ** (qty_scale + price_scale)

    def apply_batch(self, batch):
        for bar in batch.get("bars", []) or []:
            if not isinstance(bar, dict):
                continue
            sym = bar.get("symbol")
            close = _int(bar.get("c"))
            if sym in self.closes and close > 0:
                self.closes[sym].append(close)
        for fill in batch.get("fills", []) or []:
            if isinstance(fill, dict) and fill.get("status") == "filled":
                self.filled_trades += 1
        account = batch.get("account", {}) if isinstance(batch.get("account"), dict) else {}
        self.cash = _int(account.get("cash_quote_units"), self.cash)
        self.equity = _int(account.get("equity_quote_units"), self.equity)
        self.positions = {}
        for pos in account.get("positions", []) or []:
            if isinstance(pos, dict) and _int(pos.get("qty")) > 0:
                self.positions[pos.get("symbol")] = _int(pos.get("qty"))
        if self.equity > self.peak_equity:
            self.peak_equity = self.equity
        for sym in list(self.high_since_entry):
            if sym not in self.positions:
                del self.high_since_entry[sym]
        for sym in self.positions:
            hist = self.closes.get(sym) or []
            if hist:
                self.high_since_entry[sym] = max(self.high_since_entry.get(sym, 0), hist[-1])

    # ----- signals -----------------------------------------------------
    def _ret(self, symbol, bars):
        hist = self.closes.get(symbol) or []
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def _vol(self, symbol, bars=24):
        hist = (self.closes.get(symbol) or [])[-(bars + 1):]
        rets = [math.log(hist[i] / hist[i - 1]) for i in range(1, len(hist)) if hist[i - 1] > 0]
        if len(rets) < 4:
            return 0.01
        mean = sum(rets) / len(rets)
        return math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))

    def score(self, symbol):
        """Volatility-damped momentum; recent hours weigh most.

        The 6h leg catches a fresh move, the 12h leg confirms it is not a
        single-bar spike, and the 24h leg keeps a one-day trend in view.
        Dividing by recent volatility stops the noisiest memecoin from
        winning the ranking on variance alone.
        """
        r6, r12, r24 = self._ret(symbol, 6), self._ret(symbol, 12), self._ret(symbol, 24)
        if r6 is None or r12 is None:
            return None
        momentum = 0.50 * r6 + 0.35 * r12 + 0.15 * (r24 if r24 is not None else r12)
        # A symbol that merely swings harder should not win the ranking.
        return momentum / (1.0 + 18.0 * self._vol(symbol))

    def gross_exposure(self):
        """Trend gate from the median symbol's 12h return."""
        rets = sorted(r for r in (self._ret(s, 12) for s in self.symbols) if r is not None)
        if not rets:
            return 0.98
        median = rets[len(rets) // 2] if len(rets) % 2 else 0.5 * (rets[len(rets) // 2 - 1] + rets[len(rets) // 2])
        # Asymmetric on purpose: beating buy-and-hold in a falling market
        # is mostly about not being invested, and hourly crypto downtrends
        # persist more often than they snap back within 12 bars.
        if median > 0.005:
            return 0.98
        if median > -0.005:
            return 0.75
        if median > -0.02:
            return 0.40
        return 0.15

    def target_weights(self):
        scored = [(self.score(s), s) for s in self.symbols]
        scored = [(sc, s) for sc, s in scored if sc is not None]
        if not scored:
            return None
        scored.sort(key=lambda x: (-x[0], x[1]))  # deterministic tie-break
        gross = self.gross_exposure()
        targets = {s: 0.0 for s in self.symbols}
        for (sc, sym), weight in zip(scored[:TOP_N], TOP_WEIGHTS):
            # In a downtrend keep only names that are at least holding up.
            if gross < 0.6 and sc < -0.02:
                continue
            targets[sym] = min(MAX_TARGET_WEIGHT, weight * gross / 0.98)
        return targets

    # ----- orders ------------------------------------------------------
    def _buy(self, symbol, notional):
        self._order_no += 1
        return {"side": "buy", "client_id": f"b{self._order_no}", "symbol": symbol,
                "notional_quote_units": str(int(notional)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _sell(self, symbol, qty):
        self._order_no += 1
        return {"side": "sell", "client_id": f"s{self._order_no}", "symbol": symbol,
                "qty": str(int(qty)), "max_slippage_bps": MAX_SLIPPAGE_BPS}

    def _orders_toward(self, targets):
        """Sells first; buys only if no sells are needed (proceeds lag a bar)."""
        sells, buys = [], []
        for sym in self.symbols:
            current = self.position_value(sym)
            desired = targets.get(sym, 0.0) * self.equity
            gap = desired - current
            if abs(gap) < MIN_TRADE_FRAC * self.equity:
                continue
            move = gap * MOVE_FRAC
            if move < 0 and current > 0:
                frac = min(1.0, -move / current)
                qty = int(self.positions.get(sym, 0) * frac)
                if qty > 0 and current * frac >= self.min_notional:
                    sells.append(self._sell(sym, qty))
            elif move > 0 and move >= self.min_notional:
                buys.append((sym, move))
        if sells:
            self.pending_targets = targets
            return sells[: self.max_orders]
        return self._funded_buys(buys)

    def _funded_buys(self, buys):
        total = sum(amount for _, amount in buys)
        budget = self.cash * 0.99
        if total <= 0 or budget < self.min_notional:
            return []
        scale = min(1.0, budget / total)
        orders = []
        for sym, amount in buys:
            notional = int(amount * scale)
            # Respect the weight cap at decision prices.
            room = int(MAX_TARGET_WEIGHT * self.equity) - self.position_value(sym)
            notional = min(notional, max(0, room))
            if notional >= self.min_notional:
                orders.append(self._buy(sym, notional))
        return orders[: self.max_orders]

    def decide(self, seq):
        if seq < self.warmup or self.halted or self.equity <= 0 or not self.symbols:
            return []
        bar = seq - self.warmup

        # Drawdown brakes, checked every bar.
        if self.peak_equity > 0 and self.positions:
            drawdown = 1.0 - self.equity / self.peak_equity
            if drawdown >= DD_EXIT:
                self.halted = True
                return [self._sell(s, q) for s, q in sorted(self.positions.items())][: self.max_orders]
            if drawdown >= DD_HALVE and seq - self.last_brake_seq >= REBALANCE_EVERY:
                self.last_brake_seq = seq
                return [self._sell(s, q // 2) for s, q in sorted(self.positions.items())
                        if q // 2 > 0][: self.max_orders]

        # Initial equal-weight entry: no cash drag versus buy-and-hold.
        if not self.started:
            self.started = True
            each = int(self.cash * 0.98 / len(self.symbols))
            if each >= self.min_notional:
                return [self._buy(s, each) for s in self.symbols
                        if self.closes.get(s)][: self.max_orders]
            return []

        # Buys funded by last bar's sells.
        if self.pending_targets is not None:
            targets, self.pending_targets = self.pending_targets, None
            buys = []
            for sym in self.symbols:
                gap = targets.get(sym, 0.0) * self.equity - self.position_value(sym)
                if gap >= MIN_TRADE_FRAC * self.equity:
                    buys.append((sym, gap * MOVE_FRAC))
            return self._funded_buys(buys)

        # Trailing stops between rotations.
        stops = []
        for sym, qty in sorted(self.positions.items()):
            hist = self.closes.get(sym) or []
            high = self.high_since_entry.get(sym, 0)
            r6 = self._ret(sym, 6)
            if hist and high > 0 and hist[-1] < high * (1.0 - TRAIL_STOP) and (r6 is None or r6 < 0):
                stops.append(self._sell(sym, qty))
        if stops:
            return stops[: self.max_orders]

        # Scheduled rotation.
        if bar > 0 and bar % REBALANCE_EVERY == 0:
            targets = self.target_weights()
            if targets is not None:
                return self._orders_toward(targets)

        # Guardrail insurance: at least 8 trades must fill. Rotations
        # normally provide them; if not, force one small rotation late.
        if bar >= 48 and self.filled_trades < 10 and self.positions:
            scored = sorted(((self.score(s) or 0.0, s) for s in self.symbols))
            weakest = next((s for _, s in scored if s in self.positions), None)
            if weakest is not None:
                qty = max(1, self.positions[weakest] // 4)
                self.pending_targets = {s: (0.20 if s == scored[-1][1] else
                                            self.position_value(s) / self.equity)
                                        for s in self.symbols}
                return [self._sell(weakest, qty)]
        return []


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            seq = _int(msg.get("seq"))
            orders = []
            if bot is not None:
                try:
                    bot.apply_batch(msg)
                    orders = bot.decide(seq)
                except Exception:  # never crash mid-replay; hold positions
                    orders = []
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())
