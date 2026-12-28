#!/usr/bin/env python3
"""Is there an edge? Read-only: no network, no keys, no orders.

    python3 score.py events-paper-*.jsonl

1. Forecast: is our price closer to the outcome than Kalshi's price?
2. Money: are settled trades profitable after fees?

Outcomes need no API call: a window's settlement average is the next window's
strike, so YES won if the next strike is at least this one.
"""
import json, random, sys
from datetime import datetime


def close_time(ticker):
    return datetime.strptime(ticker.split("-")[1].title(), "%y%b%d%H%M")


def ci(xs, n=2000):
    rng = random.Random(1)
    means = sorted(sum(rng.choices(xs, k=len(xs))) / len(xs) for _ in range(n))
    return sum(xs) / len(xs), means[int(.025 * n)], means[int(.975 * n)]


def load(paths):
    strikes, beats, trades, settings = {}, {}, {}, set()
    for path in paths:
        for line in open(path):
            try: e = json.loads(line)
            except ValueError: continue
            kind = e.get("type")
            if kind == "window_open": strikes[e["ticker"]] = float(e["strike"])
            elif kind == "heartbeat" and 90 <= e["tau"] <= 840: beats.setdefault(e["ticker"], []).append(e)
            elif kind == "settlement" and "id" in e: trades[e["id"]] = e
            elif kind == "session_start": settings.add(json.dumps(e.get("settings"), sort_keys=True))
    order = sorted(strikes, key=close_time)
    won = {a: strikes[b] >= strikes[a] for a, b in zip(order, order[1:])
           if (close_time(b) - close_time(a)).total_seconds() == 900}
    return {t: (b, won[t]) for t, b in beats.items() if t in won}, list(trades.values()), settings


def main(paths):
    windows, trades, settings = load(paths)
    if len(settings) > 1:
        print("WARNING: these logs mix different settings. Score one setting at a time.\n")
    print(f"{len(windows)} windows, {len(trades)} settled trades")
    if windows:
        better = [sum(((e["yes_bid"] + e["yes_ask"]) / 2 - y) ** 2 - (e["fair_yes"] - y) ** 2 for e in b) / len(b)
                  for b, y in windows.values()]
        m, lo, hi = ci(better)
        print(f"Forecast vs Kalshi  {m:+.4f}  95% range [{lo:+.4f}, {hi:+.4f}]   above 0 = our model is better")
    if trades:
        m, lo, hi = ci([100 * t["pnl"] / t["count"] for t in trades])
        print(f"Cents per contract  {m:+.2f}    95% range [{lo:+.2f}, {hi:+.2f}]")
        print(f"Total ${sum(t['pnl'] for t in trades):+.2f}, won {sum(t['pnl'] > 0 for t in trades)} of {len(trades)}")
    if len(trades) < 500:
        print(f"\nProgress check only: {len(trades)} of the 500 trades the test needs.")


if __name__ == "__main__":
    main(sys.argv[1:]) if len(sys.argv) > 1 else print(__doc__)
