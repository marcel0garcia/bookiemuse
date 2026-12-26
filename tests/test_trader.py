"""No network, no credentials, no orders:  python -m pytest tests -q"""
import json, math, os, random, sys
from datetime import datetime, timezone
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import btc15m_trader as bt

T0 = 1_800_000_000 - 1_800_000_000 % 900


class Clock:
    """Stands in for the time module, so hours of trading run in seconds."""
    now = float(T0)
    def time(self): return self.now
    def sleep(self, s): self.now += s


class Exchange:
    """Holds the true orders and cash. The bot only sees it through the client methods."""
    def __init__(self, clock):
        self.clock, self.fills, self.sent = clock, [], []
        self.mode, self.down, self.cash, self.results, self.strike = "ok", 0, 500.0, {}, 90000.0
        self.pending_result = False

    def check(self):
        if self.down:
            self.down -= 1
            raise RuntimeError("HTTP 502")

    def balance(self, shard=None): self.check(); return self.cash
    def ticker(self): return f"W{int(self.clock.now // 900)}"
    def open_market(self, series):
        self.check()
        close = (self.clock.now // 900 + 1) * 900
        return {"ticker": self.ticker(), "floor_strike": self.strike, "exchange_index": 2,
                "close_time": datetime.fromtimestamp(close, timezone.utc).isoformat().replace("+00:00", "Z")}
    def market(self, t):
        self.check()
        return {"result": "" if self.pending_result else self.results.get(t, "")}
    def orders(self, ticker): self.check(); return [o for o in self.fills if o["ticker"] == ticker]

    def buy(self, ticker, side, count, limit, oid, shard=None):
        self.sent.append(oid)
        if self.mode == "reject": raise bt.Rejected("HTTP 400")
        if self.mode == "lost": raise TimeoutError("never arrived")
        if self.mode == "nofill": return {"fill_count": "0.00"}
        cost = count * limit / bt.ONE + bt.fee(count, limit)
        self.cash -= cost
        self.fills.append({"client_order_id": oid, "ticker": ticker, "status": "executed", "side": side,
                           "fill_count_fp": f"{count}.00", "cost": cost})
        if self.mode == "timeout": raise TimeoutError("filled, but the answer was lost")
        yes = limit if side == "yes" else bt.ONE - limit
        return {"fill_count": f"{count}.00", "average_fill_price": f"{yes / bt.ONE:.4f}",
                "average_fee_paid": f"{bt.fee(count, limit) / count:.6f}"}


class Feed:
    error, value = None, 90100.0
    def __init__(self): self.yes, self.no = {5400: 500.0}, {4500: 500.0}      # 54/55c
    def watch(self, t): pass
    def read(self, t): return self.value, dict(self.yes), dict(self.no)


class Vol:
    error, sigma = None, 0.0005 / 60 ** 0.5
    def read(self, brti): return self.sigma


@pytest.fixture
def world(tmp_path, monkeypatch):
    clock = Clock(); clock.now = T0 + 500.0
    monkeypatch.setattr(bt, "time", clock)
    monkeypatch.setattr(bt, "BASE_DIR", str(tmp_path))
    monkeypatch.setattr(bt, "KalshiClient", lambda *a: ex)
    ex = Exchange(clock); (tmp_path / "k").write_text("x")

    def make(new_session=False, **over):
        cfg = dict(bt.DEFAULTS, key_id_path=str(tmp_path / "k"), private_key_path=str(tmp_path / "k"),
                   **{"paper_mode": False, **over})
        t = bt.Trader(cfg, new_session)
        t.feed, t.vol = Feed(), Vol()
        return t
    make.ex, make.clock, make.dir = ex, clock, tmp_path
    return make


def go(t, clock, seconds=12):
    for _ in range(seconds):
        try: t.step()
        except Exception: pass
        clock.now += 1


def finish(t, clock, result, ex):
    ex.results[t.state["positions"][0]["ticker"]] = result
    clock.now = t.state["positions"][0]["close"] + 30
    t.update_positions()


# ---- the twelve v1 defects
def test_01_paper_is_the_default():
    assert bt.DEFAULTS["paper_mode"] is True
    assert bt.load_config("/does/not/exist")["paper_mode"] is True

def test_02_fill_behind_a_timeout_is_still_tracked(world):
    t = world(); world.ex.mode = "timeout"; go(t, world.clock, 30)
    assert len(world.ex.sent) == 1 and t.state["positions"][0]["status"] == "open"
    assert t.open_cost() == pytest.approx(world.ex.fills[0]["cost"])

def test_03_restart_does_not_forget_or_double_trade(world):
    a = world(); go(a, world.clock); assert a.open_cost() > 0
    b = world(); go(b, world.clock)
    assert len(world.ex.sent) == 1 and b.open_cost() == a.open_cost()

def test_04_restart_keeps_losses(world):
    a = world(); go(a, world.clock); finish(a, world.clock, "no", world.ex)
    assert a.state["pnl"] < 0 and world().state["pnl"] == a.state["pnl"]
    assert world(new_session=True).state["pnl"] == 0

def test_05_failed_balance_call_does_not_kill_the_window(world):
    t = world(); world.ex.down = 3; go(t, world.clock, 25)
    assert len(world.ex.sent) == 1

def test_06_unknown_settlement_blocks_trading(world):
    t = world(); go(t, world.clock); world.ex.pending_result = True
    world.clock.now = t.state["positions"][0]["close"] + 1000; t.update_positions()
    assert t.open_cost() > 0 and t.budget() == 0

def test_07_balance_floor_stops_and_run_exits_cleanly(world):
    t = world(); world.ex.cash = 50.0; go(t, world.clock)
    assert "floor" in t.stop_reason() and not world.ex.sent

def test_08_paper_pnl_is_counted_and_sends_nothing(world):
    t = world(paper_mode=True); go(t, world.clock); finish(t, world.clock, "no", world.ex)
    assert t.state["pnl"] < 0 and not world.ex.sent

@pytest.mark.parametrize("bid", [800, 1500, 3300, 5100, 6000])
def test_09_two_cent_spread_is_allowed(world, bid):
    t = world(); t.feed.yes, t.feed.no = {bid: 500.0}, {bt.ONE - bid - 200: 500.0}; go(t, world.clock)
    assert len(world.ex.sent) == 1

def test_10_stops_at_the_last_good_level():
    n, limit, cost = bt.walk([(5400, 10), (5750, 1000)], 20, 0.60, 0.025)
    assert (n, limit) == (10, 5400) and cost == pytest.approx(5.40 + 0.18)

def test_11_fee_rounding_is_exact():
    assert bt.fee(100, 5000) == 1.75 and bt.fee(40, 5000) == 0.70

def test_12_old_settings_are_refused(tmp_path):
    f = tmp_path / "c.json"; f.write_text('{"sigma_multiplier": 0.7}')
    with pytest.raises(SystemExit): bt.load_config(str(f))


# ---- strategy
def test_fair_price():
    assert bt.fair_yes(100, 100, 600, 1e-4) == 0.5
    # (600-40) seconds of variance: one standard deviation above the strike
    assert bt.fair_yes(100 * math.exp(1e-4 * 560 ** .5), 100, 600, 1e-4) == pytest.approx(0.8413, abs=1e-3)

def test_walk_never_exceeds_budget_or_loses_the_edge():
    rng = random.Random(1)
    for _ in range(3000):
        levels = sorted({rng.randrange(100, 9900): rng.randrange(1, 60) for _ in range(6)}.items())
        fair, budget = rng.uniform(.05, .95), rng.uniform(1, 50)
        n, limit, cost = bt.walk(levels, budget, fair, 0.05)
        assert cost <= budget + 1e-9 and (not n or bt.edge(fair, limit) >= 0.05 - 1e-6)

def test_brief_edge_is_ignored(world):
    t = world(); go(t, world.clock, 3); t.feed.no = {1500: 500.0}; t.feed.yes = {8400: 500.0}
    go(t, world.clock, 3); assert not world.ex.sent

@pytest.mark.parametrize("change", ["near", "early", "late", "wide"])
def test_no_trade_when(world, change):
    t = world()
    if change == "near": t.feed.value, t.feed.no, t.feed.yes = 90020.0, {8000: 500.0}, {1900: 500.0}
    if change == "early": world.clock.now = T0 + 100.0
    if change == "late": world.clock.now = T0 + 800.0
    if change == "wide": t.feed.yes = {5000: 500.0}
    go(t, world.clock); assert not world.ex.sent

def test_no_side_price_is_sent_on_the_yes_scale():
    sent = {}
    c = bt.KalshiClient.__new__(bt.KalshiClient); c.request = lambda m, p, body: sent.update(body)
    c.buy("T", "no", 10, 4600, "id", 2)
    assert (sent["side"], sent["price"], sent["count"]) == ("ask", "0.5400", "10.00")

def test_three_no_fills_then_leave_the_window(world):
    t = world(); world.ex.mode = "nofill"; go(t, world.clock, 100)
    assert len(world.ex.sent) == 3 and not t.state["positions"]

def test_losses_stop_live_trading(world):
    t = world(); t.state["losses"] = 4; go(t, world.clock); assert not world.ex.sent
    t.state.update(losses=0, pnl=-70.0); go(t, world.clock); assert world.ex.fills[0]["cost"] <= 10


# ---- order book stream
def test_book_stream():
    f = bt.Feed(None); f.want = "T"
    f.apply({"type": "cfbenchmarks_value", "msg": {"data": '{"value": "90000.5"}'}})
    f.apply({"type": "orderbook_snapshot", "msg": {"market_ticker": "T", "yes_dollars_fp": [["0.5400", "10.00"]],
                                                   "no_dollars_fp": [["0.5500", "7.00"]]}})
    assert f.read("T") == (90000.5, {5400: 10.0}, {4500: 7.0})
    f.apply({"type": "orderbook_delta", "msg": {"market_ticker": "T", "side": "no", "price_dollars": "0.5500", "delta_fp": "-7.00"}})
    f.apply({"type": "orderbook_delta", "msg": {"market_ticker": "T", "side": "yes", "price_dollars": "0.5300", "delta_fp": "3.00"}})
    assert f.read("T")[1:] == ({5400: 10.0, 5300: 3.0}, {})
    f.brti_at -= 10; assert f.read("T") is None


def test_a_missed_message_drops_the_book():
    class Socket:
        msgs = [{"type": "orderbook_snapshot", "sid": 1, "seq": 1, "msg": {"market_ticker": "T"}},
                {"type": "orderbook_delta", "sid": 1, "seq": 3, "msg": {}}]
        def recv(self, timeout): return json.dumps(self.msgs.pop(0))
    f = bt.Feed(None); f.want = "T"
    with pytest.raises(RuntimeError, match="missed"): f.listen(Socket(), "T")


# ---- everything going wrong at once
@pytest.mark.parametrize("seed", range(5))
def test_chaos_books_match_the_exchange(world, seed):
    """100 windows of random timeouts, outages, rejects and restarts. Our P&L
    must equal the exchange's cash change, with at most one fill per window."""
    rng, ex, clock = random.Random(seed), world.ex, world.clock
    start = ex.cash = 1e6
    clock.now = float(T0)
    over = dict(session_stop=1e6, max_losses=10**6)
    t, paid = world(**over), set()

    def settle_closed():
        for o in ex.fills:
            w = o["ticker"]
            if w != ex.ticker() and w not in paid:
                paid.add(w); ex.results[w] = r = rng.choice(["yes", "no"])
                ex.cash += float(o["fill_count_fp"]) * (r == o["side"])

    for _ in range(100 * 900 // 3):
        if clock.now % 900 < 3:
            t.feed.value = ex.strike + rng.choice([-1, 1]) * rng.uniform(0, 200)
            p = min(max(int(bt.fair_yes(t.feed.value, ex.strike, 400, Vol.sigma) * 100) + rng.randint(-20, 20), 3), 95)
            t.feed.yes, t.feed.no = {p * 100: 300.0}, {bt.ONE - (p + 1) * 100: 300.0}
        ex.mode = rng.choice(["ok", "ok", "timeout", "lost", "nofill", "reject"])
        if rng.random() < .02: ex.down = rng.randint(1, 5)
        if rng.random() < .01:
            feed = t.feed; t = world(**over); t.feed = feed
        try: t.step()
        except RuntimeError: pass
        settle_closed()
        clock.now += 3
    ex.down = 0
    for _ in range(400):
        clock.now += 5
        settle_closed()
        t.update_positions()
    assert not t.state["positions"] and len(ex.fills) > 20
    assert len({o["ticker"] for o in ex.fills}) == len(ex.fills)
    assert t.state["pnl"] == pytest.approx(ex.cash - start, abs=0.05)
