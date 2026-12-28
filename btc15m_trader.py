#!/usr/bin/env python3
"""SHABBA-15MIN v3: Kalshi BTC 15-minute trader. Paper by default.

Idea: buy with short-term momentum, and only when Kalshi has not caught up.
BTC must be trending (1, 3 and 5 minute moves agree), and that side must still
be `min_edge` cheaper than a random-walk price after fees, for `hold_seconds`.
Hold to settlement. Rules follow github.com/prajwolp2/kalshi-bot (v0.4.2).

    python3 btc15m_trader.py                 paper (default)
    python3 btc15m_trader.py --live          real money; also needs "paper_mode": false
    python3 btc15m_trader.py --new-session   clear P&L and loss streak after a stop
    touch STOP                               no new trades; exits once positions settle
"""
import argparse, base64, collections, fcntl, json, math, os, statistics, sys, threading, time, uuid
from datetime import datetime, timezone

if sys.version_info < (3, 9):
    sys.exit("Python 3.9 or newer is required")

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
HOST, API = "https://external-api.kalshi.com", "/trade-api/v2"
WS_URL, WS_PATH = "wss://external-api-ws.kalshi.com/trade-api/ws/v2", "/trade-api/ws/v2"
ONE = 10000                       # prices are integers: 1 = $0.0001, so 5500 = 55c

DEFAULTS = {
    "paper_mode": True,
    "series_ticker": "KXBTC15M",
    "key_id_path": "~/kalshi/.key_id",
    "private_key_path": "~/kalshi/prod.key",
    # strategy
    "momentum_z": 1.0,            # 3-minute move, in standard deviations
    "max_hour_move": 0.003,       # skip if BTC already ran 0.3% our way in the last hour
    "min_edge": 0.02,             # required edge per contract, after the fee
    "hold_seconds": 4,            # the signal must last this long
    "vol_multiplier": 1.05,
    "max_spread": 0.02,
    "min_mid": 0.10,              # only trade when YES is between these prices
    "max_mid": 0.90,
    "entry_until": 90,            # no entries in the last 90 seconds
    # money
    "contracts": 10,              # per window
    "session_stop": 40.0,         # live only, like the next two
    "max_losses": 8,
    "balance_floor": 100.0,
    "session_hours": 0,           # 0 = run until stopped
}


# ---------------------------------------------------------------- pricing
def fair_yes(spot, strike, tau, sigma):
    """P(settlement average >= strike). The last 60s are averaged, which is
    worth 40 seconds less variance. sigma is per sqrt(second)."""
    z = math.log(spot / strike) / (sigma * math.sqrt(max(tau - 40, 5)))
    return min(0.95, max(0.05, 0.5 * (1 + math.erf(z / math.sqrt(2)))))


def fee(count, price):
    """Taker fee in dollars, rounded up to the cent. price is in ticks."""
    return math.ceil(round(7 * count * price * (ONE - price) / ONE ** 2, 9)) / 100


def edge(fair, price):
    p = price / ONE
    return fair - p - 0.07 * p * (1 - p)


def asks(opposite_bids):
    """A NO bid at 45c is a YES ask at 55c, and the other way round."""
    return sorted((ONE - p, c) for p, c in opposite_bids.items())


def walk(levels, contracts, budget, fair, min_edge):
    """Take asks cheapest first, up to `contracts`, while each level still has
    the edge and the budget holds. Returns (whole contracts, limit price, cost with fees)."""
    count, spent, limit = 0, 0.0, None
    for price, size in levels:
        if edge(fair, price) < min_edge - 1e-9:
            break
        each = price / ONE + 0.07 * price * (ONE - price) / ONE ** 2
        take = min(int(size), contracts - count, int((budget - 0.01 - spent) / each))     # a cent for fee rounding
        if take > 0:
            count, spent, limit = count + take, spent + take * each, price
    return count, limit, math.ceil(round(spent * 100, 6)) / 100


def trend(now, past, sigma, z):
    """+1 up, -1 down, 0 none. `past` holds BRTI 1, 3 and 5 minutes ago."""
    one, three, five = (math.log(now / p) for p in past)
    score = three / (sigma * math.sqrt(180))
    if score >= z and one > 0 and five > 0:
        return 1
    if score <= -z and one < 0 and five < 0:
        return -1
    return 0


# ---------------------------------------------------------------- Kalshi
class Rejected(RuntimeError):
    """The exchange answered and definitely did not accept the request."""


class KalshiClient:
    def __init__(self, key_id, pem):
        self.key_id, self.http = key_id, requests.Session()
        self.key = serialization.load_pem_private_key(pem.encode(), password=None)

    def headers(self, method, path):
        ts = str(int(time.time() * 1000))
        sig = self.key.sign((ts + method + path.split("?")[0]).encode(),
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=32), hashes.SHA256())
        return {"KALSHI-ACCESS-KEY": self.key_id, "KALSHI-ACCESS-TIMESTAMP": ts,
                "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode()}

    def request(self, method, path, body=None):
        r = self.http.request(method, HOST + API + path, headers=self.headers(method, API + path),
                              json=body, timeout=8)
        if r.status_code >= 400:
            # 408/409/5xx do not prove that an order failed, so they are not Rejected
            kind = Rejected if r.status_code < 500 and r.status_code not in (408, 409) else RuntimeError
            raise kind(f"HTTP {r.status_code} {method} {path}: {r.text[:300]}")
        return r.json()

    def balance(self, shard=None):
        q = "" if shard is None else f"?exchange_index={shard}"
        return float(self.request("GET", "/portfolio/balance" + q)["balance_dollars"])

    def open_market(self, series):
        ms = self.request("GET", f"/markets?series_ticker={series}&status=open&limit=10").get("markets", [])
        ms = [m for m in ms if m.get("status") == "active" and m.get("floor_strike")]
        return min(ms, key=lambda m: m["close_time"], default=None)

    def market(self, ticker):
        return self.request("GET", f"/markets/{ticker}")["market"]

    def orders(self, ticker):
        return self.request("GET", f"/portfolio/orders?ticker={ticker}&limit=100").get("orders", [])

    def buy(self, ticker, side, count, price, order_id, shard=None):
        """Immediate-or-cancel. Never retried: an unclear answer is looked up instead."""
        body = {"ticker": ticker, "side": "bid" if side == "yes" else "ask", "count": f"{count}.00",
                "price": f"{(price if side == 'yes' else ONE - price) / ONE:.4f}",
                "time_in_force": "immediate_or_cancel", "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": order_id}
        if shard is not None:
            body["exchange_index"] = shard
        return self.request("POST", "/portfolio/events/orders", body)


# ---------------------------------------------------------------- live data
class Feed:
    """One WebSocket carries BRTI (about 1/s) and the current order book. If BRTI
    is arriving, the connection is alive, so a quiet book is a current book."""

    def __init__(self, client):
        self.client, self.lock, self.tick = client, threading.Lock(), threading.Event()
        self.want = self.have = None
        self.books = {"yes": {}, "no": {}}
        self.brti, self.brti_at, self.error = None, 0, "starting"
        self.history = collections.deque(maxlen=400)      # (time, BRTI), a bit over 5 minutes

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def watch(self, ticker):
        self.want = ticker

    def read(self, ticker, max_age=2.5):
        """(BRTI, yes bids, no bids), or None when anything is stale or missing."""
        with self.lock:
            if self.have != ticker or not self.brti or time.time() - self.brti_at > max_age:
                return None
            return self.brti, dict(self.books["yes"]), dict(self.books["no"])

    def past(self, minutes):
        """BRTI that many minutes ago, or None if we were not listening then."""
        with self.lock:
            target = time.time() - 60 * minutes
            old = [(t, v) for t, v in self.history if target - 20 <= t <= target]
        return old[-1][1] if old else None

    def apply(self, m):
        kind, msg = m.get("type"), m.get("msg") or {}
        with self.lock:
            if kind == "cfbenchmarks_value":
                d = msg.get("data")
                d = json.loads(d) if isinstance(d, str) else d or {}
                if d.get("value") is not None:
                    self.brti, self.brti_at = float(d["value"]), time.time()
                    self.history.append((self.brti_at, self.brti))
                    self.tick.set()
            elif kind == "orderbook_snapshot" and msg.get("market_ticker") == self.want:
                # with use_yes_price, NO levels arrive on the YES scale
                rows = lambda k: [(round(float(p) * ONE), float(c)) for p, c in msg.get(k) or []]
                self.books = {"yes": {p: c for p, c in rows("yes_dollars_fp") if c > 0},
                              "no": {ONE - p: c for p, c in rows("no_dollars_fp") if c > 0}}
                self.have = msg["market_ticker"]
            elif kind == "orderbook_delta" and msg.get("market_ticker") == self.have:
                p = round(float(msg["price_dollars"]) * ONE)
                p = p if msg["side"] == "yes" else ONE - p
                book = self.books[msg["side"]]
                book[p] = round(book.get(p, 0) + float(msg["delta_fp"]), 2)
                if book[p] <= 0:
                    del book[p]

    def run(self):
        from websockets.sync.client import connect
        while True:
            ticker = self.want
            try:
                with connect(WS_URL, additional_headers=self.client.headers("GET", WS_PATH), open_timeout=10) as ws:
                    ws.send(json.dumps({"id": 1, "cmd": "subscribe", "params": {
                        "channels": ["cfbenchmarks_value"], "index_ids": ["BRTI"]}}))
                    if ticker:
                        ws.send(json.dumps({"id": 2, "cmd": "subscribe", "params": {
                            "channels": ["orderbook_delta"], "market_tickers": [ticker], "use_yes_price": True}}))
                    self.error = None
                    try:
                        self.listen(ws, ticker)
                    finally:
                        with self.lock:
                            self.have = None      # never trade a book we stopped following
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
                time.sleep(2)

    def listen(self, ws, ticker):
        seqs = {}
        while self.want == ticker:
            m = json.loads(ws.recv(timeout=10))
            if m.get("type") == "error":
                raise RuntimeError(str(m)[:200])
            if m.get("seq") is not None and m.get("type") != "cfbenchmarks_value":
                if m["seq"] > seqs.get(m.get("sid"), m["seq"] - 1) + 1:
                    raise RuntimeError("missed an order book message")
                seqs[m.get("sid")] = m["seq"]
            self.apply(m)


class Vol:
    """Volatility from the last 60 closed one-minute Coinbase candles, and how far BTC
    moved over that hour."""

    def __init__(self):
        self.sigma, self.hour_move, self.close, self.at, self.error = None, 0, None, 0, "starting"

    def start(self):
        threading.Thread(target=self.run, daemon=True).start()

    def run(self):
        while True:
            try:
                r = requests.get("https://api.exchange.coinbase.com/products/BTC-USD/candles",
                                 params={"granularity": 60}, timeout=10)
                r.raise_for_status()
                self.load(r.json())
                self.error = None
            except Exception as e:
                self.error = f"{type(e).__name__}: {e}"
            time.sleep(20)

    def load(self, candles):
        closes = [float(c[4]) for c in sorted(candles) if c[0] + 60 <= time.time()][-61:]
        moves = [math.log(b / a) for a, b in zip(closes, closes[1:])]
        if len(moves) < 60:
            raise RuntimeError("not enough candles")
        per_min = statistics.pstdev(moves)
        if not 0.00003 < per_min < 0.01:
            raise RuntimeError(f"implausible volatility {per_min}")
        self.sigma, self.hour_move = per_min / math.sqrt(60), math.log(closes[-1] / closes[0])
        self.close, self.at = closes[-1], time.time()

    def read(self, brti):
        """sigma, or None when it is old or BRTI and Coinbase disagree by over 1%."""
        if not self.sigma or time.time() - self.at > 180 or abs(brti / self.close - 1) > 0.01:
            return None
        return self.sigma


# ---------------------------------------------------------------- trader
class Trader:
    def __init__(self, cfg, new_session=False):
        self.cfg, self.paper = cfg, cfg["paper_mode"]
        self.mode = "paper" if self.paper else "live"
        self.state_path = os.path.join(BASE_DIR, f"state-{self.mode}.json")
        self.state = {"pnl": 0.0, "losses": 0, "positions": [], "attempts": {}}
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                self.state = json.load(f)       # unreadable state must stop the bot, not reset it
        if new_session:
            self.state.update(pnl=0.0, losses=0)
        read = lambda k: open(os.path.expanduser(cfg[k])).read()
        self.client = KalshiClient(read("key_id_path").strip(), read("private_key_path"))
        self.feed, self.vol = Feed(self.client), Vol()
        self.window, self.edge_since = None, {}
        self.started, self.balance, self.last = time.time(), None, {}
        self.save()

    # ----- small helpers
    def save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, indent=1)
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, self.state_path)

    def log(self, text=None, **event):
        now = datetime.now(timezone.utc)
        if text:
            print(f"[{datetime.now():%H:%M:%S}] {text}", flush=True)
        if event:
            with open(os.path.join(BASE_DIR, f"events-{self.mode}-{now:%Y-%m-%d}.jsonl"), "a") as f:
                f.write(json.dumps({"ts": now.isoformat(timespec="milliseconds"), **event}) + "\n")

    def every(self, name, seconds):
        """True at most once per `seconds`."""
        if time.time() - self.last.get(name, 0) < seconds:
            return False
        self.last[name] = time.time()
        return True

    def open_cost(self):
        return sum(p["cost"] for p in self.state["positions"])

    # ----- risk
    def stop_reason(self):
        s, c = self.state, self.cfg
        if os.path.exists(os.path.join(BASE_DIR, "STOP")):
            return "STOP file"
        if c["session_hours"] and time.time() > self.started + c["session_hours"] * 3600:
            return "session time is up"
        if self.paper:
            return None                          # paper keeps collecting evidence
        if c["session_stop"] + s["pnl"] < 1:
            return f"session stop, P&L ${s['pnl']:+.2f}"
        if s["losses"] >= c["max_losses"]:
            return f"{s['losses']} losses in a row"
        if self.balance is not None and self.balance + self.open_cost() < c["balance_floor"]:
            return f"balance ${self.balance:.2f} is under the floor"

    def budget(self):
        """What the next order may spend. Open positions count as already lost."""
        if any(p["status"] == "unknown" or time.time() > p["close"] + 900 for p in self.state["positions"]):
            return 0.0                           # resolve what we hold first
        if self.paper:
            return self.cfg["contracts"]        # a contract never costs more than $1
        if self.balance is None:
            return 0.0
        return min(self.cfg["session_stop"] + self.state["pnl"] - self.open_cost(),
                   self.balance - self.cfg["balance_floor"])

    # ----- positions
    def drop(self, p):
        self.state["positions"].remove(p)
        self.save()

    def filled(self, p, count, cost):
        p.update(status="open", count=count, cost=round(cost, 4))
        self.save()
        self.log(f"FILLED {p['side'].upper()} {count:g} for ${cost:.2f} (pays ${count:g}) {p['ticker']}", type="fill", **p)

    def resolve(self, p):
        """An order whose answer never arrived: ask the exchange what happened."""
        order = next((o for o in self.client.orders(p["ticker"]) if o.get("client_order_id") == p["id"]), None)
        if order and order.get("status") != "resting":
            n = float(order.get("fill_count_fp") or 0)
            if n:       # cost at our limit, so it is never understated
                return self.filled(p, n, n * p["limit"] / ONE + fee(n, p["limit"]))
            self.log(f"Order did not fill {p['ticker']}", type="nofill", ticker=p["ticker"])
            self.drop(p)
        elif not order and time.time() > p["sent"] + 300:
            self.log(f"CHECK KALSHI: no record of order {p['id']} after 5 minutes; treating it as never placed",
                     type="order_missing", **p)
            self.drop(p)

    def settle(self, p):
        m = self.client.market(p["ticker"])
        result = m.get("result")
        if result in ("yes", "no"):
            value = float(result == p["side"])
        elif result == "scalar" and m.get("settlement_value_dollars") is not None:
            v = float(m["settlement_value_dollars"])
            value = v if p["side"] == "yes" else 1 - v
        else:
            if time.time() > p["close"] + 900 and self.every("overdue", 300):
                self.log(f"WAITING: {p['ticker']} has no result yet. No new trades until it does.")
            return
        pnl = round(p["count"] * value - p["cost"], 4)
        s = self.state
        s["positions"].remove(p)
        s["pnl"] = round(s["pnl"] + pnl, 4)
        s["losses"] = s["losses"] + 1 if pnl < 0 else 0
        self.save()
        self.log(f"SETTLED {p['ticker']} {p['side'].upper()} {'won' if pnl > 0 else 'lost'} ${pnl:+.2f} | "
                 f"{self.mode} P&L ${s['pnl']:+.2f}", type="settlement", result=result, pnl=pnl,
                 session_pnl=s["pnl"], **p)

    def update_positions(self):
        for p in list(self.state["positions"]):
            try:
                if p["status"] == "unknown":
                    if self.every("resolve", 2): self.resolve(p)
                elif time.time() > p["close"] + 20 and self.every("settle" + p["ticker"], 10):
                    self.settle(p)
            except Exception as e:
                if self.every("position error", 30):
                    self.log(f"position check failed, will retry: {e}", type="error", error=str(e))

    # ----- trading
    def next_window(self):
        m = self.client.open_market(self.cfg["series_ticker"])
        if not m:
            return
        close = datetime.fromisoformat(m["close_time"].replace("Z", "+00:00")).timestamp()
        if close <= time.time():
            return
        self.window = {"ticker": m["ticker"], "close": close, "strike": float(m["floor_strike"]),
                       "shard": m.get("exchange_index")}
        self.edge_since, self.balance = {}, None
        self.state["attempts"] = {k: v for k, v in self.state["attempts"].items() if k == m["ticker"]}
        self.feed.watch(m["ticker"])
        self.log(f"WINDOW {m['ticker']} strike ${self.window['strike']:,.2f}", type="window_open",
                 ticker=m["ticker"], strike=self.window["strike"])

    def step(self):
        """One decision, made on each BRTI tick."""
        self.update_positions()
        if not self.window or time.time() >= self.window["close"]:
            self.window = None
            if self.every("next window", 2): self.next_window()
            if not self.window: return
        w, c = self.window, self.cfg
        if not self.paper and self.balance is None and self.every("balance", 2):
            self.balance = self.client.balance(w["shard"])

        data = self.feed.read(w["ticker"])
        sigma = self.vol.read(data[0]) if data else None
        past = [self.feed.past(m) for m in (1, 3, 5)]
        if not sigma or not data[1] or not data[2] or None in past:
            self.edge_since = {}
            if self.every("no data", 60):
                self.log(f"waiting for data (feed: {self.feed.error or 'ok'}, vol: {self.vol.error or 'ok'}, "
                         f"5-minute history: {'missing' if None in past else 'ok'})")
            return
        brti, yes_bids, no_bids = data
        tau = w["close"] - time.time()
        fair = fair_yes(brti, w["strike"], tau, sigma * c["vol_multiplier"])
        way = trend(brti, past, sigma, c["momentum_z"])
        bid, ask = max(yes_bids), ONE - max(no_bids)
        snap = dict(ticker=w["ticker"], tau=round(tau, 1), brti=brti, strike=w["strike"], fair_yes=round(fair, 4),
                    yes_bid=bid / ONE, yes_ask=ask / ONE, sigma=sigma,
                    trend=way, hour_move=round(self.vol.hour_move, 5))
        if self.every("heartbeat", 10):
            self.log(type="heartbeat", **snap)
        if self.every("status", 60):
            self.log(f"T-{tau / 60:.1f}m BRTI ${brti:,.0f} vs ${w['strike']:,.0f} | "
                     f"model {fair * 100:.0f}c, book {bid / 100:g}/{ask / 100:g}c | "
                     f"{('no trend', 'UP', 'DOWN')[way]}")

        ok = (way and tau >= c["entry_until"] and 0 < ask - bid <= round(c["max_spread"] * ONE)
              and c["min_mid"] <= (bid + ask) / 2 / ONE <= c["max_mid"]
              and way * self.vol.hour_move <= c["max_hour_move"]
              and self.state["attempts"].get(w["ticker"], 0) < 3 and not self.stop_reason()
              and not any(p["ticker"] == w["ticker"] for p in self.state["positions"]))
        side, f, levels = ("yes", fair, asks(no_bids)) if way > 0 else ("no", 1 - fair, asks(yes_bids))
        if not ok or edge(f, levels[0][0]) < c["min_edge"]:
            self.edge_since = {}
            return
        if side not in self.edge_since:
            self.edge_since = {side: time.time()}       # a change of side starts the clock again
        if time.time() - self.edge_since[side] < c["hold_seconds"]:
            return
        count, limit, cost = walk(levels, c["contracts"], self.budget(), f, c["min_edge"])
        if count:
            self.edge_since = {}
            self.buy(side, count, limit, cost, f, snap)

    def buy(self, side, count, limit, cost, fair, snap):
        w = self.window
        p = {"id": str(uuid.uuid4()), "ticker": w["ticker"], "side": side, "count": count, "limit": limit,
             "cost": cost, "close": w["close"], "sent": time.time(), "status": "unknown"}
        # saved before it is sent, so neither a timeout nor a crash can hide it
        self.state["positions"].append(p)
        self.state["attempts"][w["ticker"]] = self.state["attempts"].get(w["ticker"], 0) + 1
        self.save()
        self.log(f"BUY {side.upper()} {count} at up to {limit / 100:g}c, model {fair * 100:.0f}c, "
                 f"edge {edge(fair, limit) * 100:.1f}c, ${cost:.2f} [{self.mode}]",
                 type="order", side=side, count=count, limit=limit / ONE, cost=cost, **snap)
        if self.paper:
            return self.paper_fill(p)
        try:
            r = self.client.buy(w["ticker"], side, count, limit, p["id"], w["shard"])
            n = float(r["fill_count"])
            price = r.get("average_fill_price")
            price = limit / ONE if price is None else float(price) if side == "yes" else 1 - float(price)
            paid_fee = r.get("average_fee_paid")
            paid_fee = fee(n, limit) if paid_fee is None else n * float(paid_fee)
        except Rejected as e:
            self.log(f"order rejected: {e}", type="rejected", error=str(e))
            return self.drop(p)
        except Exception as e:
            self.state["attempts"][w["ticker"]] = 3      # never risk buying this window twice
            self.save()
            return self.log(f"no clear answer to the order, checking Kalshi: {e}", type="order_unknown", error=str(e))
        if n:
            self.filled(p, n, n * price + paid_fee)
        else:
            self.log(f"no fill {w['ticker']}", type="nofill", ticker=w["ticker"])
            self.drop(p)
        self.balance = None

    def paper_fill(self, p, delay=0.5):
        """Fill only against what is still in the book half a second later."""
        time.sleep(delay)
        data, n, paid = self.feed.read(p["ticker"]), 0, 0.0
        for price, size in asks(data[2] if p["side"] == "yes" else data[1]) if data else []:
            take = min(int(size), p["count"] - n)
            if price > p["limit"] or not take: break
            n, paid = n + take, paid + take * price / ONE
        if n:
            return self.filled(p, n, paid + fee(n, round(paid / n * ONE)))
        self.log(f"no fill {p['ticker']} (price moved)", type="nofill", ticker=p["ticker"])
        self.drop(p)

    def run(self):
        self.log(f"SHABBA-15MIN v3 momentum | {self.mode.upper()} | {self.cfg['contracts']} contracts per window | "
                 f"edge {self.cfg['min_edge'] * 100:g}c after fees | carried P&L ${self.state['pnl']:+.2f}, "
                 f"{len(self.state['positions'])} open", type="session_start",
                 version=3, settings={k: v for k, v in self.cfg.items() if not k.endswith("_path")})
        self.feed.start(); self.vol.start()
        reason = None
        while True:
            now = self.stop_reason()
            if now and now != reason:
                self.log(f"STOPPING: {now}. No new trades.")
            reason = now
            if reason and not self.state["positions"]:
                break
            try:
                self.step()
            except Exception as e:
                if self.every("step error", 10):
                    self.log(f"error, continuing: {type(e).__name__}: {e}", type="error", error=str(e))
            self.feed.tick.wait(1); self.feed.tick.clear()
        self.log(f"Session ended ({reason}). {self.mode} P&L ${self.state['pnl']:+.2f}",
                 type="session_end", reason=reason, pnl=self.state["pnl"])


def load_config(path):
    cfg = dict(DEFAULTS)
    if os.path.exists(path):
        with open(path) as f:
            mine = json.load(f)
        unknown = sorted(set(mine) - set(DEFAULTS))
        if unknown:
            sys.exit(f"Unknown settings in {path}: {', '.join(unknown)}. Start again from config.example.json.")
        cfg.update(mine)
    return cfg


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=os.path.join(BASE_DIR, "config.json"))
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--new-session", action="store_true")
    a = ap.parse_args()
    cfg = load_config(a.config)
    if a.live and cfg["paper_mode"]:
        sys.exit('--live also needs "paper_mode": false in config.json')
    cfg["paper_mode"] = not a.live
    lock = open(os.path.join(BASE_DIR, ".lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("Another copy is already running.")
    try:
        Trader(cfg, a.new_session).run()
    except KeyboardInterrupt:
        print("Interrupted. Open positions are saved and picked up on the next start.")


if __name__ == "__main__":
    main()
