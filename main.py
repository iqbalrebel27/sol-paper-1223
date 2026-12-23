#!/usr/bin/env python3
"""Perihelion Compression Ladder - hourly Solana paper-trading bot.

Protocol: agent-fun/bars-replay/v1 NDJSON over stdin/stdout.
Causal, deterministic, stdlib only; no network, clock, or randomness.

Two discrete triggers, at most three names held at once:

* Compression-break ladder - when the last 12 hours have gone quiet
  (short ATR well under long ATR, or an unusually narrow 12h range)
  and price then closes through the top of that range on an expanding
  bar, buy a first rung (~16% of equity, volatility-scaled). Add the
  second rung (toward the 24.5% cap) only if the next close is higher
  still: confirmation, not averaging. A close back inside the range
  is a false break and exits fast.
* Wick-rejection snap - after a >=6% slide over 12h, a bar whose lower
  wick is at least twice its body and which closes in the upper half
  of its range marks rejected lows: buy ~18% (volatility-scaled),
  aim for the 24h mean close, time-stop after 10 bars.

Sizing is volatility-targeted (wilder names get smaller rungs, hard
cap 24.5% per name). A basket circuit-breaker (median 6h return under
-4%) cuts every target by 70% for six bars. Exits: ATR-scaled stop
(capped at -7%), -7% trailing stop once a trade is +4%, false-break
exit, per-trigger time-stops, an equity drawdown brake, no fresh buys
from seq 66, order spacing and a rebalance band against fee bleed,
and a small scheduled SOL probe so the minimum trade count is met
even in a window where neither trigger fires.
"""
import json
import math
import sys

CAP = 0.245            # hard per-name cap (harness max weight 25%)
MAX_NAMES = 3
MAX_ORDERS = 8         # internal cap; harness allows 16
BAND = 0.03            # rebalance band, fraction of equity
SPACING = 4            # bars between orders in one symbol (exits exempt)
LAST_BUY_SEQ = 66
BREAK_RUNG1 = 0.16
WICK_SIZE = 0.18
PROBE_SIZE = 0.06


def _num(x, default=0.0):
    if isinstance(x, bool):
        return default
    try:
        v = float(x)
    except (TypeError, ValueError):
        return default
    return default if math.isnan(v) or math.isinf(v) else v


def _median(xs):
    s = sorted(xs)
    n = len(s)
    if not n:
        return 0.0
    return s[n // 2] if n % 2 else 0.5 * (s[n // 2 - 1] + s[n // 2])


def _ret(closes, n):
    if len(closes) > n and closes[-1 - n] > 0:
        return closes[-1] / closes[-1 - n] - 1.0
    return 0.0


def _atr_pct(bars, n):
    """Mean true range over the last n bars, as a fraction of close."""
    if len(bars) < 3 or bars[-1][3] <= 0:
        return 0.01
    seg = bars[-(n + 1):]
    trs = []
    for i in range(1, len(seg)):
        o, h, l, c = seg[i]
        pc = seg[i - 1][3]
        trs.append(max(h - l, abs(h - pc), abs(l - pc)))
    if not trs:
        return 0.01
    return max(sum(trs) / len(trs) / bars[-1][3], 0.0015)


def _vol_scale(atr_pct):
    return max(0.55, min(1.35, 0.012 / max(atr_pct, 0.0015)))


class Bot:
    def __init__(self):
        self.symbols = []
        self.price_scale, self.qty_scale = {}, {}
        self.quote_scale = 6
        self.bars = {}            # sym -> [(o, h, l, c), ...]
        self.seq, self.counter, self.fills_seen = -1, 0, 0
        self.last_order = {}
        self.state = {}           # sym -> position plan dict
        self.pending = {}         # sym -> (seq ordered, plan dict)
        self.cooldown_until = {}
        self.breaker_until = -1
        self.peak_equity, self.flat_until = 0.0, -1
        self.probe_count = 0

    # -- protocol ----------------------------------------------------
    def _add_symbol(self, name, ps=6, qs=6):
        if not isinstance(name, str) or not name:
            return
        if name not in self.symbols:
            self.symbols.append(name)
        self.price_scale[name] = ps or 6
        self.qty_scale[name] = qs or 6
        self.bars.setdefault(name, [])

    def on_hello(self, msg):
        self.quote_scale = int(_num(msg.get("quote_scale"), 6)) or 6
        cap = msg.get("capital")
        if isinstance(cap, dict):
            self.quote_scale = int(_num(cap.get("quote_scale"),
                                        self.quote_scale)) or self.quote_scale
        syms = msg.get("symbols")
        if isinstance(syms, list):
            for s in syms:
                if isinstance(s, dict):
                    self._add_symbol(s.get("symbol") or s.get("name"),
                                     int(_num(s.get("price_scale"), 6)) or 6,
                                     int(_num(s.get("qty_scale"), 6)) or 6)
                elif isinstance(s, str):
                    self._add_symbol(s)
        warm = msg.get("warmup_bars")
        if isinstance(warm, list):
            for bar in warm:
                self._ingest(bar)

    def _ingest(self, bar):
        if not isinstance(bar, dict):
            return
        sym = bar.get("symbol")
        if not isinstance(sym, str) or not sym:
            return
        if sym not in self.bars:
            self._add_symbol(sym)
        scale = 10 ** self.price_scale.get(sym, 6)
        c = _num(bar.get("c")) / scale
        if c <= 0:
            return
        o = _num(bar.get("o")) / scale or c
        h = _num(bar.get("h")) / scale or max(o, c)
        l = _num(bar.get("l")) / scale or min(o, c)
        h, l = max(h, o, c), min(l, o, c)
        self.bars[sym].append((o, h, l, c))
        del self.bars[sym][:-400]

    # -- triggers ------------------------------------------------------
    def _signal(self, sym):
        """Return (kind, strength, plan) for a fresh trigger, or None."""
        bars = self.bars.get(sym) or []
        if len(bars) < 16:
            return None
        closes = [b[3] for b in bars]
        o, h, l, c = bars[-1]
        atr = _atr_pct(bars, 24)
        # wick-rejection snap
        body = abs(c - o)
        lower_wick = min(o, c) - l
        rng = h - l
        if (rng > 0 and lower_wick >= 2.0 * max(body, 1e-12)
                and lower_wick >= 0.008 * c
                and _ret(closes, 12) <= -0.06
                and (c - l) / rng >= 0.5):
            mean24 = sum(closes[-24:]) / len(closes[-24:])
            size = min(CAP, WICK_SIZE * _vol_scale(atr))
            return ("wick", min(2.0, lower_wick / max(body, 1e-12) / 2.0),
                    {"kind": "wick", "size": size, "target_px": mean24,
                     "break_level": 0.0, "stage": 1})
        # compression-break
        prior = bars[:-1]
        if len(prior) >= 14:
            range_hi = max(b[1] for b in prior[-12:])
            range_lo = min(b[2] for b in prior[-12:])
            atr12 = _atr_pct(prior, 12)
            atr48 = _atr_pct(prior, 48)
            width = (range_hi - range_lo) / c if c > 0 else 9.9
            widths = []
            for i in range(12, len(prior)):
                seg = prior[i - 12:i]
                widths.append((max(b[1] for b in seg)
                               - min(b[2] for b in seg)) / seg[-1][3])
            narrow = bool(widths) and width <= 0.9 * _median(widths)
            compressed = atr12 < 0.75 * atr48 or narrow
            med_range = _median([b[1] - b[2] for b in prior[-24:]])
            expanding = rng > 0.85 * med_range
            if compressed and expanding and c > range_hi and c > o:
                size = min(CAP, BREAK_RUNG1 * _vol_scale(atr))
                strength = (c / range_hi - 1.0) / max(atr, 0.004)
                return ("break", 1.0 + min(1.0, strength),
                        {"kind": "break", "size": size, "target_px": 0.0,
                         "break_level": range_hi, "stage": 1,
                         "signal_close": c})
        return None

    # -- main step -----------------------------------------------------
    def on_batch(self, msg):
        seq = int(_num(msg.get("seq"), self.seq + 1))
        self.seq = seq
        bars_in = msg.get("bars")
        if isinstance(bars_in, list):
            for bar in bars_in:
                self._ingest(bar)
        fills = msg.get("fills")
        if isinstance(fills, list):
            for f in fills:
                if isinstance(f, dict) and f.get("status") != "rejected":
                    self.fills_seen += 1
        account = msg.get("account")
        if not isinstance(account, dict):
            account = {}
        q = 10 ** self.quote_scale
        cash = _num(account.get("cash_quote_units")) / q
        equity = _num(account.get("equity_quote_units")) / q
        positions = {}
        pos_in = account.get("positions")
        if isinstance(pos_in, list):
            for p in pos_in:
                if isinstance(p, dict) and isinstance(p.get("symbol"), str):
                    qty = _num(p.get("qty")) / (
                        10 ** self.qty_scale.get(p["symbol"], 6))
                    if qty > 0:
                        positions[p["symbol"]] = (
                            qty, _num(p.get("cost_quote_units")) / q)
        if equity <= 0:
            equity = cash + sum(v[1] for v in positions.values())
        if equity <= 0 or not self.symbols:
            return {"type": "reply", "seq": seq, "orders": []}

        self.peak_equity = max(self.peak_equity, equity)
        dd = 1.0 - equity / self.peak_equity if self.peak_equity else 0.0
        if dd > 0.14:
            self.flat_until = max(self.flat_until, seq + 6)
        brake = 0.0 if seq <= self.flat_until else (0.55 if dd > 0.08 else 1.0)

        # basket circuit-breaker
        med6 = _median([_ret([b[3] for b in self.bars.get(s) or []], 6)
                        for s in self.symbols])
        if med6 < -0.04:
            self.breaker_until = max(self.breaker_until, seq + 6)
        breaker = 0.30 if seq <= self.breaker_until else 1.0

        # reconcile plans with real positions (fills lag one bar)
        for sym in list(self.pending):
            ordered_at, plan = self.pending[sym]
            if sym in positions:
                plan.setdefault("entry_seq", seq)
                plan.setdefault("peak", self._close(sym))
                self.state[sym] = plan
                del self.pending[sym]
            elif seq - ordered_at >= 2:
                del self.pending[sym]      # rejected or never filled
        for sym in list(self.state):
            if sym not in positions and sym not in self.pending:
                del self.state[sym]
        for sym in positions:
            if sym not in self.state:
                self.state[sym] = {"kind": "held", "size": 0.0, "stage": 1,
                                   "entry_seq": seq, "peak": self._close(sym),
                                   "break_level": 0.0, "target_px": 0.0}
            c = self._close(sym)
            if c > 0:
                self.state[sym]["peak"] = max(
                    self.state[sym].get("peak") or c, c)

        current = {}
        for sym, (qty, cost) in positions.items():
            c = self._close(sym)
            current[sym] = (qty * c if c > 0 else cost) / equity

        orders, sold = [], set()

        def spacing_ok(s):
            return seq - self.last_order.get(s, -99) >= SPACING

        def sell(sym, frac=1.0):
            if sym not in positions or len(orders) >= MAX_ORDERS:
                return False
            units = int(positions[sym][0] * frac
                        * (10 ** self.qty_scale.get(sym, 6)))
            if units <= 0:
                return False
            self.counter += 1
            orders.append({"side": "sell", "client_id": "pc%d" % self.counter,
                           "symbol": sym, "qty": str(units),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            return True

        def buy(sym, notional):
            if len(orders) >= MAX_ORDERS or int(notional * q) < 1000000:
                return False
            self.counter += 1
            orders.append({"side": "buy", "client_id": "pc%d" % self.counter,
                           "symbol": sym,
                           "notional_quote_units": str(int(notional * q)),
                           "max_slippage_bps": 60})
            self.last_order[sym] = seq
            return True

        # exits first: stops, false break, target, time-stops, brake
        for sym in sorted(positions):
            bars = self.bars.get(sym) or []
            if not bars:
                continue
            c = bars[-1][3]
            qty, cost = positions[sym]
            pnl = qty * c / cost - 1.0 if cost > 0 else 0.0
            plan = self.state.get(sym) or {}
            held = seq - int(plan.get("entry_seq", seq))
            atr = _atr_pct(bars, 24)
            stop = -min(0.07, max(0.035, 2.5 * atr))
            peak = plan.get("peak") or c
            trail = c / peak - 1.0 if peak > 0 else 0.0
            kind = plan.get("kind")
            exit_now = (
                brake == 0.0
                or pnl <= stop
                or (pnl > 0.04 and trail <= -0.07)
                or (kind == "break" and plan.get("break_level")
                    and c < plan["break_level"] * (1 - 0.5 * atr)
                    and held >= 2)
                or (kind == "wick" and plan.get("target_px")
                    and c >= plan["target_px"])
                or (kind == "wick" and held >= 10)
                or (kind == "break" and held >= 36 and pnl < 0.01)
                or (kind == "probe" and held >= 5)
            )
            if exit_now and sell(sym):
                sold.add(sym)
                self.cooldown_until[sym] = seq + 4
                self.state.pop(sym, None)

        # targets: held plans (ladder step-up) plus fresh triggers
        targets, ladder_ready = {}, set()
        for sym in sorted(positions):
            if sym in sold:
                continue
            plan = self.state.get(sym) or {}
            size = plan.get("size") or current.get(sym, 0.0)
            if (plan.get("kind") == "break" and plan.get("stage") == 1
                    and seq <= LAST_BUY_SEQ and brake > 0):
                bars = self.bars.get(sym) or []
                closes = [b[3] for b in bars]
                if len(closes) >= 2 and closes[-1] > closes[-2] \
                        and closes[-1] > (plan.get("signal_close") or 0):
                    size = min(CAP, max(size * 2.0, 0.20))
                    plan["size"] = size
                    plan["stage"] = 2
                    ladder_ready.add(sym)  # planned rung: spacing-exempt
            targets[sym] = min(CAP, size) * breaker * brake

        fresh = []
        if seq <= LAST_BUY_SEQ and brake > 0 and breaker > 0.3:
            for sym in self.symbols:
                if sym in positions or sym in sold or sym in self.pending:
                    continue
                if seq < self.cooldown_until.get(sym, -1):
                    continue
                sig = self._signal(sym)
                if sig:
                    fresh.append((sig[1], sym, sig[2]))
        fresh.sort(key=lambda t: (-t[0], t[1]))
        room = MAX_NAMES - len([s for s in targets if targets[s] > 0.01])
        for _, sym, plan in fresh[:max(room, 0)]:
            targets[sym] = min(CAP, plan["size"]) * breaker * brake
            plan = dict(plan)
            self.pending[sym] = (seq, plan)

        cash_left = cash
        for sym in sorted(targets, key=lambda s: (
                -abs(targets[s] - current.get(s, 0.0)), s)):
            if len(orders) >= MAX_ORDERS or sym in sold:
                continue
            diff = targets[sym] - current.get(sym, 0.0)
            if diff > BAND:
                if seq > LAST_BUY_SEQ or (not spacing_ok(sym)
                                          and sym not in ladder_ready):
                    continue
                notional = min(diff * equity, cash_left * 0.98)
                if notional >= 25.0 and buy(sym, notional):
                    cash_left -= notional
                elif sym in self.pending and sym not in positions:
                    self.pending.pop(sym, None)
            elif diff < -BAND and sym in positions:
                frac = min(1.0, -diff / max(current.get(sym, 0.0), 1e-9))
                if frac * current.get(sym, 0.0) * equity >= 25.0 \
                        and spacing_ok(sym):
                    sell(sym, frac)

        # pacer: scheduled small probe if fills project under 10.
        # Runs even alongside other orders once the projection is tight,
        # and trims a held name when all three slots are taken.
        if seq <= LAST_BUY_SEQ and brake > 0 and len(orders) < MAX_ORDERS:
            need = 10 - self.fills_seen
            due = need > 0 and seq >= 18 and (
                seq in (18, 30, 42, 54) or seq >= 58 - need * 5)
            if due and not orders or (due and seq >= 58 - need * 5):
                if len(positions) >= MAX_NAMES:
                    cands = sorted(positions)  # trim a held name instead
                else:
                    cands = [s for s in ("SOL", "JITOSOL", "WETH")
                             if s in self.symbols] or list(self.symbols)
                probe_sym = next(
                    (s for s in cands if spacing_ok(s)
                     and seq >= self.cooldown_until.get(s, -1)
                     and s not in sold), None)
                if probe_sym is None and positions:
                    probe_sym = next(
                        (s for s in sorted(positions)
                         if spacing_ok(s) and s not in sold), None)
                if probe_sym is not None:
                    if probe_sym in positions and \
                            current.get(probe_sym, 0.0) > 0.03:
                        if sell(probe_sym, 0.5):
                            self.probe_count += 1
                    elif probe_sym not in positions and cash_left > 200.0 \
                            and len(positions) < MAX_NAMES:
                        if buy(probe_sym, min(PROBE_SIZE * equity,
                                              cash_left * 0.9)):
                            self.pending[probe_sym] = (seq, {
                                "kind": "probe", "size": PROBE_SIZE,
                                "stage": 1, "break_level": 0.0,
                                "target_px": 0.0})
                            self.probe_count += 1
        return {"type": "reply", "seq": seq, "orders": orders[:MAX_ORDERS]}

    def _close(self, sym):
        bars = self.bars.get(sym) or []
        return bars[-1][3] if bars else 0.0


def main():
    bot, out = Bot(), sys.stdout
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
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif kind == "batch":
            try:
                reply = bot.on_batch(msg)
            except Exception:
                reply = {"type": "reply",
                         "seq": int(_num(msg.get("seq"), 0)), "orders": []}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
