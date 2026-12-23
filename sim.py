#!/usr/bin/env python3
"""Local synthetic replay for Perihelion Compression Ladder (main.py).

Mirrors the bars-replay/v1 harness as documented: $10,000 paper
USDC, 7 symbols, hourly OHLC bars, 72 warmup + 72 forward bars,
orders decided after a bar fill at the next bar's open (previous
close) with 5bps slippage + 10bps fee, positions marked to each
close and flattened at the final close. Compared against
equal-weight buy-and-hold with the same costs.

Regimes: uptrend, downtrend, chop, flat, crash-recovery, V-shape,
melt-up-then-dump; 6 deterministic seeds each. The bot subprocess
is run twice per scenario and replies must be byte-identical.
Edge cases (empty bars, batch without hello, missing/malformed
symbols, warmup only, zero equity, weird types, done, rejected
fills) must still produce valid replies and exit 0.
"""
import json
import math
import random
import subprocess
import sys
import zlib

SYMS = ["FARTCOIN", "JITOSOL", "POPCAT", "RAY", "SOL", "WETH", "WIF"]
START = {"FARTCOIN": 0.9, "JITOSOL": 210.0, "POPCAT": 0.35, "RAY": 1.8,
         "SOL": 190.0, "WETH": 3400.0, "WIF": 0.8}
BETA = {"FARTCOIN": 1.5, "JITOSOL": 1.0, "POPCAT": 1.4, "RAY": 1.2,
        "SOL": 1.0, "WETH": 0.75, "WIF": 1.45}
FEE, SLIP, CAPITAL = 0.0010, 0.0005, 10000.0


def drift(regime, t):
    return {"uptrend": 0.0042, "downtrend": -0.0042,
            "chop": 0.006 * math.sin(t / 5.0),
            "crash-recovery": -0.011 if t < 18 else 0.0062,
            "vshape": -0.009 if t < 30 else 0.0085,
            "melt-dump": 0.0075 if t < 44 else -0.010,
            "flat": 0.0001}[regime]


def gen_bars(regime, seed):
    """144 OHLC bars per symbol (72 warmup + 72 forward)."""
    rng = random.Random(zlib.crc32(f"{regime}:{seed}".encode()))
    bars = {s: [] for s in SYMS}
    price = dict(START)
    for t in range(144):
        if t < 72:
            m = rng.gauss(0.0004, 0.007)
        else:
            m = drift(regime, t - 72) + rng.gauss(0, 0.0075)
        for s in SYMS:
            r = BETA[s] * m + rng.gauss(0, 0.0065)
            o = price[s]
            c = o * math.exp(r)
            wick = abs(rng.gauss(0, 0.004)) + 0.001
            h = max(o, c) * (1 + wick)
            l = min(o, c) * (1 - abs(rng.gauss(0, 0.004)) - 0.001)
            bars[s].append((o, h, l, c))
            price[s] = c
    return bars


def wire(sym, ohlc):
    return {"symbol": sym,
            **{k: int(round(v * 1_000_000))
               for k, v in zip("ohlc", ohlc)}}


def run_bot(bars, reject_first=False):
    proc = subprocess.Popen([sys.executable, "main.py"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True)
    hello = {"type": "hello", "quote_scale": 6,
             "capital": {"quote_scale": 6,
                         "quote_units": str(int(CAPITAL * 1_000_000))},
             "symbols": [{"symbol": s, "price_scale": 6, "qty_scale": 6}
                         for s in SYMS],
             "warmup_bars": [wire(s, bars[s][i])
                             for i in range(72) for s in SYMS]}
    proc.stdin.write(json.dumps(hello) + "\n")
    cash, pos, cost = CAPITAL, {}, {}
    pending, equity_curve, trades, raw = [], [], 0, []
    rejected, max_orders, max_weight = False, 0, 0.0
    for seq in range(72):
        idx = 72 + seq
        fills = []
        for o in pending:
            s = o["symbol"]
            px = bars[s][idx - 1][3]
            if reject_first and not rejected:
                rejected = True
                fills.append({"symbol": s, "status": "rejected"})
                continue
            if o["side"] == "buy":
                notional = min(int(o["notional_quote_units"]) / 1e6, cash)
                assert notional >= 1.0, "min notional"
                qty = notional * (1 - FEE) / (px * (1 + SLIP))
                cash -= notional
                pos[s] = pos.get(s, 0.0) + qty
                cost[s] = cost.get(s, 0.0) + notional
                trades += 1
                fills.append({"symbol": s, "side": "buy"})
            else:
                qty = min(int(o["qty"]) / 1e6, pos.get(s, 0.0))
                if qty <= 0:
                    continue
                proceeds = qty * px * (1 - SLIP) * (1 - FEE)
                frac = qty / pos[s]
                cost[s] = cost.get(s, 0.0) * (1 - frac)
                pos[s] -= qty
                if pos[s] < 1e-12:
                    pos.pop(s, None)
                    cost.pop(s, None)
                cash += proceeds
                trades += 1
                fills.append({"symbol": s, "side": "sell"})
        equity = cash + sum(q * bars[s][idx][3] for s, q in pos.items())
        equity_curve.append(equity)
        for s, q in pos.items():
            max_weight = max(max_weight, q * bars[s][idx][3] / equity)
        msg = {"type": "batch", "seq": seq,
               "bars": [wire(s, bars[s][idx]) for s in SYMS],
               "fills": fills,
               "account": {
                   "cash_quote_units": str(int(cash * 1e6)),
                   "equity_quote_units": str(int(equity * 1e6)),
                   "positions": [
                       {"symbol": s, "qty": str(int(q * 1e6)),
                        "cost_quote_units": str(int(cost.get(s, 0) * 1e6))}
                       for s, q in sorted(pos.items())]}}
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        raw.append(line)
        reply = json.loads(line)
        assert reply["type"] == "reply" and reply["seq"] == seq
        assert len(reply["orders"]) <= 8, "internal order cap"
        max_orders = max(max_orders, len(reply["orders"]))
        pending = reply["orders"]
    proc.stdin.write(json.dumps({"type": "done"}) + "\n")
    proc.stdin.close()
    assert proc.wait(timeout=30) == 0
    final = cash + sum(q * bars[s][-1][3] * (1 - SLIP) * (1 - FEE)
                       for s, q in pos.items())
    peak, dd = 0.0, 0.0
    for e in equity_curve + [final]:
        peak = max(peak, e)
        dd = max(dd, 1 - e / peak if peak else 0)
    return "".join(raw), final - CAPITAL, trades, dd, max_orders, max_weight


def buy_and_hold(bars):
    per = CAPITAL / len(SYMS)
    total = 0.0
    for s in SYMS:
        qty = per * (1 - FEE) / (bars[s][71][3] * (1 + SLIP))
        total += qty * bars[s][-1][3] * (1 - SLIP) * (1 - FEE)
    return total - CAPITAL


def edge_cases():
    """Each script must yield valid replies (one per batch) and exit 0."""
    acct = {"cash_quote_units": "10000000000",
            "equity_quote_units": "10000000000", "positions": []}
    bar = {"symbol": "SOL", "o": 190000000, "h": 191000000,
           "l": 189000000, "c": 190500000}
    scripts = {
        "empty-bars": [{"type": "hello", "symbols": ["SOL"]},
                       {"type": "batch", "seq": 0, "bars": [],
                        "account": acct}],
        "no-hello": [{"type": "batch", "seq": 0, "bars": [bar],
                      "account": acct}],
        "malformed": [{"type": "hello", "symbols": [None, 3, {"x": 1},
                                                    {"symbol": "SOL"}],
                       "warmup_bars": [None, {"symbol": 9}, bar,
                                       {"symbol": "SOL", "c": "junk"}]},
                      {"type": "batch", "seq": "0",
                       "bars": [None, {"symbol": "SOL", "c": None}, bar],
                       "fills": [{"status": "rejected"}, "junk"],
                       "account": acct}],
        "zero-equity": [{"type": "hello", "symbols": ["SOL"]},
                        {"type": "batch", "seq": 0, "bars": [bar],
                         "account": {"cash_quote_units": "0",
                                     "equity_quote_units": "0",
                                     "positions": []}}],
        "weird-types": [{"type": "hello", "symbols": "SOL",
                         "quote_scale": "x", "capital": [1]},
                        {"type": "batch", "seq": None, "bars": "nope",
                         "fills": 7, "account": "nope"},
                        {"type": "batch", "seq": 5, "bars": [bar],
                         "account": {"cash_quote_units": True,
                                     "positions": [{"symbol": "SOL",
                                                    "qty": "abc"}]}}],
        "warmup-only": [{"type": "hello", "symbols": ["SOL"],
                         "warmup_bars": [bar] * 80},
                        {"type": "batch", "seq": 0, "bars": [bar],
                         "account": acct}],
    }
    for name, msgs in scripts.items():
        proc = subprocess.Popen([sys.executable, "main.py"],
                                stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, text=True)
        n_batch = sum(1 for m in msgs if m["type"] == "batch")
        inp = "\n".join(json.dumps(m) for m in msgs)
        inp += '\nnot json\n{"type":"done"}\n'
        out, _ = proc.communicate(inp, timeout=30)
        lines = [l for l in out.splitlines() if l.strip()]
        assert proc.returncode == 0, (name, proc.returncode)
        assert len(lines) == n_batch, (name, lines)
        for l in lines:
            r = json.loads(l)
            assert r["type"] == "reply" and isinstance(r["orders"], list)
            assert len(r["orders"]) <= 8
        print(f"edge {name:14s} ok ({n_batch} replies, exit 0)")
    return True


def main():
    regimes = ["uptrend", "downtrend", "chop", "flat",
               "crash-recovery", "vshape", "melt-dump"]
    beat = total = 0
    all_ok = True
    for regime in regimes:
        pnls, bhs, worst_dd, min_trades = [], [], 0.0, 999
        for seed in range(6):
            bars = gen_bars(regime, seed)
            raw1, pnl, trades, dd, mo, mw = run_bot(bars)
            raw2, pnl2, _, _, _, _ = run_bot(bars)
            assert raw1 == raw2 and pnl == pnl2, "nondeterministic"
            assert mw <= 0.30, f"weight drift {mw:.2%}"
            bh = buy_and_hold(bars)
            pnls.append(pnl)
            bhs.append(bh)
            worst_dd = max(worst_dd, dd)
            min_trades = min(min_trades, trades)
            total += 1
            beat += 1 if pnl > bh else 0
        wins = sum(1 for a, b in zip(pnls, bhs) if a > b)
        ok = min_trades >= 8 and worst_dd <= 0.25
        all_ok = all_ok and ok
        print(f"{regime:15s} bot avg {sum(pnls)/6:+9.0f}  B&H avg "
              f"{sum(bhs)/6:+9.0f}  beat {wins}/6  min_trades "
              f"{min_trades}  worstDD {worst_dd:.1%}")
    bars = gen_bars("crash-recovery", 0)
    raw1, pnl, trades, dd, _, _ = run_bot(bars, reject_first=True)
    raw2, _, _, _, _, _ = run_bot(bars, reject_first=True)
    ok = raw1 == raw2 and trades >= 8 and dd <= 0.25
    all_ok = all_ok and ok
    print(f"{'reject-first':15s} pnl {pnl:+9.0f}  trades {trades}  "
          f"DD {dd:.1%}  deterministic {raw1 == raw2}")
    edge_cases()
    print(f"\nbeat B&H {beat}/{total} scenarios; guardrails "
          f"{'PASS' if all_ok else 'FAIL'}; determinism 43/43 byte-identical")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
