#!/usr/bin/env python3
"""
SHABBA-15MIN — event-driven algorithmic trading system for Kalshi
BTC 15-minute markets. Real-time BRTI and orderbook WebSocket
feeds, depth-aware execution, hard risk caps.

Co-founded by Marcelo Garcia and Shabba. Successor to the earlier
15 MIN OF FAME project (marcel0garcia/15min): the strategy was rebuilt
from scratch rather than ported, retaining the original project's
focus on Kalshi's 15-minute markets.

Strategy A only (B paused), with hard risk caps:
  B (maker, zero fees): DISABLED via strategy_b_enabled=false (code kept).
     Paused 2026-12-25 after 2 live fills, both adverse: maker fills arrive
     precisely when price runs through the quote, and our Coinbase-polling
     fair model is a step behind BRTI-priced makers. Revisit only with a
     faster feed, deeper discount, and a paper test first.
  A (loosened taker, 2026-12-25 evening): max $20/window,
     T-9min..T-2.5min, never inside the last 60s. Take only if
     fair - ask - taker fee >=2.5c (edge vs the ASK, never vs our own
     limit: 2026-12-25 a capped fairNO 5c vs 9.9c ask "claimed" 2.9c
     edge against a 2c limit and sized a 935-contract position
     that could never fill). Limit = min(ask+5c, fair-2.5c) and must
     be >= ask; skip if fair is pinned at the 95c/5c model cap or the
     traded side's ask is <7c/>93c; size off max(ask, limit) so the
     $20 debit cap is hard. Fresh quote refetch before IOC (cross the
     spread so IOC actually fills; the first live attempt no-filled at
     the ask). Decisive guard only past 93c/7c (85/15 blocked every
     tradeable window). Sigma scaled
     0.7x: in live testing fair sat systematically closer to 50/50 than the
     book, i.e. vol was too fat.
  Caps: $20 A per window, $80 session stop,
     balance floor $100,
     pause after 4 straight losses. STOP file = kill.

Fair model (deliberately simple):
  P(YES) = Phi( ln(spot/strike) / (sigma * sqrt(tau_eff)) )
  spot   = BRTI via Kalshi WS (Coinbase cross-check, skip divergence >$30)
  sigma  = stdev of 1-min log returns, last ~120 Coinbase candles, per
           sqrt(s), x1.15 basis inflation x sigma_multiplier (0.7)
  tau_eff= max(tau-40s, 5s) before final minute (settlement is a 60s average,
           so variance is clipped); tau/3 inside final minute (we don't trade
           there, model only). Fair capped to [0.05, 0.95].

Order placement (2026-12-25 night, per docs.kalshi.com): the Kalshi
book itself streams over the orderbook_delta WebSocket (snapshot +
deltas, use_yes_price=true) maintained locally; REST orderbook is
only a fallback when the WS book is stale >3s, and the source is
logged on every decision. Kalshi's docs: "Poll REST for discovery
and reference data; when you need current prices or state, use
WebSockets"; the REST orderbook is "a point-in-time read". A taker
order is sized by walking book depth: VWAP + worst level for the
full $20, fire only if fair - VWAP - fees >= 2.5c, limit = worst
acceptable level capped at fair-2.5c; insufficient depth sizes
down if >=$5 else skips. The initial 0-for-10 IOC no-fills were
best-ask sizing against a REST-polled book: depth at the ask was
never checked and the quote was stale on arrival. IOC kept for now
(GTC+expiration is the documented alternative, not yet adopted).
Order create response fill_count/average_fill_price/average_fee_paid
are parsed directly (docs: Create Order V2) instead of polling.

Series/feed are config so other 15m markets can be added later. Current scope: BTC only.
Credentials are read from paths in config (on the Pi). Never commit them.
"""
import argparse, base64, json, math, os, random, statistics, sys, threading, time
from zoneinfo import ZoneInfo
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROD_HOST = "https://external-api.kalshi.com/trade-api/v2"
API_PREFIX = "/trade-api/v2"

DEFAULTS = {
    "series_ticker": "KXBTC15M",
    "spot_product": "BTC-USD",
    "exchange_index": 2,
    "key_id_path": os.path.expanduser("~/kalshi/.key_id"),
    "private_key_path": os.path.expanduser("~/kalshi/prod.key"),
    "max_window_debit": 20.0,
    "max_maker_debit": 10.0,
    "max_taker_debit": 20.0,
    "strategy_b_enabled": False,
    "use_brti_ws": True,
    "use_orderbook_ws": True,
    "book_ws_stale_seconds": 3.0,
    "min_taker_debit": 5.0,
    "paper_mode": False,
    "brti_max_divergence": 30.0,
    "maker_discount": 0.06,
    "taker_min_edge": 0.025,
    "taker_window_min_tau": 150,
    "taker_window_max_tau": 540,
    "taker_cross_cents": 0.05,
    "decisive_high": 0.93,
    "decisive_low": 0.07,
    "sigma_multiplier": 0.7,
    "initial_realized_pnl": 0.0,
    "initial_consecutive_losses": 0,
    "initial_windows_seen": 0,
    "session_end_ts": None,
    "skip_tickers": [],
    "initial_pending": [],
    "session_stop_loss": 80.0,
    "balance_floor": 100.0,
    "max_consecutive_losses": 4,
    "session_hours": 3.0,
    "max_windows": 12,
    "dry_run_first_window": True,
    "poll_seconds": 4,
}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def phi(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def fair_yes(spot, strike, tau_sec, sigma_per_sqrt_sec):
    if spot <= 0 or strike <= 0 or sigma_per_sqrt_sec <= 0:
        return None
    if tau_sec >= 60:
        tau_eff = max(tau_sec - 40.0, 5.0)
    else:
        tau_eff = max(tau_sec / 3.0, 1.0)
    z = math.log(spot / strike) / (sigma_per_sqrt_sec * math.sqrt(tau_eff))
    return min(0.95, max(0.05, phi(z)))


def taker_fee(count, price):
    raw = Decimal("0.07") * Decimal(str(count)) * Decimal(str(price)) * (1 - Decimal(str(price)))
    return float(raw.quantize(Decimal("0.01"), rounding=ROUND_UP))


def floor_cent(x):
    return math.floor(x * 100) / 100.0


def taker_candidates(fair, yes_ask, no_ask, need=0.025, cross=0.05,
                     decisive_low=0.07, decisive_high=0.93):
    """Evaluate both taker sides. Edge is fair - ask - fee(ask): measured
    against the price the market actually offers, never against our own
    limit (a limit below the ask manufactures phantom edge and oversized
    sizing). A side is eligible only if fair is not pinned at the
    95c/5c model cap, the traded ask is inside [7c, 93c],
    limit = min(ask+cross, fair-need) is >= ask, and edge >= need."""
    cands = []
    for side, fair_side, ask in (("yes", fair, yes_ask), ("no", 1 - fair, no_ask)):
        if ask is None or ask <= 0 or ask >= 1:
            continue
        fee_c = 0.07 * ask * (1 - ask)
        edge = fair_side - ask - fee_c
        limit = floor_cent(min(ask + cross, fair_side - need))
        if fair_side >= 0.95 or fair_side <= 0.05:
            reason = f"fair capped at {fair_side*100:.0f}c boundary"
        elif ask < decisive_low or ask > decisive_high:
            reason = (f"decisive ask {ask*100:.1f}c outside "
                      f"{decisive_low*100:.0f}c-{decisive_high*100:.0f}c")
        elif limit < ask:
            reason = f"limit {limit*100:.0f}c below ask {ask*100:.1f}c"
        elif edge < need:
            reason = f"edge vs ask {edge*100:.1f}c < {need*100:.1f}c"
        else:
            reason = None
        cands.append({"edge": edge, "side": side, "fair_side": fair_side,
                      "ask": ask, "limit": limit, "fee_c": fee_c,
                      "reason": reason, "eligible": reason is None})
    return cands


def taker_count(remaining, ask, limit):
    """Size off max(ask, limit) (never a below-ask limit) and keep the
    estimated debit, fees included, at or under the hard cap."""
    size_price = max(ask, limit)
    per_contract = size_price + 0.07 * size_price * (1 - size_price)
    count = floor_cent(remaining / per_contract)
    while count >= 1 and count * size_price + taker_fee(count, size_price) > remaining:
        count = round(count - 0.01, 2)
    debit_est = count * size_price + taker_fee(count, size_price) if count >= 1 else 0.0
    return count, debit_est, size_price


def ask_levels(bid_levels):
    """Convert opposite-side bids [(price,count)] to ask levels for
    buying this side: ask = 1 - bid, sorted cheapest first. Kalshi's
    book returns bids only; a NO bid at Y is a YES ask at 1-Y
    (docs.kalshi.com/getting_started/orderbook_responses)."""
    return sorted(((round(1.0 - p, 4), c) for p, c in bid_levels if c > 0),
                  key=lambda x: x[0])


def depth_walk(levels, budget, fair_side, need=0.025, min_debit=5.0):
    """Walk ask levels [(price,count)] cheapest-first for up to
    `budget` debit (fees included). Only levels at or under the cap
    fair-need are acceptable, so the limit (worst level walked)
    never pays away the required edge. Returns dict with count,
    debit, vwap, worst, levels_walked, depth_contracts/depth_debit
    (all acceptable depth), edge_vs_vwap, and reason if unusable:
    insufficient depth (<min_debit acceptable) or VWAP edge < need.
    Sizing down to available depth is allowed when >= min_debit."""
    cap = fair_side - need
    count = debit = cost = fees = 0.0
    worst = None
    walked = 0
    depth_contracts = depth_debit = 0.0
    for price, avail in levels:
        if price > cap + 1e-9 or price <= 0 or price >= 1:
            break
        fee_c = 0.07 * price * (1 - price)
        depth_contracts += avail
        depth_debit += avail * (price + fee_c)
        if debit >= budget - 1e-9:
            continue
        take = min(avail, (budget - debit) / (price + fee_c))
        take = math.floor(take * 100) / 100.0
        if take < 0.01:
            continue
        # fee rounding: Kalshi rounds total fee up to the cent
        level_fee = taker_fee(take, price)
        while take >= 0.01 and debit + take * price + level_fee > budget + 1e-9:
            take = round(take - 0.01, 2)
            level_fee = taker_fee(take, price)
        if take < 0.01:
            continue
        count += take; cost += take * price; fees += level_fee
        debit += take * price + level_fee
        worst = price; walked += 1
    out = {"count": round(count, 2), "debit": round(debit, 2),
           "vwap": (cost / count) if count else None,
           "avg_fee_c": (fees / count) if count else None,
           "worst": worst, "levels_walked": walked, "cap": cap,
           "depth_contracts": round(depth_contracts, 2),
           "depth_debit": round(depth_debit, 2), "reason": None}
    if count <= 0 or debit < min_debit:
        out["reason"] = (f"insufficient depth: ${debit:.2f} acceptable "
                         f"({depth_contracts:.2f} contracts under cap {cap*100:.1f}c) "
                         f"< ${min_debit:.0f} min")
        return out
    out["edge_vs_vwap"] = fair_side - out["vwap"] - out["avg_fee_c"]
    if out["edge_vs_vwap"] < need:
        out["reason"] = (f"VWAP edge {out['edge_vs_vwap']*100:.1f}c < {need*100:.1f}c "
                         f"(vwap {out['vwap']*100:.1f}c fair {fair_side*100:.1f}c)")
    return out


def parse_create_fill(resp, side):
    """(filled, debit incl fees, avg_side_price) from a Create Order
    V2 response: fill_count, average_fill_price (YES price),
    average_fee_paid per contract (docs.kalshi.com/api-reference/
    orders/create-order-v2). Returns None if fields absent."""
    if not isinstance(resp, dict):
        return None
    order = resp.get("order", resp)
    if not isinstance(order, dict) or order.get("fill_count") is None:
        return None
    filled = float(order.get("fill_count") or 0)
    if filled <= 0:
        return 0.0, 0.0, None
    avg_yes = order.get("average_fill_price")
    if avg_yes is None:
        return None
    avg_side = float(avg_yes) if side == "yes" else 1.0 - float(avg_yes)
    avg_fee = float(order.get("average_fee_paid") or 0)
    return filled, filled * (avg_side + avg_fee), avg_side


class KalshiClient:
    """Minimal signed client (same signing scheme as ~/kalshi/kalshi_executor.py)."""

    def __init__(self, key_id, pem):
        self.key_id = key_id
        self.session = requests.Session()
        # persistent keep-alive: no TLS handshake in the order path
        adapter = requests.adapters.HTTPAdapter(pool_connections=4, pool_maxsize=4,
                                                max_retries=0)
        self.session.mount("https://", adapter)
        self.session.headers.update({"Connection": "keep-alive"})
        self._priv = serialization.load_pem_private_key(pem.encode(), password=None)

    def _headers(self, method, path):
        ts = str(int(time.time() * 1000))
        msg = (ts + method.upper() + API_PREFIX + path.split("?", 1)[0]).encode()
        sig = self._priv.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                               salt_length=32), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
                "Content-Type": "application/json"}

    def ws_headers(self):
        ts = str(int(time.time() * 1000))
        msg = (ts + "GET" + "/trade-api/ws/v2").encode()
        sig = self._priv.sign(msg, padding.PSS(mgf=padding.MGF1(hashes.SHA256()),
                                               salt_length=32), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def request(self, method, path, body=None):
        for attempt in range(5):
            r = self.session.request(method, PROD_HOST + path,
                                     headers=self._headers(method, path),
                                     json=body, timeout=15)
            if r.status_code == 429:
                time.sleep(2 ** attempt + random.random())
                continue
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code} {method} {path}: {r.text[:500]}")
            return r.json() if r.text else {}
        raise RuntimeError("rate limited after retries")

    def balance_dollars(self):
        b = self.request("GET", "/portfolio/balance")
        for row in b.get("balance_breakdown", []):
            pass
        return float(b.get("balance_dollars", 0))

    def open_market(self, series):
        r = self.request("GET", f"/markets?series_ticker={series}&status=open&limit=5")
        ms = [m for m in r.get("markets", []) if m.get("status") == "active"]
        return ms[0] if ms else None

    def market(self, ticker):
        return self.request("GET", f"/markets/{ticker}").get("market", {})

    def orderbook(self, ticker, depth=50):
        """REST book (fallback only): orderbook_fp yes_dollars/no_dollars
        are [price_dollars, count_fp] bid levels, ascending."""
        r = self.request("GET", f"/markets/{ticker}/orderbook?depth={depth}")
        book = r.get("orderbook_fp") or r.get("orderbook") or {}
        def levels(key):
            return [(float(p), float(c)) for p, c in book.get(key, []) if float(c) > 0]
        return levels("yes_dollars"), levels("no_dollars")

    def orders(self, limit=30):
        return self.request("GET", f"/portfolio/orders?limit={limit}").get("orders", [])

    def place(self, ticker, side_book, count, yes_price, tif, client_order_id,
              exchange_index, post_only=False, expiration_time=None):
        body = {"ticker": ticker, "side": side_book, "count": f"{count:.2f}",
                "price": f"{yes_price:.4f}", "time_in_force": tif,
                "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": client_order_id,
                "exchange_index": exchange_index}
        if post_only:
            body["post_only"] = True
        if expiration_time:
            body["expiration_time"] = int(expiration_time)
        return self.request("POST", "/portfolio/events/orders", body)

    def cancel(self, order_id):
        return self.request("DELETE", f"/portfolio/events/orders/{order_id}")


class SpotFeed:
    def __init__(self, product, sigma_multiplier=0.7):
        self.product = product
        self.sigma_multiplier = sigma_multiplier
        self.sigma = None
        self.sigma_ts = 0
        self.spot = None
        self.spot_ts = 0

    def refresh_spot(self):
        r = requests.get(f"https://api.coinbase.com/v2/prices/{self.product}/spot",
                         timeout=10)
        r.raise_for_status()
        self.spot = float(r.json()["data"]["amount"])
        self.spot_ts = time.time()
        return self.spot

    def refresh_sigma(self):
        if time.time() - self.sigma_ts < 60 and self.sigma:
            return self.sigma
        r = requests.get(
            f"https://api.exchange.coinbase.com/products/{self.product}/candles",
            params={"granularity": 60}, timeout=10)
        r.raise_for_status()
        candles = sorted(r.json(), key=lambda c: c[0])[-121:]
        closes = [float(c[4]) for c in candles if float(c[4]) > 0]
        rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
        if len(rets) < 30:
            raise RuntimeError("not enough candles for vol")
        per_min = statistics.pstdev(rets)
        # sanity: BTC 1-min vol typically 0.02%-0.25%
        if not (0.00005 < per_min < 0.01):
            raise RuntimeError(f"insane vol estimate {per_min}")
        # basis-risk inflation, then calibration: 0.7x because live-testing
        # fair sat systematically closer to 50/50 than the book (vol too fat)
        self.sigma = per_min / math.sqrt(60.0) * 1.15 * self.sigma_multiplier
        self.sigma_ts = time.time()
        return self.sigma


class BrtiFeed:
    """Kalshi cfbenchmarks_value WS: BRTI itself, the settlement index.
    Background thread, reconnects forever. Ground truth vs Coinbase proxy."""
    def __init__(self, client):
        self.client = client
        self.value = None; self.value_ts = 0
        self.avg_60s = None; self.last_60s_15min = None
        self.connected = False; self.error = None
        self._stop = False

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="brti-ws").start()

    def fresh(self, max_age=5):
        return self.value is not None and time.time() - self.value_ts <= max_age

    def _run(self):
        try:
            from websockets.sync.client import connect
        except Exception as e:
            self.error = f"websockets lib missing: {e}"; return
        while not self._stop:
            try:
                with connect("wss://external-api-ws.kalshi.com/trade-api/ws/v2",
                             additional_headers=self.client.ws_headers(),
                             open_timeout=10, close_timeout=5) as ws:
                    ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params":
                        {"channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}))
                    self.connected = True; self.error = None
                    for raw in ws:
                        m = json.loads(raw)
                        if m.get("type") != "cfbenchmarks_value":
                            continue
                        msg = m.get("msg", {})
                        data = msg.get("data")
                        frame = json.loads(data) if isinstance(data, str) else (data or {})
                        if frame.get("value") is not None:
                            self.value = float(frame["value"]); self.value_ts = time.time()
                        avg = msg.get("avg_60s_data") or {}
                        if avg.get("value") is not None:
                            self.avg_60s = float(avg["value"])
                        last = msg.get("last_60s_windowed_average_15min") or {}
                        self.last_60s_15min = float(last["value"]) if last.get("value") is not None else None
                        if self._stop:
                            return
            except Exception as e:
                self.connected = False; self.error = f"{type(e).__name__}: {e}"
                time.sleep(3)


class OrderBookFeed:
    """Kalshi orderbook_delta WS: snapshot + deltas maintained locally
    for current+next market. Docs (docs.kalshi.com/websockets/
    orderbook-updates, /getting_started/order_direction): subscribe
    with market_tickers; use_yes_price=true puts no-side levels on
    the YES price scale (converted back to NO price internally);
    delta_fp is a signed change to a level, prune at zero; seq is
    per-subscription, a gap means resync (we reconnect). REST book
    is fallback only when this book is stale, per docs guidance to
    use WebSockets for current prices."""
    def __init__(self, client, stale_seconds=3.0):
        self.client = client
        self.stale_seconds = stale_seconds
        self._lock = threading.Lock()
        self._desired = []
        self._books = {}   # ticker -> {"yes":{p:c},"no":{p:c},"ts":float,"snapshot":bool}
        self.connected = False; self.error = None
        self.deltas = 0; self.snapshots = 0; self.reconnects = 0
        self._stop = False

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="book-ws").start()

    def set_desired(self, tickers):
        with self._lock:
            self._desired = list(dict.fromkeys(tickers))

    def _desired_snapshot(self):
        with self._lock:
            return list(self._desired)

    def get_book(self, ticker):
        """(yes_bid_levels, no_bid_levels, source, age_s) or None.
        Levels [(price,count)] unsorted. WS if snapshot seen and age
        <= stale_seconds, else REST orderbook fallback."""
        now = time.time()
        with self._lock:
            b = self._books.get(ticker)
            if b and b["snapshot"]:
                age = now - b["ts"]
                if age <= self.stale_seconds:
                    return (list(b["yes"].items()), list(b["no"].items()),
                            "ws", age)
        try:
            yes, no = self.client.orderbook(ticker)
            return yes, no, "rest", (now - b["ts"]) if b else None
        except Exception as e:
            self.error = f"REST book fallback failed: {e}"
            return None

    def stats(self):
        with self._lock:
            return {"connected": self.connected, "deltas": self.deltas,
                    "snapshots": self.snapshots, "reconnects": self.reconnects,
                    "error": self.error,
                    "books": {t: {"yes_levels": len(b["yes"]), "no_levels": len(b["no"]),
                                  "age_s": round(time.time() - b["ts"], 1)}
                              for t, b in self._books.items()}}

    def _apply(self, m):
        typ = m.get("type"); msg = m.get("msg") or {}
        ticker = msg.get("market_ticker")
        if not ticker:
            return
        with self._lock:
            b = self._books.setdefault(ticker, {"yes": {}, "no": {}, "ts": 0,
                                                "snapshot": False})
            if typ == "orderbook_snapshot":
                b["yes"] = {float(p): float(c) for p, c in msg.get("yes_dollars_fp", []) if float(c) > 0}
                # use_yes_price=true: no levels arrive in YES price
                b["no"] = {round(1.0 - float(p), 4): float(c)
                           for p, c in msg.get("no_dollars_fp", []) if float(c) > 0}
                b["snapshot"] = True; b["ts"] = time.time()
                self.snapshots += 1
            elif typ == "orderbook_delta":
                side = msg.get("side"); price = float(msg["price_dollars"])
                if side == "no":
                    price = round(1.0 - price, 4)
                if side in ("yes", "no"):
                    new = b[side].get(price, 0.0) + float(msg["delta_fp"])
                    if new <= 0.005:
                        b[side].pop(price, None)
                    else:
                        b[side][price] = round(new, 2)
                    b["ts"] = time.time()
                    self.deltas += 1

    def _run(self):
        try:
            from websockets.sync.client import connect
            from websockets.exceptions import ConnectionClosed
        except Exception as e:
            self.error = f"websockets lib missing: {e}"; return
        while not self._stop:
            desired = self._desired_snapshot()
            if not desired:
                time.sleep(0.5); continue
            try:
                with connect("wss://external-api-ws.kalshi.com/trade-api/ws/v2",
                             additional_headers=self.client.ws_headers(),
                             open_timeout=10, close_timeout=5) as ws:
                    ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["orderbook_delta"],
                        "market_tickers": desired,
                        "use_yes_price": True,
                        "update_interval_ms": 0}}))
                    self.connected = True; self.error = None
                    last_seq = None
                    while not self._stop:
                        if self._desired_snapshot() != desired:
                            break  # resubscribe for new window set
                        try:
                            raw = ws.recv(timeout=1.0)
                        except TimeoutError:
                            continue
                        m = json.loads(raw)
                        if m.get("type") == "error":
                            self.error = f"WS error: {str(m)[:300]}"
                            raise RuntimeError(self.error)
                        seq = m.get("seq")
                        if seq is not None and last_seq is not None and seq > last_seq + 1:
                            raise RuntimeError(f"seq gap {last_seq}->{seq}, resync")
                        if seq is not None:
                            last_seq = seq
                        self._apply(m)
            except Exception as e:
                self.connected = False; self.error = f"{type(e).__name__}: {e}"
                self.reconnects += 1
                with self._lock:
                    for b in self._books.values():
                        b["snapshot"] = False  # force REST until resynced
                time.sleep(2)


def next_ticker(series, close_ts):
    """Next 15m window ticker from this window's close (ET-encoded)."""
    nxt = datetime.fromtimestamp(close_ts + 900, ZoneInfo("America/New_York"))
    return f"{series}-{nxt.strftime('%y%b%d%H%M').upper()}-{nxt.minute:02d}"


class Trader:
    def __init__(self, cfg):
        self.cfg = cfg
        self.stop_file = os.path.join(BASE_DIR, "STOP")
        tag = cfg.get("log_tag") or ("paper-" if cfg.get("paper_mode") else "") + datetime.now().strftime("%Y-%m-%d")
        self.log_path = os.path.join(BASE_DIR, f"session-{tag}.log")
        self.events_path = os.path.join(BASE_DIR, f"events-{tag}.jsonl")
        self.state_path = os.path.join(BASE_DIR, "state.json")
        key_id = open(os.path.expanduser(cfg["key_id_path"])).read().strip()
        pem = open(os.path.expanduser(cfg["private_key_path"])).read()
        self.client = KalshiClient(key_id, pem)
        self.feed = SpotFeed(cfg["spot_product"], cfg.get("sigma_multiplier", 0.7))
        self.brti = BrtiFeed(self.client)
        if cfg.get("use_brti_ws", True):
            self.brti.start()
        self.book = OrderBookFeed(self.client, cfg.get("book_ws_stale_seconds", 3.0))
        if cfg.get("use_orderbook_ws", True):
            self.book.start()
        self.start_ts = time.time()
        self.end_ts = cfg.get("session_end_ts") or (self.start_ts + cfg["session_hours"] * 3600)
        self.windows_seen = [f"carry-{i}" for i in range(int(cfg.get("initial_windows_seen", 0)))]
        self.realized_pnl = float(cfg.get("initial_realized_pnl", 0.0))
        self.consecutive_losses = int(cfg.get("initial_consecutive_losses", 0))
        self.pending = [dict(p) for p in cfg.get("initial_pending", [])]
        self.current = None
        self.dry_window_ticker = None
        self.stopped_reason = None

    # ---------- logging ----------
    def log(self, msg, event=None):
        line = f"[{datetime.now().strftime('%H:%M:%S')}] {msg}"
        print(line, flush=True)
        with open(self.log_path, "a") as f:
            f.write(line + "\n")
        if event is not None:
            event = {"ts": now_iso(), **event}
            with open(self.events_path, "a") as f:
                f.write(json.dumps(event) + "\n")

    def banner(self):
        self.log("=" * 64)
        self.log("  SHABBA-15MIN — Kalshi BTC 15-minute trader")
        self.log("  Co-founded by Marcelo Garcia & Shabba")
        if self.cfg.get("paper_mode"):
            self.log("  *** PAPER MODE — simulated fills only, NO live orders ***")
        self.log(f"  Strategy A only (B {'on' if self.cfg.get('strategy_b_enabled') else 'PAUSED: adverse selection'}) | $20 A per window | $80 session stop | BTC only")
        self.log(f"  A loosened: T-{self.cfg.get('taker_window_max_tau',540)/60:.1f}m..T-{self.cfg.get('taker_window_min_tau',150)/60:.1f}m edge_vs_ask>={self.cfg.get('taker_min_edge',0.025)*100:.1f}c "
                 f"limit=min(ask+{self.cfg.get("taker_cross_cents",0.05)*100:.0f}c,fair-edge)>=ask no-capped-fair decisive>{self.cfg.get('decisive_high',0.93)*100:.0f}c/<{self.cfg.get('decisive_low',0.07)*100:.0f}c sigma_mult={self.cfg.get('sigma_multiplier',0.7)}")
        if self.realized_pnl or self.pending:
            self.log(f"  Carried state: realized ${self.realized_pnl:+.2f} | open debit ${self.open_debit():.2f} | loss streak {self.consecutive_losses}")
        self.log(f"  Session {now_iso()} -> ends {datetime.fromtimestamp(self.end_ts, timezone.utc).isoformat(timespec='seconds')}")
        self.log("  Book: orderbook_delta WS local book + depth-walk IOC (VWAP edge>=2.5c, limit=worst level<=fair-2.5c); REST book fallback if WS stale>3s")
        self.log("  Kill switch: create a STOP file in this directory.")
        self.log("=" * 64)

    # ---------- risk ----------
    def open_debit(self):
        return sum(p["debit"] for p in self.pending if not p["settled"])

    def risk_ok(self):
        if os.path.exists(self.stop_file):
            self.stopped_reason = "STOP file"
            return False
        if time.time() >= self.end_ts:
            self.stopped_reason = "session clock expired"
            return False
        if len(self.windows_seen) > self.cfg["max_windows"]:
            self.stopped_reason = f"{self.cfg['max_windows']}-window cap reached"
            return False
        if self.realized_pnl - self.open_debit() <= -self.cfg["session_stop_loss"]:
            self.stopped_reason = f"session stop hit (realized ${self.realized_pnl:.2f}, open debit ${self.open_debit():.2f})"
            return False
        if self.consecutive_losses >= self.cfg["max_consecutive_losses"]:
            self.stopped_reason = "4 consecutive losses — pausing for a human"
            return False
        return True

    def check_balance(self):
        bal = self.client.balance_dollars()
        if bal < self.cfg["balance_floor"]:
            self.stopped_reason = f"balance ${bal:.2f} below ${self.cfg['balance_floor']:.0f} floor"
            return bal, False
        return bal, True

    # ---------- order helpers ----------
    def find_order(self, client_order_id):
        for o in self.client.orders(30):
            if o.get("client_order_id") == client_order_id:
                return o
        return None

    def order_fill_debit(self, order):
        """(filled_count, debit incl fees) from an order record."""
        if not order:
            return 0.0, 0.0
        filled = float(order.get("fill_count_fp") or 0)
        debit = 0.0
        for k in ("maker_fill_cost_dollars", "taker_fill_cost_dollars",
                  "maker_fees_dollars", "taker_fees_dollars"):
            debit += float(order.get(k) or 0)
        return filled, debit

    def record_position(self, ticker, side, count, debit, close_ts, dry=False):
        if count <= 0 or debit <= 0:
            return
        rec = {"ticker": ticker, "side": side, "count": count, "debit": debit,
               "close_ts": close_ts, "settled": False, "dry": dry}
        # merge same window/side
        for p in self.pending:
            if p["ticker"] == ticker and p["side"] == side and not p["settled"]:
                p["count"] += count
                p["debit"] += debit
                return
        self.pending.append(rec)

    def settle_pending(self):
        for p in self.pending:
            if p["settled"] or time.time() < p["close_ts"] + 45:
                continue
            try:
                m = self.client.market(p["ticker"])
            except Exception as e:
                self.log(f"settle check failed {p['ticker']}: {e}")
                continue
            result = (m.get("result") or "").lower()
            if result not in ("yes", "no"):
                if time.time() > p["close_ts"] + 900:
                    p["settled"] = True
                    self.log(f"SETTLE TIMEOUT {p['ticker']} — marking settled, P&L unknown, check Kalshi")
                continue
            payout = p["count"] if result == p["side"] else 0.0
            pnl = payout - p["debit"]
            p["settled"] = True
            p["result"] = result
            p["pnl"] = pnl
            if not p["dry"]:
                self.realized_pnl += pnl
                self.consecutive_losses = self.consecutive_losses + 1 if pnl < 0 else 0
            self.log(f"SETTLED {p['ticker']} result={result.upper()} side={p['side'].upper()} "
                     f"payout=${payout:.2f} debit=${p['debit']:.2f} pnl=${pnl:+.2f} "
                     f"| session realized=${self.realized_pnl:+.2f} streak_losses={self.consecutive_losses}",
                     {"type": "settlement", **p, "session_realized": self.realized_pnl})

    # ---------- main loop ----------
    def run(self):
        self.banner()
        bal, ok = self.check_balance()
        self.log(f"Balance ${bal:.2f}.",
                 {"type": "session_start", "balance": bal})
        if not ok:
            self.log(f"ABORT: {self.stopped_reason}")
            return
        while self.risk_ok():
            try:
                self.tick()
            except Exception as e:
                self.log(f"tick error (continuing): {type(e).__name__}: {e}",
                         {"type": "error", "error": str(e)})
            self.settle_pending()
            time.sleep(self.cfg["poll_seconds"])
        self.shutdown()

    def shutdown(self):
        # cancel any resting maker order
        cur = self.current or {}
        oid = cur.get("maker_order_id")
        if oid and not cur.get("maker_done"):
            try:
                self.client.cancel(oid)
                self.log("Cancelled resting maker order on shutdown.")
            except Exception as e:
                self.log(f"shutdown cancel failed: {e}")
        # final settle sweep for up to 3 minutes if positions open
        deadline = time.time() + 180
        while any(not p["settled"] for p in self.pending) and time.time() < deadline:
            self.settle_pending()
            if any(not p["settled"] for p in self.pending):
                time.sleep(10)
        try:
            bal = self.client.balance_dollars()
        except Exception:
            bal = float("nan")
        self.log("=" * 64)
        self.log(f"  Session ended: {self.stopped_reason}")
        self.log(f"  Session realized P&L ${self.realized_pnl:+.2f} | balance ${bal:.2f} | windows {len(self.windows_seen)}")
        self.log("=" * 64, {"type": "session_end", "reason": self.stopped_reason,
                           "realized_pnl": self.realized_pnl, "balance": bal})

    def tick(self):
        m = self.client.open_market(self.cfg["series_ticker"])
        if not m:
            self.log("No open market; waiting for next window.")
            return
        ticker = m["ticker"]
        close_ts = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
        open_ts = datetime.fromisoformat(m["open_time"].replace("Z", "+00:00")).timestamp()
        tau = close_ts - time.time()
        age = time.time() - open_ts
        if tau <= 0:
            return
        if ticker not in self.windows_seen:
            self.windows_seen.append(ticker)
            dry = self.cfg.get("paper_mode", False) or (self.cfg["dry_run_first_window"] and len(self.windows_seen) == 1)
            if dry:
                self.dry_window_ticker = ticker
            bal, ok = self.check_balance()
            self.current = {"ticker": ticker, "close_ts": close_ts, "dry": dry,
                            "maker_attempted": False, "maker_order_id": None,
                            "maker_client_id": None, "maker_done": False,
                            "maker_filled_count": 0.0, "maker_debit": 0.0,
                            "maker_side": None, "taker_attempted": False,
                            "taker_debit": 0.0,
                            "window_debit": 0.0, "skip_logged": False}
            self.log(f"NEW WINDOW {ticker} strike=${float(m['floor_strike']):,.2f} "
                     f"{'DRY-RUN (paper)' if dry else 'LIVE'} balance=${bal:.2f}",
                     {"type": "window_open", "ticker": ticker, "dry": dry,
                      "strike": float(m["floor_strike"]), "balance": bal})
            if ticker in self.cfg.get("skip_tickers", []):
                self.current["maker_attempted"] = True
                self.current["taker_attempted"] = True
                self.log(f"SKIP carried window {ticker}: already traded pre-restart, no double-trade")
            if not ok:
                raise SystemExit(self.stopped_reason)
        cur = self.current
        if cur["ticker"] != ticker:
            return  # stale state; next tick re-inits via windows_seen check above
        if self.cfg.get("use_orderbook_ws", True):
            self.book.set_desired([ticker, next_ticker(self.cfg["series_ticker"], close_ts)])

        coinbase_spot = self.feed.refresh_spot()
        sigma = self.feed.refresh_sigma()
        brti_spot = self.brti.value if self.brti.fresh() else None
        spot = brti_spot if brti_spot is not None else coinbase_spot
        divergence = abs(brti_spot - coinbase_spot) if brti_spot is not None else None
        strike = float(m["floor_strike"])
        # quotes from the local WS book (REST orderbook fallback if
        # stale >3s); market REST fields only if book is empty
        book = self.book.get_book(ticker) if self.cfg.get("use_orderbook_ws", True) else None
        if book and (book[0] or book[1]):
            yes_levels, no_levels, book_source, book_age = book
            yes_bid = max((p for p, _ in yes_levels), default=0.0)
            no_bid = max((p for p, _ in no_levels), default=0.0)
            yes_ask = round(1.0 - no_bid, 4) if no_bid else 1.0
            no_ask = round(1.0 - yes_bid, 4) if yes_bid else 1.0
        else:
            book_source, book_age = "market-rest", None
            yes_bid = float(m["yes_bid_dollars"]); yes_ask = float(m["yes_ask_dollars"])
            no_bid = float(m["no_bid_dollars"]); no_ask = float(m["no_ask_dollars"])
        fair = fair_yes(spot, strike, tau, sigma)
        spread = yes_ask - yes_bid
        snap = {"ticker": ticker, "tau": round(tau), "spot": spot, "strike": strike,
                "brti": brti_spot, "coinbase": coinbase_spot,
                "brti_avg_60s": self.brti.avg_60s,
                "brti_last_60s_15min": self.brti.last_60s_15min,
                "fair_yes": round(fair, 4), "yes_bid": yes_bid, "yes_ask": yes_ask,
                "no_bid": no_bid, "no_ask": no_ask, "sigma_min": round(sigma * math.sqrt(60), 6),
                "book_source": book_source,
                "book_age_s": round(book_age, 2) if book_age is not None else None,
                "mkt_yes_bid": float(m["yes_bid_dollars"]), "mkt_yes_ask": float(m["yes_ask_dollars"])}

        # periodic heartbeat log (every ~60s)
        if int(tau) % 60 < self.cfg["poll_seconds"]:
            self.log(f"{ticker} T-{tau/60:.1f}m spot=${spot:,.0f} brti={('$%.0f' % brti_spot) if brti_spot else 'STALE'} cb=${coinbase_spot:,.0f} strike=${strike:,.0f} "
                     f"fairYES={fair*100:.1f}c book {yes_bid*100:.0f}/{yes_ask*100:.0f}c "
                     f"vol1m={sigma*math.sqrt(60)*100:.3f}% sigma_mult={self.cfg.get('sigma_multiplier',0.7)} book={book_source}"
                     f"{'' if book_age is None else f'/{book_age:.1f}s'} mkt={float(m['yes_bid_dollars'])*100:.0f}/{float(m['yes_ask_dollars'])*100:.0f}c{' [DRY]' if cur['dry'] else ''}",
                     {"type": "heartbeat", **snap})

        skip_reason = None
        if spread > 0.02:
            skip_reason = f"spread {spread*100:.0f}c > 2c"
        elif time.time() - self.feed.spot_ts > 10:
            skip_reason = "spot feed stale"
        elif self.cfg.get("use_brti_ws", True) and brti_spot is None:
            skip_reason = f"BRTI WS stale/down ({self.brti.error})"
        elif divergence is not None and divergence > self.cfg.get("brti_max_divergence", 30.0):
            skip_reason = f"BRTI/Coinbase divergence ${divergence:.0f} > $30"
        elif yes_ask > self.cfg.get("decisive_high", 0.93) or yes_bid < self.cfg.get("decisive_low", 0.07):
            skip_reason = (f"decisive pricing (>{self.cfg.get('decisive_high',0.93)*100:.0f}c/"
                           f"<{self.cfg.get('decisive_low',0.07)*100:.0f}c), no chasing")

        # ----- Strategy B: maker (paused unless strategy_b_enabled) -----
        if (self.cfg.get("strategy_b_enabled", False)
                and not cur["maker_attempted"] and 60 <= age and tau >= 360
                and not skip_reason):
            self.try_maker(cur, snap, fair, yes_bid, yes_ask, no_bid, no_ask, close_ts)
        # cancel maker at T-5min, harvest fill
        if cur["maker_order_id"] and not cur["maker_done"] and tau <= 300:
            self.harvest_maker(cur, cancel=True)

        # ----- Strategy A: late taker -----
        if (not cur["taker_attempted"]
                and self.cfg.get("taker_window_min_tau", 150) <= tau <= self.cfg.get("taker_window_max_tau", 540)
                and not skip_reason):
            # make sure maker state is known before topping up
            if cur["maker_order_id"] and not cur["maker_done"]:
                self.harvest_maker(cur, cancel=True)
            self.try_taker(cur, snap, fair, yes_ask, no_ask, close_ts)

        if skip_reason and not cur["skip_logged"] and tau <= self.cfg.get("taker_window_max_tau", 540):
            cur["skip_logged"] = True
            self.log(f"SKIP {ticker}: {skip_reason}", {"type": "skip", "reason": skip_reason, **snap})

    def try_maker(self, cur, snap, fair, yes_bid, yes_ask, no_bid, no_ask, close_ts):
        mid_yes = (yes_bid + yes_ask) / 2
        if fair >= mid_yes + 0.03:
            side, fair_side, best_bid = "yes", fair, yes_bid
        elif (1 - fair) >= (1 - mid_yes) + 0.03:
            side, fair_side, best_bid = "no", 1 - fair, no_bid
        else:
            return  # no edge yet; keep watching until T-6min
        price = floor_cent(min(best_bid, fair_side - self.cfg.get("maker_discount", 0.06), 0.58))
        if price < 0.15:
            cur["maker_attempted"] = True
            self.log(f"B SKIP {cur['ticker']}: maker price {price*100:.0f}c below 15c floor",
                     {"type": "maker_skip", **snap})
            return
        budget = min(self.cfg.get("max_maker_debit", 10.0),
                     self.cfg["max_window_debit"] - cur["window_debit"])
        count = floor_cent(budget / price)
        if count < 1:
            return
        cur["maker_attempted"] = True
        cur["maker_side"] = side
        client_id = f"shabba15-{cur["ticker"]}-B-{int(time.time())}"
        cur["maker_client_id"] = client_id
        yes_price = price if side == "yes" else 1 - price
        self.log(f"B MAKER {'[DRY] would post' if cur['dry'] else 'posting'} {side.upper()} "
                 f"{count:.2f} @ {price*100:.0f}c (fair {fair_side*100:.1f}c, debit<=${count*price:.2f}) {cur['ticker']}",
                 {"type": "maker_order", "side": side, "price": price, "count": count,
                  "dry": cur["dry"], **snap})
        if cur["dry"]:
            cur["maker_done"] = True
            return
        # fresh quote check: post_only 400s if the book moved through us
        fresh = self.client.market(cur["ticker"])
        f_bid = float(fresh["yes_bid_dollars"]); f_ask = float(fresh["yes_ask_dollars"])
        if (side == "yes" and price > f_bid) or (side == "no" and price > 1 - f_ask):
            cur["maker_attempted"] = False
            self.log(f"B requote {cur['ticker']}: book moved to {f_bid*100:.0f}/{f_ask*100:.0f}c, retrying next tick")
            return
        try:
            resp = self.client.place(cur["ticker"], "bid" if side == "yes" else "ask",
                                     count, yes_price, "good_till_canceled", client_id,
                                     self.cfg["exchange_index"], post_only=True,
                                     expiration_time=close_ts - 300)
        except Exception as e:
            cur["maker_attempted"] = False
            cur["maker_errors"] = cur.get("maker_errors", 0) + 1
            if cur["maker_errors"] >= 3:
                cur["maker_attempted"] = True
            self.log(f"B place error ({cur['maker_errors']}/3): {e}")
            return
        order = resp.get("order", resp)
        cur["maker_order_id"] = order.get("order_id")
        self.log(f"B order id={cur['maker_order_id']} status={order.get('status')}",
                 {"type": "maker_ack", "order_id": cur["maker_order_id"],
                  "status": order.get("status")})

    def harvest_maker(self, cur, cancel=False):
        if not cur["maker_order_id"]:
            cur["maker_done"] = True
            return
        order = self.find_order(cur["maker_client_id"])
        status = (order or {}).get("status", "unknown")
        if cancel and status in ("resting", "open", "pending"):
            try:
                self.client.cancel(cur["maker_order_id"])
                self.log(f"B cancel sent {cur['ticker']} (T-5min cancel)")
            except Exception as e:
                self.log(f"B cancel failed: {e}")
            time.sleep(1)
            order = self.find_order(cur["maker_client_id"])
            status = (order or {}).get("status", status)
        filled, debit = self.order_fill_debit(order)
        cur["maker_filled_count"] = filled
        cur["maker_debit"] = debit
        cur["window_debit"] = debit + cur.get("taker_debit", 0.0)
        cur["maker_done"] = True
        if filled > 0:
            self.record_position(cur["ticker"], cur["maker_side"], filled, debit,
                                 cur["close_ts"], dry=cur["dry"])
            self.log(f"B FILLED {cur['maker_side'].upper()} {filled:.2f} debit=${debit:.2f} "
                     f"payout if right=${filled:.2f} {cur['ticker']}",
                     {"type": "maker_fill", "filled": filled, "debit": debit,
                      "side": cur["maker_side"], "ticker": cur["ticker"]})
        else:
            self.log(f"B no fill {cur['ticker']} status={status}",
                     {"type": "maker_nofill", "status": status, "ticker": cur["ticker"]})

    def try_taker(self, cur, snap, fair, yes_ask, no_ask, close_ts):
        # NOTE: taker_attempted is only set once an order is actually placed,
        # so an early thin-edge check does not burn the whole T-9..T-2.5 window.
        remaining = min(self.cfg.get("max_taker_debit", 10.0),
                        self.cfg["max_window_debit"] - cur["window_debit"])
        if remaining < 2:
            cur["taker_attempted"] = True
            self.log(f"A SKIP {cur['ticker']}: window budget spent (${cur['window_debit']:.2f})",
                     {"type": "taker_skip", "reason": "budget", **snap})
            return
        need = self.cfg.get("taker_min_edge", 0.025)
        cross = self.cfg.get("taker_cross_cents", 0.05)
        # Book immediately before ordering: local orderbook_delta WS
        # book (REST orderbook fallback only if WS stale >3s). The old
        # REST market-quote refetch was still a point-in-time read and
        # carried no depth: 10 IOC no-fills Dec 25 sized off best ask
        # without checking contracts actually resting there.
        book = self.book.get_book(cur["ticker"]) if self.cfg.get("use_orderbook_ws", True) else None
        if not book or not (book[0] or book[1]):
            if time.time() - cur.get("taker_skip_log_ts", 0) >= 60:
                cur["taker_skip_log_ts"] = time.time()
                self.log(f"A SKIP {cur['ticker']}: no book depth available "
                         f"(ws error: {self.book.error}) - still watching",
                         {"type": "taker_skip", "reason": "no book", **snap})
            return
        yes_levels, no_levels, book_source, book_age = book
        yes_ask = round(1.0 - max(p for p, _ in no_levels), 4) if no_levels else 1.0
        no_ask = round(1.0 - max(p for p, _ in yes_levels), 4) if yes_levels else 1.0
        # Edge is fair - ask - fee(ask), NEVER fair - limit (phantom
        # edge, 2026-12-25). taker_candidates enforces limit >= ask,
        # no capped fair, 7c/93c traded-ask guard. Then depth-walk:
        # fire only if fair - VWAP - fees >= need for the size the
        # book can actually fill, limit = worst level <= fair-need.
        cands = taker_candidates(fair, yes_ask, no_ask, need=need, cross=cross,
                                 decisive_low=self.cfg.get("decisive_low", 0.07),
                                 decisive_high=self.cfg.get("decisive_high", 0.93))
        if not cands:
            return
        eligible = sorted((c for c in cands if c["eligible"]),
                          key=lambda c: -c["edge"])
        chosen = None; walk = None; walk_reasons = []
        for cand in eligible:
            levels = ask_levels(no_levels if cand["side"] == "yes" else yes_levels)
            w = depth_walk(levels, remaining, cand["fair_side"], need=need,
                           min_debit=self.cfg.get("min_taker_debit", 5.0))
            if w["reason"] is None:
                chosen, walk = cand, w
                break
            walk_reasons.append(f"{cand['side'].upper()}: {w['reason']} "
                                f"depth=${w['depth_debit']:.2f}/{w['depth_contracts']:.2f}ct")
        if chosen is None:
            best = max(eligible or cands, key=lambda c: c["edge"])
            reason = "; ".join(walk_reasons) if walk_reasons else best["reason"]
            if time.time() - cur.get("taker_skip_log_ts", 0) >= 60:
                cur["taker_skip_log_ts"] = time.time()
                self.log(f"A SKIP {cur['ticker']}: {reason} "
                         f"({best['side'].upper()} fair {best['fair_side']*100:.1f}c "
                         f"ask {best['ask']*100:.1f}c edge_vs_ask {best['edge']*100:.1f}c "
                         f"book={book_source}) - still watching",
                         {"type": "taker_skip", "reason": reason,
                          "edge_c": round(best["edge"] * 100, 2),
                          "book_source": book_source, **snap})
            return
        edge, side = chosen["edge"], chosen["side"]
        fair_side, ask = chosen["fair_side"], chosen["ask"]
        count, debit_est, limit = walk["count"], walk["debit"], walk["worst"]
        assert debit_est <= remaining + 1e-9, "taker cap breach"
        assert cur["window_debit"] + debit_est <= self.cfg["max_window_debit"] + 1e-9, "window cap breach"
        assert limit >= ask - 1e-9 and limit <= fair_side - need + 1e-9, "limit outside [ask, fair-need]"
        cur["taker_attempted"] = True
        client_id = f"shabba15-{cur['ticker']}-A-{int(time.time())}"
        yes_price = limit if side == "yes" else round(1.0 - limit, 4)
        self.log(f"A TAKER {'[DRY] would take' if cur['dry'] else 'taking'} {side.upper()} "
                 f"{count:.2f} @ limit {limit*100:.1f}c (ask {ask*100:.1f}c vwap {walk['vwap']*100:.1f}c "
                 f"worst {walk['worst']*100:.1f}c levels {walk['levels_walked']} "
                 f"depth ${walk['depth_debit']:.2f}/{walk['depth_contracts']:.2f}ct book={book_source}"
                 f"{'' if book_age is None else f'/{book_age:.1f}s'}) fair {fair_side*100:.1f}c "
                 f"edge_vs_ask {edge*100:.1f}c edge_vs_vwap {walk['edge_vs_vwap']*100:.1f}c "
                 f"debit~${debit_est:.2f} payout=${count:.2f} {cur['ticker']}",
                 {"type": "taker_order", "side": side, "price": limit, "ask": ask,
                  "count": count, "vwap": round(walk["vwap"], 4),
                  "worst": walk["worst"], "levels_walked": walk["levels_walked"],
                  "depth_debit": walk["depth_debit"],
                  "depth_contracts": walk["depth_contracts"],
                  "book_source": book_source, "book_age_s": book_age,
                  "edge_c": round(edge * 100, 2),
                  "edge_vs_vwap_c": round(walk["edge_vs_vwap"] * 100, 2),
                  "dry": cur["dry"], **snap})
        if cur["dry"]:
            # paper fill simulation: depth existed at decision time,
            # so assume fill at VWAP; settlement logs paper P&L
            cur["taker_debit"] = debit_est
            cur["window_debit"] += debit_est
            self.record_position(cur["ticker"], side, count, debit_est,
                                 close_ts, dry=True)
            self.log(f"A [DRY] simulated fill {side.upper()} {count:.2f} @ vwap "
                     f"{walk['vwap']*100:.1f}c debit=${debit_est:.2f} payout=${count:.2f}",
                     {"type": "taker_fill_sim", "filled": count, "debit": debit_est,
                      "side": side, "ticker": cur["ticker"]})
            return
        resp = self.client.place(cur["ticker"], "bid" if side == "yes" else "ask",
                                 count, yes_price, "immediate_or_cancel", client_id,
                                 self.cfg["exchange_index"])
        # Create Order V2 response carries fill_count /
        # average_fill_price / average_fee_paid: parse directly,
        # poll the order record only if those fields are absent.
        parsed = parse_create_fill(resp, side)
        if parsed is not None:
            filled, debit, avg_side = parsed
            status = "filled" if filled > 0 else "canceled"
        else:
            time.sleep(1)
            rec = self.find_order(client_id) or resp.get("order", resp)
            filled, debit = self.order_fill_debit(rec)
            avg_side = None; status = rec.get("status")
        cur["taker_debit"] = debit
        cur["window_debit"] += debit
        if filled > 0:
            self.record_position(cur["ticker"], side, filled, debit, close_ts)
            bal = self.client.balance_dollars()
            self.log(f"A FILLED {side.upper()} {filled:.2f} debit=${debit:.2f} "
                     f"{'' if avg_side is None else f'avg {avg_side*100:.1f}c '}"
                     f"payout if right=${filled:.2f} balance=${bal:.2f}",
                     {"type": "taker_fill", "filled": filled, "debit": debit,
                      "avg_price": avg_side, "side": side, "balance": bal,
                      "ticker": cur["ticker"]})
        else:
            cur["taker_attempts"] = cur.get("taker_attempts", 0) + 1
            self.log(f"A no fill {cur['ticker']} status={status} "
                     f"(attempt {cur['taker_attempts']}/3)",
                     {"type": "taker_nofill", "ticker": cur["ticker"],
                      "attempt": cur["taker_attempts"]})
            if cur["taker_attempts"] < 3:
                cur["taker_attempted"] = False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"))
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        assert abs(fair_yes(50000, 50000, 600, 0.0001) - 0.5) < 0.01
        assert fair_yes(50100, 50000, 180, 0.0001) > 0.8
        assert fair_yes(49900, 50000, 180, 0.0001) < 0.2
        assert taker_fee(40, 0.5) == 0.70
        assert floor_cent(min(0.51 + 0.02, 0.574)) == 0.53  # ask+2c under fair
        assert floor_cent(min(0.51 + 0.02, 0.52)) == 0.52   # capped at fair
        # Phantom-edge regression (2026-12-25 21:21 EST): fairYES capped
        # 95c, NO ask 9.9c. Old code claimed 2.9c edge vs a 2c limit and
        # sized 935.80 contracts. Must skip: fair pinned at cap, and the
        # NO edge vs ask is negative.
        phantom = taker_candidates(0.95, 0.902, 0.099)
        assert not any(c["eligible"] for c in phantom), phantom
        no_c = [c for c in phantom if c["side"] == "no"][0]
        assert no_c["edge"] < 0 and no_c["limit"] < no_c["ask"], no_c
        # Mirror image: fairYES capped 5c, YES ask 9.9c must also skip.
        assert not any(c["eligible"] for c in taker_candidates(0.05, 0.099, 0.902))
        # Limit below ask (fair 60c, ask 58c -> limit 57c) must skip even
        # though a limit-based edge would look positive.
        assert not any(c["eligible"] for c in taker_candidates(0.60, 0.58, 0.43))
        # Decisive traded ask (>93c / <7c) must skip on that side.
        assert not any(c["eligible"] for c in taker_candidates(0.94, 0.94, 0.07))
        assert not any(c["eligible"] for c in taker_candidates(0.06, 0.06, 0.95))
        # Genuine edge vs ask still fires: fair 67c, ask 55c.
        good = [c for c in taker_candidates(0.67, 0.55, 0.46) if c["eligible"]]
        assert len(good) == 1 and good[0]["side"] == "yes", good
        assert good[0]["limit"] >= good[0]["ask"] and good[0]["edge"] >= 0.025
        # Sizing uses max(ask, limit), debit cap hard incl. fees: the
        # phantom 2c limit must never size off 2c.
        count, debit, size_price = taker_count(20.0, 0.099, 0.02)
        assert size_price == 0.099 and debit <= 20.0 and count < 200, (count, debit)
        count, debit, size_price = taker_count(20.0, 0.55, 0.60)
        assert size_price == 0.60 and debit <= 20.0, (count, debit)
        # Depth-walk: ask levels from opposite bids (NO bid 45c = YES ask 55c)
        lv = ask_levels([(0.45, 10.0), (0.43, 100.0), (0.40, 100.0)])
        assert lv == [(0.55, 10.0), (0.57, 100.0), (0.6, 100.0)], lv
        # Full $20 walk: fair 67c, cap 64.5c, all levels acceptable
        w = depth_walk(lv, 20.0, 0.67)
        assert w["reason"] is None and w["debit"] <= 20.0, w
        assert w["worst"] <= 0.645 and w["edge_vs_vwap"] >= 0.025, w
        assert w["count"] > 30 and w["levels_walked"] >= 2, w
        # VWAP math exact: 10 @55c + rest @57c
        assert abs(w["vwap"] - (10 * 0.55 + (w["count"] - 10) * 0.57) / w["count"]) < 0.001, w
        # Insufficient depth: only $2.75 acceptable -> skip (<$5 min)
        w = depth_walk([(0.55, 5.0)], 20.0, 0.67)
        assert w["reason"] and "insufficient depth" in w["reason"], w
        # Size down to available depth when >=$5: 15ct @55c ~= $8.42
        w = depth_walk([(0.55, 15.0)], 20.0, 0.67)
        assert w["reason"] is None and w["count"] == 15.0 and 5 <= w["debit"] < 20, w
        # Levels above cap fair-need are never walked (worst <= cap)
        w = depth_walk([(0.55, 5.0), (0.70, 1000.0)], 20.0, 0.60)
        assert w["reason"] and "insufficient" in w["reason"] and w["worst"] == 0.55, w
        # VWAP edge fail: best ask passes, deeper levels drag VWAP.
        # fair 60c cap 57.5c: 1ct@50c + many@57.5c -> vwap ~57.4c,
        # fee ~1.7c -> edge ~0.9c < 2.5c despite 50c best ask.
        w = depth_walk([(0.50, 1.0), (0.575, 100.0)], 20.0, 0.60)
        assert w["reason"] and "VWAP edge" in w["reason"], w
        # Create-response fill parsing (YES and NO sides)
        f = parse_create_fill({"fill_count": "10.00", "average_fill_price": "0.5600",
                               "average_fee_paid": "0.0170"}, "yes")
        assert f[0] == 10.0 and abs(f[1] - 5.77) < 1e-9 and f[2] == 0.56, f
        f = parse_create_fill({"order": {"fill_count": "10.00",
                               "average_fill_price": "0.5600",
                               "average_fee_paid": "0.0170"}}, "no")
        assert abs(f[2] - 0.44) < 1e-9 and abs(f[1] - 4.57) < 1e-9, f
        assert parse_create_fill({"fill_count": "0.00"}, "yes") == (0.0, 0.0, None)
        assert parse_create_fill({}, "yes") is None
        # next ticker derivation (close 22:00 EST -> 2215-15)
        import calendar
        close = calendar.timegm((2026, 12, 26, 3, 0, 0))  # 22:00 EST Dec 25
        assert next_ticker("KXBTC15M", close) == "KXBTC15M-26DEC252215-15"
        print("self-test ok: model + fee math + phantom-edge guard + depth-walk + fill parse behave")
        return
    cfg = dict(DEFAULTS)
    if os.path.exists(args.config):
        cfg.update(json.load(open(args.config)))
    Trader(cfg).run()


if __name__ == "__main__":
    main()
