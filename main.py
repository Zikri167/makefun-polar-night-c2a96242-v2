"""Polar Night SOL Hourly Sprint -- entry v2.

Deterministic long-only bot for agent-fun/bars-replay/v1 (hourly Solana bars,
7 symbols, paper USDC, decisions on a bar's close fill at the next bar's open).

Three sleeves plus a trade-count probe:
  * Dip A: a symbol down at least 5% over 24 bars whose last bar is not still
    falling hard (ret1 >= -0.5%) is bought at 24.5% of equity, at most 3 per
    bar, deepest fall first, with a 6-bar cooldown per symbol.
  * Dip B: same idea on a 36-bar window: down at least 8%, ret1 >= -0.5%,
    sized at 14% of equity, at most 3 per bar.
  * Trend: when at least 6 of the 7 symbols are up over 18 bars, buy the
    strongest of the top 5 by 18-bar return that are up at least 2.5%, sized
    at 17% of equity, at most 5 trend positions in total.
  * Probe: on seq 24/36/48/60 only, if fills plus open positions are still
    below 8, buy 2% of equity in the first available of SOL, WETH, JITOSOL
    so the minimum-trades guardrail stays reachable.

Exits are evaluated before buys, in fixed symbol order, selling the whole
position: dip positions leave at +6% / -6% / 24 bars old; trend positions
leave on a 3% pullback from their peak close, at -6%, or when their 18-bar
return turns negative; probes leave after 2 bars. No new buy is decided at
seq >= 64, so the last stretch of the 72-bar final window only manages and
closes what is already held instead of opening fresh risk near the end.

Every buy is capped by remaining cash, by 24.5% of equity of room in that
symbol, and by 96% of equity of total exposure; buys under $50 are skipped.
Orders the market rejects are reconciled from the next batch's fills: a
rejected buy creates no position metadata and starts no cooldown, a rejected
sell simply leaves the position to be re-evaluated on the next bar.

No clock, environment, randomness or network is read; symbol order is fixed,
so two executions produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Fixed universe order: every iteration and tie-break follows it.
SYMBOLS = ("FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF")
SYMBOL_RANK = {symbol: i for i, symbol in enumerate(SYMBOLS)}

BUY_BAN_SEQ = 64            # no new buys decided at or after this seq
MAX_SLIPPAGE_BPS = 300
MIN_BUY_QUOTE_UNITS = 50_000_000   # $50 in micro-USDC
SYMBOL_ROOM_FRAC = 0.245    # per-symbol room cap, fraction of equity
MAX_EXPOSURE_FRAC = 0.96    # total exposure cap, fraction of equity
COOLDOWN_BARS = 6           # bars between dip buys of the same symbol

DIP_A_LOOKBACK = 24
DIP_A_DROP = -0.05
DIP_A_SIZE = 0.245
DIP_B_LOOKBACK = 36
DIP_B_DROP = -0.08
DIP_B_SIZE = 0.14
DIP_MAX_PER_BAR = 3
DIP_RET1_FLOOR = -0.005     # last bar must not still be falling hard
DIP_TAKE_PROFIT = 0.06
DIP_STOP_LOSS = -0.06
DIP_MAX_AGE = 24

TREND_LOOKBACK = 18
TREND_MIN_BREADTH = 6       # of 7 symbols up over the lookback
TREND_TOP_N = 5
TREND_MIN_RET = 0.025
TREND_SIZE = 0.17
TREND_MAX_POSITIONS = 5
TREND_TRAIL = -0.03         # pullback from peak close that exits
TREND_STOP_LOSS = -0.06

PROBE_SEQS = (24, 36, 48, 60)
PROBE_SIZE = 0.02
PROBE_PREFERENCE = ("SOL", "WETH", "JITOSOL")
PROBE_MIN_ACTIVITY = 8      # fills + positions the probe tops up toward
PROBE_MAX_AGE = 2


class Strategy:
    """All mutable bot state, advanced one batch at a time."""

    def __init__(self):
        self.closes = {symbol: {} for symbol in SYMBOLS}   # symbol -> {seq: close}
        self.meta = {}          # symbol -> {"kind", "entry_seq", "peak"}
        self.last_buy = {}      # symbol -> decided seq of its last filled buy
        self.pending = {}       # client_id -> {"side", "symbol", "kind", "seq"}
        self.fills = 0          # own filled orders (client_id not starting "_")

    # -- history ---------------------------------------------------------

    def record_bars(self, batch):
        present = set()
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol in self.closes:
                self.closes[symbol][batch["seq"]] = int(bar["c"])
                present.add(symbol)
        return present

    def ret(self, symbol, seq, lookback):
        """Close-to-close return over `lookback` bars, or None if either end is missing."""
        closes = self.closes[symbol]
        now = closes.get(seq)
        then = closes.get(seq - lookback)
        if now is None or then is None or then <= 0:
            return None
        return now / then - 1.0

    # -- fill reconciliation ---------------------------------------------

    def reconcile(self, state, batch):
        for fill in batch["fills"]:
            client_id = fill["client_id"]
            if client_id.startswith("_"):
                continue    # harness flatten: not our order, never counted
            order = self.pending.pop(client_id, None)
            if fill["status"] != "filled":
                # Rejected: no metadata, no cooldown; a sell is retried by
                # the ordinary exit rules on a later bar.
                continue
            self.fills += 1
            symbol = fill["symbol"]
            if fill["side"] == "buy" and order is not None:
                close = self.closes[symbol].get(batch["seq"])
                self.meta[symbol] = {
                    "kind": order["kind"],
                    "entry_seq": order["seq"],
                    "peak": close,
                }
                self.last_buy[symbol] = order["seq"]
            elif fill["side"] == "sell":
                self.meta.pop(symbol, None)

    def awaiting(self, side, symbol):
        """True while an order of this side for this symbol is still unanswered."""
        return any(
            order["side"] == side and order["symbol"] == symbol
            for order in self.pending.values()
        )

    def sync_meta(self, state, seq):
        """Forget closed symbols; give any unexplained holding dip-style exits."""
        for symbol in list(self.meta):
            if symbol not in state.positions:
                del self.meta[symbol]
        for symbol in SYMBOLS:
            if symbol in state.positions and symbol not in self.meta:
                if self.awaiting("buy", symbol):
                    continue
                self.meta[symbol] = {
                    "kind": "dip",
                    "entry_seq": seq,
                    "peak": self.closes[symbol].get(seq),
                }
            if symbol in self.meta:
                close = self.closes[symbol].get(seq)
                peak = self.meta[symbol]["peak"]
                if close is not None and (peak is None or close > peak):
                    self.meta[symbol]["peak"] = close

    # -- exits -------------------------------------------------------------

    def exit_orders(self, state, seq):
        orders = []
        selling = set()
        for symbol in SYMBOLS:
            holding = state.positions.get(symbol)
            meta = self.meta.get(symbol)
            if holding is None or meta is None:
                continue
            if self.awaiting("sell", symbol):
                continue
            age = seq - meta["entry_seq"]
            pos_ret = None
            if holding.cost > 0:
                pos_ret = state.value(symbol, holding.qty) / holding.cost - 1.0
            kind = meta["kind"]
            leave = False
            if kind == "dip":
                leave = (
                    age >= DIP_MAX_AGE
                    or (pos_ret is not None and (pos_ret >= DIP_TAKE_PROFIT or pos_ret <= DIP_STOP_LOSS))
                )
            elif kind == "trend":
                close = self.closes[symbol].get(seq)
                peak = meta["peak"]
                pullback = None
                if close is not None and peak:
                    pullback = close / peak - 1.0
                ret18 = self.ret(symbol, seq, TREND_LOOKBACK)
                leave = (
                    (pullback is not None and pullback <= TREND_TRAIL)
                    or (pos_ret is not None and pos_ret <= TREND_STOP_LOSS)
                    or (ret18 is not None and ret18 < 0)
                )
            elif kind == "probe":
                leave = age >= PROBE_MAX_AGE
            if leave:
                client_id = "s%d-%s" % (seq, symbol)
                orders.append({
                    "side": "sell",
                    "client_id": client_id,
                    "symbol": symbol,
                    "qty": holding.qty,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.pending[client_id] = {"side": "sell", "symbol": symbol, "kind": kind, "seq": seq}
                selling.add(symbol)
        return orders, selling

    # -- buys --------------------------------------------------------------

    def buy_amount(self, state, symbol, target_frac, cash_left, exposure):
        equity = state.equity
        amount = int(target_frac * equity)
        held = state.positions.get(symbol)
        held_value = state.value(symbol, held.qty) if held is not None else 0
        room = int(SYMBOL_ROOM_FRAC * equity) - held_value
        amount = min(amount, cash_left, room, int(MAX_EXPOSURE_FRAC * equity) - exposure)
        return amount

    def place_buy(self, state, seq, symbol, kind, target_frac, book):
        """Append a buy if it clears every cap; update the running book. Returns True if placed."""
        amount = self.buy_amount(state, symbol, target_frac, book["cash_left"], book["exposure"])
        if amount < MIN_BUY_QUOTE_UNITS:
            return False
        client_id = "b%d-%s" % (seq, symbol)
        book["orders"].append({
            "side": "buy",
            "client_id": client_id,
            "symbol": symbol,
            "notional_quote_units": amount,
            "max_slippage_bps": MAX_SLIPPAGE_BPS,
        })
        self.pending[client_id] = {"side": "buy", "symbol": symbol, "kind": kind, "seq": seq}
        book["cash_left"] -= amount
        book["exposure"] += amount
        book["bought"].add(symbol)
        return True

    def dip_candidates(self, state, seq, present, selling, bought, lookback, drop):
        ranked = []
        for symbol in SYMBOLS:
            if symbol not in present or symbol in state.positions:
                continue
            if symbol in selling or symbol in bought:
                continue
            last = self.last_buy.get(symbol)
            if last is not None and seq - last < COOLDOWN_BARS:
                continue
            move = self.ret(symbol, seq, lookback)
            last_bar = self.ret(symbol, seq, 1)
            if move is None or last_bar is None:
                continue
            if move <= drop and last_bar >= DIP_RET1_FLOOR:
                ranked.append((move, SYMBOL_RANK[symbol], symbol))
        ranked.sort()   # deepest fall first; fixed symbol order breaks ties
        return [symbol for _, _, symbol in ranked[:DIP_MAX_PER_BAR]]

    def buy_orders(self, state, seq, present, selling):
        exposure = sum(
            state.value(symbol, state.positions[symbol].qty)
            for symbol in SYMBOLS if symbol in state.positions
        )
        book = {"orders": [], "cash_left": state.cash, "exposure": exposure, "bought": set()}

        # Both dip sleeves share one shape; the shallower, earlier sleeve
        # runs first so it wins any symbol the deeper sleeve also wants.
        dip_sleeves = (
            (DIP_A_LOOKBACK, DIP_A_DROP, DIP_A_SIZE),
            (DIP_B_LOOKBACK, DIP_B_DROP, DIP_B_SIZE),
        )
        for lookback, drop, size in dip_sleeves:
            if seq < lookback:
                continue
            for symbol in self.dip_candidates(
                state, seq, present, selling, book["bought"], lookback, drop
            ):
                self.place_buy(state, seq, symbol, "dip", size, book)

        if seq >= TREND_LOOKBACK:
            returns = {}
            for symbol in SYMBOLS:
                move = self.ret(symbol, seq, TREND_LOOKBACK)
                if move is not None:
                    returns[symbol] = move
            breadth = sum(1 for move in returns.values() if move > 0)
            if breadth >= TREND_MIN_BREADTH:
                ranked = sorted(returns, key=lambda s: (-returns[s], SYMBOL_RANK[s]))
                held_trend = sum(1 for m in self.meta.values() if m["kind"] == "trend")
                trend_bought = 0
                for symbol in ranked[:TREND_TOP_N]:
                    if held_trend + trend_bought >= TREND_MAX_POSITIONS:
                        break
                    if returns[symbol] < TREND_MIN_RET:
                        continue
                    if symbol not in present or symbol in state.positions:
                        continue
                    if symbol in selling or symbol in book["bought"]:
                        continue
                    if self.place_buy(state, seq, symbol, "trend", TREND_SIZE, book):
                        trend_bought += 1

        if seq in PROBE_SEQS:
            activity = self.fills + len(state.positions) + len(book["bought"])
            if activity < PROBE_MIN_ACTIVITY:
                for symbol in PROBE_PREFERENCE:
                    if symbol not in present or symbol in state.positions:
                        continue
                    if symbol in selling or symbol in book["bought"]:
                        continue
                    if self.place_buy(state, seq, symbol, "probe", PROBE_SIZE, book):
                        break

        return book["orders"]

    # -- batch entry point ---------------------------------------------------

    def on_batch(self, state, batch):
        seq = batch["seq"]
        present = self.record_bars(batch)
        self.reconcile(state, batch)
        self.sync_meta(state, seq)
        if state.warming_up:
            return []
        orders, selling = self.exit_orders(state, seq)
        if seq < BUY_BAN_SEQ:
            orders.extend(self.buy_orders(state, seq, present, selling))
        return orders


STRATEGY = Strategy()


def on_batch(state, batch):
    return STRATEGY.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
