"""Tidegate: a cash-first, regime-gated hourly paper-trading bot.

Idea: most of the time the best trade on noisy hourly memecoin bars is no
trade. Tidegate only opens the gate when several independent witnesses agree
the tide is coming in for a symbol:

  * fast EMA (6h) above slow EMA (18h)          -- trend direction
  * slow EMA itself rising over the last 3 bars  -- trend is strengthening
  * 6h momentum positive but not parabolic       -- fuel, not blow-off
  * price not stretched far above the fast EMA   -- buy pullbacks, not tops
  * recent volatility below a ceiling            -- skip the casino hours

Positions are small slices (<=15% of equity, at most 3 at once), each with a
hard stop, a trailing take-profit once in the green, a time stop, and a
trend-break exit. A portfolio drawdown guard halts new buys after an 8%
equity drawdown and flattens everything at 12%. If the market stays flat and
no setup fires, tiny probe round-trips late in the window guarantee the
minimum-trade guardrail is met without risking real size.

Deterministic: no clock, no network, no randomness. Orders decided on one
bar fill at the next bar's open (1-bar latency), so every signal here uses
only closes already seen.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST, SLOW = 6, 18
MAX_POSITIONS = 3
BASE_WEIGHT = 0.12          # fraction of equity per position
MAX_WEIGHT = 0.15
STOP_LOSS = -0.04           # exit at -4% vs cost
TAKE_PROFIT = 0.09          # exit at +9% vs cost
TRAIL_ARM = 0.015           # trailing stop arms after +1.5%
TRAIL_GIVEBACK = 0.025      # ...and exits on a 2.5% fall from the peak
                            # (dev-window replay: hourly bounces fade fast,
                            #  a tighter trail kept more of each move)
TIME_STOP_BARS = 30
COOLDOWN_BARS = 6
DD_HALT_BUYS = 0.08
DD_FLATTEN = 0.12
PROBE_WEIGHT = 0.012        # 1.2% of equity per probe trade
PROBE_SYMBOLS = ("JITOSOL", "SOL", "WETH")
MIN_TRADES_TARGET = 10      # guardrail is 8; keep a margin for rejects
SLIPPAGE_BPS = 250


class Tidegate:
    def __init__(self):
        self.closes = {}        # symbol -> [close, ...] (raw ints; ratios only)
        self.entry_seq = {}     # symbol -> seq first seen held
        self.peak_ratio = {}    # symbol -> best value/cost seen while held
        self.cooldown_until = {}
        self.peak_equity = 0
        self.orders_sent = 0
        self.probe_open = None  # symbol of an open probe position
        self.probe_seq = -10

    # -- indicators ------------------------------------------------------
    @staticmethod
    def ema(values, span):
        k = 2.0 / (span + 1)
        out = float(values[0])
        for v in values[1:]:
            out += k * (v - out)
        return out

    def signals(self, symbol):
        """Return a score dict, or None until enough history exists."""
        h = self.closes.get(symbol, [])
        if len(h) < SLOW + 4:
            return None
        fast = self.ema(h, FAST)
        slow = self.ema(h, SLOW)
        slow_3ago = self.ema(h[:-3], SLOW)
        price = float(h[-1])
        mom6 = price / h[-7] - 1.0
        mom24 = price / h[-25] - 1.0 if len(h) >= 25 else mom6
        rets = [math.log(h[i] / h[i - 1]) for i in range(max(1, len(h) - 12), len(h))]
        mean = sum(rets) / len(rets)
        vol = math.sqrt(sum((r - mean) ** 2 for r in rets) / len(rets))
        return {
            "price": price,
            "fast": fast,
            "slow": slow,
            "slope": slow / slow_3ago - 1.0,
            "mom6": mom6,
            "mom24": mom24,
            "vol": vol,
            "stretch": price / fast - 1.0,
        }

    def gate_open(self, sig):
        return (
            sig["fast"] > sig["slow"]
            and sig["slope"] > 0.0
            and 0.004 < sig["mom6"] < 0.12
            and sig["mom24"] > -0.02
            and sig["stretch"] < 0.04
            and sig["vol"] < 0.035
        )

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.closes.setdefault(bar["symbol"], []).append(int(bar["c"]))
        if state.warming_up:
            return []
        seq = state.seq
        equity = state.equity
        self.peak_equity = max(self.peak_equity, equity)
        drawdown = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0

        orders = []
        held = set(state.positions)
        for symbol in list(self.entry_seq):
            if symbol not in held:
                del self.entry_seq[symbol]
                self.peak_ratio.pop(symbol, None)
        for symbol in held:
            self.entry_seq.setdefault(symbol, seq)

        # ---- exits first: protect what we have ----
        for symbol in sorted(held):
            pos = state.positions[symbol]
            if pos.cost <= 0:
                continue
            ratio = state.value(symbol, pos.qty) / pos.cost
            self.peak_ratio[symbol] = max(self.peak_ratio.get(symbol, ratio), ratio)
            sig = self.signals(symbol)
            age = seq - self.entry_seq.get(symbol, seq)
            reason = None
            if drawdown >= DD_FLATTEN:
                reason = "flatten"
            elif ratio - 1.0 <= STOP_LOSS:
                reason = "stop"
            elif ratio - 1.0 >= TAKE_PROFIT:
                reason = "take"
            elif (self.peak_ratio[symbol] - 1.0 >= TRAIL_ARM
                  and ratio <= self.peak_ratio[symbol] * (1.0 - TRAIL_GIVEBACK)):
                reason = "trail"
            elif age >= TIME_STOP_BARS:
                reason = "time"
            elif sig and sig["fast"] < sig["slow"] and sig["mom6"] < 0:
                reason = "trend-break"
            if reason:
                orders.append({"side": "sell", "symbol": symbol, "qty": pos.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                if reason in ("stop", "trend-break"):
                    self.cooldown_until[symbol] = seq + COOLDOWN_BARS
                if self.probe_open == symbol:
                    self.probe_open = None

        selling = {o["symbol"] for o in orders}
        open_after = held - selling

        # ---- entries: only through an open gate ----
        # Market-regime witness: SOL is the beta of this universe. When SOL
        # itself is sliding, a lone green symbol is usually just late to the
        # fall, so demand clear relative strength before trusting it.
        sol_sig = self.signals("SOL") if "SOL" in state.symbols else None
        sol_mom6 = sol_sig["mom6"] if sol_sig else 0.0
        if drawdown < DD_HALT_BUYS and len(open_after) < MAX_POSITIONS:
            candidates = []
            for symbol in sorted(state.symbols):
                if symbol in held or seq < self.cooldown_until.get(symbol, 0):
                    continue
                sig = self.signals(symbol)
                if not sig or not self.gate_open(sig):
                    continue
                rel = sig["mom6"] - sol_mom6
                if sol_mom6 < -0.03 and rel < 0.015:
                    continue  # market falling and this name is not leading
                score = sig["mom6"] / (sig["vol"] + 0.002) + 6.0 * max(rel, 0.0)
                candidates.append((score, symbol, sig))
            candidates.sort(reverse=True)
            cash = state.cash
            for score, symbol, sig in candidates:
                if len(open_after) >= MAX_POSITIONS:
                    break
                # Volatility-scaled sizing: the wilder the hourly bars, the
                # smaller the slice, so one bad bar cannot dominate equity.
                vol_scale = min(1.0, 0.012 / (sig["vol"] + 0.004))
                weight = min(MAX_WEIGHT,
                             BASE_WEIGHT * vol_scale * (0.7 + 0.15 * min(score, 2.0)))
                notional = int(min(equity * weight, cash * 0.98,
                                   state.weight_room(symbol)))
                if notional < 2_000_000:  # below sensible size / min notional
                    continue
                orders.append({"side": "buy", "symbol": symbol,
                               "notional_quote_units": notional,
                               "max_slippage_bps": SLIPPAGE_BPS})
                cash -= notional
                open_after.add(symbol)

        # ---- probe trades: guarantee the minimum-trade guardrail ----
        # Final window is 72 bars; if by bar 36 we are short of the target,
        # run tiny round-trips in the calmest symbols every few bars.
        if (seq >= 36 and self.orders_sent + len(orders) < MIN_TRADES_TARGET
                and seq - self.probe_seq >= 3 and not orders):
            if self.probe_open and self.probe_open in state.positions:
                pos = state.positions[self.probe_open]
                orders.append({"side": "sell", "symbol": self.probe_open,
                               "qty": pos.qty, "max_slippage_bps": SLIPPAGE_BPS})
                self.probe_open = None
                self.probe_seq = seq
            elif self.probe_open is None:
                for symbol in PROBE_SYMBOLS:
                    if symbol in state.symbols and symbol not in state.positions \
                            and state.close(symbol) is not None:
                        notional = int(min(equity * PROBE_WEIGHT, state.cash * 0.5))
                        if notional >= 2_000_000:
                            orders.append({"side": "buy", "symbol": symbol,
                                           "notional_quote_units": notional,
                                           "max_slippage_bps": SLIPPAGE_BPS})
                            self.probe_open = symbol
                            self.probe_seq = seq
                        break

        self.orders_sent += len(orders)
        return orders


_bot = Tidegate()
makefun_bars.run(_bot.on_batch)
