#!/usr/bin/env python3
"""Hourly Solana paper-trading bot (agent-fun/bars-replay/v1).

Strategy in one paragraph: start from a near buy-and-hold equal basket so
the first hours are never missed, then rotate toward the strongest few
assets on risk-adjusted momentum (6/12/24h returns scaled by hourly
volatility, plus an EMA trend bonus). Total exposure follows the broad
market: full when breadth and median momentum are positive, cut hard
when the whole complex is falling, so drawdowns are spent partly in
cash. Rebalances happen on a slow cadence and only for meaningful
weight changes, keeping the 15bps fee-plus-slippage toll small.
Trailing stops and an equity drawdown guard protect the 25% limit.

The bot is deterministic: no randomness, no network, no wall clock.
It speaks newline-delimited JSON: reads hello, then batch messages
(each with bars, fills and account state), and answers every batch
with one reply line echoing the batch seq and carrying orders.
"""

import json
import math
import sys

# ---- tunables -------------------------------------------------------------
TOP_N = 4                 # names held after rotation
MAX_WEIGHT = 0.24         # per-asset cap, inside the 2500bps harness cap
MIN_WEIGHT = 0.05         # drop dust targets below this
REBALANCE_EVERY = 5       # bars between scheduled rebalances: the
                          # 6/12/24h momentum signals barely change in
                          # 3h, so a 3-bar cadence mostly churns fees
                          # in chop; stops/regime shifts still act
                          # immediately between scheduled rebalances
DELTA_MIN = 0.035         # min weight change (fraction of equity) to trade
DELTA_MIN_LATE = 0.012    # smaller threshold if trades are still scarce
MAX_SLIPPAGE_BPS = 250    # generous, so thin pools do not reject orders
STOP_FROM_PEAK = 0.92     # trailing stop: 8% below peak close while held
STOP_FROM_COST = 0.90     # hard stop: 10% below average cost
INITIAL_WEIGHT = 0.13     # first-basket weight per asset (7 x 13% = 91%)


def safe_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def median(values):
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def ema_last(closes, period):
    if not closes:
        return 0.0
    k = 2.0 / (period + 1.0)
    value = closes[0]
    for price in closes[1:]:
        value += k * (price - value)
    return value


def trailing_return(closes, hours):
    """Return over the last `hours` bars, using what history exists."""
    if len(closes) < 2 or closes[-1] <= 0:
        return 0.0
    back = min(hours, len(closes) - 1)
    start = closes[-1 - back]
    if start <= 0:
        return 0.0
    return closes[-1] / start - 1.0


def hourly_volatility(closes, lookback=24):
    """Stdev of hourly log returns, floored so quiet names stay sane."""
    rets = []
    window = closes[-(lookback + 1):]
    for prev, cur in zip(window, window[1:]):
        if prev > 0 and cur > 0:
            rets.append(math.log(cur / prev))
    if len(rets) < 3:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


class Bot:
    def __init__(self):
        self.symbols = []            # universe, in hello order
        self.price_scale = {}        # symbol -> decimals in bar prices
        self.qty_scale = {}          # symbol -> decimals in quantities
        self.quote_scale = 6
        self.min_notional = 1_000_000
        self.max_orders = 16
        self.warmup_bars = 0
        self.closes = {}             # symbol -> list of close prices
        self.last_price = {}         # symbol -> most recent close
        self.peak_while_held = {}    # symbol -> peak close since held
        self.peak_equity = 0.0
        self.batches_seen = 0
        self.orders_emitted = 0
        self.deployed = False
        self.last_exposure = None
        self.current_equity = 0.0

    # -- hello --------------------------------------------------------------
    def on_hello(self, msg):
        for entry in msg.get("symbols") or []:
            symbol = entry.get("symbol")
            if not symbol or symbol in self.price_scale:
                continue
            self.symbols.append(symbol)
            self.price_scale[symbol] = safe_int(entry.get("price_scale"), 6)
            self.qty_scale[symbol] = safe_int(entry.get("qty_scale"), 6)
            self.closes[symbol] = []
        capital = msg.get("capital") or {}
        self.quote_scale = safe_int(capital.get("quote_scale"), 6)
        fees = msg.get("fees") or {}
        self.min_notional = safe_int(
            fees.get("min_notional_quote_units"), self.min_notional)
        caps = msg.get("caps") or {}
        self.max_orders = max(1, safe_int(caps.get("max_orders_per_bar"), 16))
        self.warmup_bars = max(0, safe_int(msg.get("warmup_bars"), 0))

    # -- batch intake ---------------------------------------------------------
    def ingest_bars(self, bars):
        for bar in bars or []:
            if not isinstance(bar, dict):
                continue
            symbol = bar.get("symbol")
            if symbol not in self.price_scale:
                if self.symbols:
                    continue  # unknown symbol: not in the hello universe
                # No hello seen: adopt the symbol with default scales.
                self.symbols.append(symbol)
                self.price_scale[symbol] = 6
                self.qty_scale[symbol] = 6
                self.closes[symbol] = []
            close_raw = safe_int(bar.get("c"), 0)
            if close_raw <= 0:
                continue  # partial or empty bar: keep the last price
            price = close_raw / (10 ** self.price_scale[symbol])
            self.closes[symbol].append(price)
            if len(self.closes[symbol]) > 200:
                self.closes[symbol] = self.closes[symbol][-200:]
            self.last_price[symbol] = price

    def account_state(self, account):
        """Return (equity, cash, {symbol: (qty_units, value, avg_cost)})."""
        scale = 10 ** self.quote_scale
        cash = safe_int((account or {}).get("cash_quote_units"), 0) / scale
        equity = safe_int((account or {}).get("equity_quote_units"), 0) / scale
        positions = {}
        for pos in (account or {}).get("positions") or []:
            symbol = pos.get("symbol")
            if symbol not in self.qty_scale:
                continue
            qty_units = safe_int(pos.get("qty"), 0)
            if qty_units <= 0:
                continue
            qty = qty_units / (10 ** self.qty_scale[symbol])
            price = self.last_price.get(symbol, 0.0)
            cost = safe_int(pos.get("cost_quote_units"), 0) / scale
            avg_cost = cost / qty if qty > 0 else 0.0
            positions[symbol] = (qty_units, qty * price, avg_cost)
        if equity <= 0:
            equity = cash + sum(v for _, v, _ in positions.values())
        return equity, cash, positions

    # -- signals --------------------------------------------------------------
    def asset_signal(self, symbol):
        closes = self.closes.get(symbol) or []
        if len(closes) < 2:
            return None
        r6 = trailing_return(closes, 6)
        r12 = trailing_return(closes, 12)
        r24 = trailing_return(closes, 24)
        vol = hourly_volatility(closes)
        momentum = 0.50 * r6 + 0.30 * r12 + 0.20 * r24
        score = momentum / (4.0 * vol + 0.01)
        price = closes[-1]
        if price > ema_last(closes, 12):
            score += 0.30
        else:
            score -= 0.30
        if ema_last(closes, 6) > ema_last(closes, 18):
            score += 0.20
        else:
            score -= 0.20
        return {"r6": r6, "r12": r12, "r24": r24, "vol": vol,
                "score": score, "price": price}

    def target_weights(self, positions):
        """Desired weight per symbol from momentum, trend and risk rules."""
        signals = {}
        for symbol in self.symbols:
            sig = self.asset_signal(symbol)
            if sig is not None:
                signals[symbol] = sig
        if not signals:
            return {}, 0.0

        med_r6 = median([s["r6"] for s in signals.values()])
        med_r12 = median([s["r12"] for s in signals.values()])
        breadth = sum(
            1 for sym, s in signals.items()
            if s["price"] > ema_last(self.closes[sym], 12)
        ) / len(signals)

        # Broad-market exposure: lean in with the complex, hide in cash
        # when it falls together. Beating buy-and-hold is mostly about
        # not riding the whole drawdown.
        if med_r6 < -0.035:
            exposure = 0.10
        elif med_r12 < -0.020 and breadth <= 0.30:
            exposure = 0.25
        elif med_r12 < -0.005:
            exposure = 0.55
        elif med_r12 > 0.010 and breadth >= 0.55:
            exposure = 0.97
        elif breadth >= 0.50:
            exposure = 0.90
        else:
            exposure = 0.75

        # Equity drawdown guard: halve risk well before the 25% limit.
        if self.peak_equity > 0 and self.current_equity > 0:
            drawdown = 1.0 - self.current_equity / self.peak_equity
            if drawdown > 0.14:
                exposure *= 0.30
            elif drawdown > 0.08:
                exposure *= 0.60

        # Rank by score, symbol name as a deterministic tie-break.
        ranked = sorted(signals.items(),
                        key=lambda kv: (-kv[1]["score"], kv[0]))
        eligible = [
            (sym, sig) for sym, sig in ranked
            if sig["r12"] > -0.005 or sig["r6"] > 0.010
        ]
        stopped = self.stopped_symbols(positions, signals)
        eligible = [(s, g) for s, g in eligible if s not in stopped]
        picks = eligible[:TOP_N]
        if not picks:
            # Nothing has absolute momentum: keep at most a toe in the
            # single strongest name if it is at least rising lately.
            top_sym, top_sig = ranked[0]
            if top_sig["r6"] > 0 and top_sym not in stopped:
                picks = [(top_sym, top_sig)]
                exposure = min(exposure, 0.20)
            else:
                return {}, 0.0

        # Inverse-volatility weights, capped per asset with redistribution.
        raw = {sym: 1.0 / sig["vol"] for sym, sig in picks}
        weights = {}
        remaining = exposure
        pool = dict(raw)
        while pool and remaining > 0:
            total = sum(pool.values())
            capped = []
            for sym in sorted(pool):
                share = remaining * pool[sym] / total
                if share >= MAX_WEIGHT:
                    weights[sym] = MAX_WEIGHT
                    remaining -= MAX_WEIGHT
                    capped.append(sym)
            if not capped:
                for sym in sorted(pool):
                    weights[sym] = remaining * pool[sym] / total
                break
            for sym in capped:
                del pool[sym]
        weights = {s: w for s, w in weights.items() if w >= MIN_WEIGHT}
        return weights, exposure

    def stopped_symbols(self, positions, signals):
        """Held names that tripped a trailing or cost stop this bar."""
        stopped = set()
        for symbol, (_qty, _value, avg_cost) in positions.items():
            price = self.last_price.get(symbol, 0.0)
            if price <= 0:
                continue
            peak = self.peak_while_held.get(symbol, price)
            sig = signals.get(symbol)
            falling = sig is not None and sig["r6"] < 0
            if price < peak * STOP_FROM_PEAK and falling:
                stopped.add(symbol)
            elif avg_cost > 0 and price < avg_cost * STOP_FROM_COST:
                stopped.add(symbol)
        return stopped

    # -- orders ---------------------------------------------------------------
    def build_orders(self, seq, equity, cash, positions, weights, delta_min):
        sells, buys = [], []
        symbols = sorted(set(weights) | set(positions))
        for symbol in symbols:
            price = self.last_price.get(symbol, 0.0)
            if price <= 0 or equity <= 0:
                continue
            qty_units, value, _cost = positions.get(symbol, (0, 0.0, 0.0))
            target_value = weights.get(symbol, 0.0) * equity
            delta = target_value - value
            if abs(delta) < delta_min * equity:
                continue
            if delta < 0 and qty_units > 0:
                if target_value <= 0.001 * equity:
                    sell_qty = qty_units  # full exit, exact quantity
                else:
                    sell_qty = int((-delta) / price
                                   * (10 ** self.qty_scale[symbol]))
                    sell_qty = min(sell_qty, qty_units)
                if sell_qty > 0:
                    notional = (sell_qty / (10 ** self.qty_scale[symbol])
                                * price * (10 ** self.quote_scale))
                    if notional >= self.min_notional or sell_qty == qty_units:
                        sells.append((symbol, sell_qty, -delta))
            elif delta > 0:
                notional_units = int(delta * (10 ** self.quote_scale))
                if notional_units >= self.min_notional:
                    buys.append((symbol, notional_units, delta))

        # Buys must be fundable from cash plus (haircut) sell proceeds,
        # since every order fills at the next bar's open.
        budget = cash + 0.90 * sum(v for _s, _q, v in sells)
        total_buys = sum(v for _s, _n, v in buys)
        if total_buys > budget and total_buys > 0:
            factor = max(budget, 0.0) / total_buys
            scaled = []
            for symbol, notional_units, value in buys:
                new_units = int(notional_units * factor)
                if new_units >= self.min_notional:
                    scaled.append((symbol, new_units, value * factor))
            buys = scaled

        orders = []
        index = 0
        for symbol, sell_qty, _value in sells:  # sells first, frees cash
            orders.append({
                "side": "sell",
                "client_id": "o%d-%d-%s" % (seq, index, symbol.lower()),
                "symbol": symbol,
                "qty": str(sell_qty),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            index += 1
        for symbol, notional_units, _value in buys:
            orders.append({
                "side": "buy",
                "client_id": "o%d-%d-%s" % (seq, index, symbol.lower()),
                "symbol": symbol,
                "notional_quote_units": str(notional_units),
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            index += 1
        return orders[:self.max_orders]

    def initial_orders(self, seq, equity, cash):
        """First tradable batch with no history: equal basket, like the
        baseline, so no early move is missed while signals warm up."""
        weights = {}
        for symbol in self.symbols:
            if self.last_price.get(symbol, 0.0) > 0:
                weights[symbol] = INITIAL_WEIGHT
        if not weights:
            return []
        return self.build_orders(seq, equity, cash, {}, weights, 0.0)

    # -- batch handling ---------------------------------------------------------
    def on_batch(self, msg):
        seq = safe_int(msg.get("seq"), self.batches_seen)
        self.ingest_bars(msg.get("bars"))
        equity, cash, positions = self.account_state(msg.get("account"))
        self.current_equity = equity
        if equity > self.peak_equity:
            self.peak_equity = equity
        for symbol in positions:
            price = self.last_price.get(symbol, 0.0)
            if price > self.peak_while_held.get(symbol, 0.0):
                self.peak_while_held[symbol] = price
        for symbol in list(self.peak_while_held):
            if symbol not in positions:
                del self.peak_while_held[symbol]

        batch_index = self.batches_seen
        self.batches_seen += 1
        orders = []

        in_warmup = batch_index < self.warmup_bars
        if not in_warmup and equity > 0:
            history = max((len(c) for c in self.closes.values()), default=0)
            if not self.deployed and not positions and history < 4:
                orders = self.initial_orders(seq, equity, cash)
                if orders:
                    self.deployed = True
            else:
                self.deployed = True
                weights, exposure = self.target_weights(positions)
                regime_shift = (
                    self.last_exposure is not None
                    and abs(exposure - self.last_exposure) >= 0.20)
                held_signals = {}
                for symbol in positions:
                    sig = self.asset_signal(symbol)
                    if sig is not None:
                        held_signals[symbol] = sig
                stops = self.stopped_symbols(positions, held_signals)
                # Momentum on a handful of bars is mostly noise, so the
                # first scheduled rotation waits for 8 bars of history;
                # stops and regime shifts still act immediately.
                scheduled = (batch_index % REBALANCE_EVERY == 0
                             and history >= 8)
                # Guarantee trade count headroom: if few orders have gone
                # out by mid-window, rebalance on a finer threshold.
                scarce = batch_index >= 30 and self.orders_emitted < 10
                if scheduled or regime_shift or stops or scarce:
                    delta_min = DELTA_MIN_LATE if scarce else DELTA_MIN
                    orders = self.build_orders(
                        seq, equity, cash, positions, weights, delta_min)
                    self.last_exposure = exposure

        self.orders_emitted += len(orders)
        return {"type": "reply", "seq": seq, "orders": orders}


def main():
    bot = Bot()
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
            bot.on_hello(msg)
        elif kind == "batch":
            reply = bot.on_batch(msg)
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break
        # Unknown message types are ignored; only batch gets a reply.


if __name__ == "__main__":
    main()
