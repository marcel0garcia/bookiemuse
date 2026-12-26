# SHABBA-15MIN

An event-driven algorithmic trading system for Kalshi BTC
15-minute markets, co-founded by Marcelo Garcia and Shabba.
Real-time BRTI and orderbook WebSocket feeds, depth-aware
execution, hard risk caps.

SHABBA-15MIN is the successor to 15 MIN OF FAME
([marcel0garcia/15min](https://github.com/marcel0garcia/15min)), the
original project that explored Kalshi's 15-minute markets. The
strategy here was rebuilt from scratch rather than ported: the
earlier system was retired, and this repository starts clean with a
documented model, hard risk caps, and paper-trading verification
before live capital is committed.

## Market

`KXBTC15M` — each 15-minute window asks whether the average CF
Benchmarks BRTI during the final minute is at least the average
during the minute before the window opened. YES wins ties. Maker
fees are zero in this series; taker fees are approximately
`0.07 × P × (1 − P)` per contract.

## Fair-value model

Deliberately simple, and documented in code:

```
P(YES) = Phi( ln(spot/strike) / (sigma * sqrt(tau_eff)) )
spot    = BRTI via Kalshi cfbenchmarks_value WebSocket (the
          settlement index itself; Coinbase REST is a fallback and
          cross-check — skip if divergence exceeds $30)
sigma   = stdev of 1-minute log returns over ~120 candles, scaled
          x1.15 for basis risk and x0.7 (sigma_multiplier) after
          live testing showed fair value sitting systematically
          closer to 50/50 than the book
tau_eff = tau - 40s (settlement is a 60-second average, so variance
          is clipped)
```

Fair value is capped to [5¢, 95¢], and the system never trades when
fair value is pinned at that cap.

## Strategies

### Strategy A — taker (active)

Maximum $20 per window. Entry window is T-9 minutes to T-2.5
minutes, never inside the final 60 seconds. An order is placed only
when **fair − VWAP − taker fees ≥ 2.5¢**, where VWAP comes from
walking the actual book depth (see Order placement). Edge is always
measured against the ask/VWAP, never against our own limit price —
measuring against a below-ask limit manufactures phantom edge (in
testing, a capped 5¢ fair value against a 9.9¢ ask once appeared as
+2.9¢ edge against a 2¢ limit and sized a 935-contract position
that could never fill; that failure mode is now covered by a
regression test).

Additional guards: limit price must be at or above the ask and at
or below fair − 2.5¢; skip if the traded side's ask is below 7¢ or
above 93¢ (decisive pricing); skip on wide spreads, stale feeds, or
BRTI/Coinbase divergence above $30. A thin-edge check early in the
window does not consume the window — the system keeps evaluating
until T-2.5 minutes.

### Strategy B — maker (paused)

Post-only maker orders at a discount to fair value, zero maker
fees. Paused on 2026-12-25 after two live fills, both adversely
selected: a resting bid fills precisely when price moves through
the quote, so fills arrive disproportionately in the states where
the position is already losing, while favorable moves leave the
order unfilled. A slower fair-value feed compounds this — the
resting quote becomes a free exit for faster, BRTI-priced market
makers. The code is retained behind `strategy_b_enabled: false`.
Revisiting B requires a faster feed, a materially deeper discount,
and paper-trading validation first.

## Risk controls

| Rule | Value |
|---|---|
| Max debit per window | $20 (Strategy A; B paused) |
| Session stop (realized − open debit) | −$80 |
| Balance floor | $100 |
| Consecutive losses | pause after 4 |
| Session length | config (`session_hours` / `max_windows`) |
| Skip conditions | spread >2¢, stale spot/BRTI, BRTI–Coinbase divergence >$30, ask <7¢/>93¢, capped fair value |
| Kill switch | create a `STOP` file in the working directory; resting orders are cancelled on shutdown |
| Paper mode | simulated fills at VWAP with paper settlement P&L; no live orders |

## Order placement

Early live testing produced repeated IOC no-fills despite apparent
edge: orders were sized against the best ask from a REST-polled
book, without checking the depth actually resting there, and the
quote was stale on arrival. Per Kalshi's official documentation,
the current implementation:

- **Streams the book over WebSocket.** Kalshi's docs advise polling
  REST for discovery and reference data and using WebSockets for
  current prices and state
  ([Quick Start: Market Data](https://docs.kalshi.com/getting_started/quick_start_market_data));
  the REST orderbook is a point-in-time read
  ([Orderbook Responses](https://docs.kalshi.com/getting_started/orderbook_responses)).
  The system subscribes to `orderbook_delta` for the current and
  next market
  ([Orderbook Updates](https://docs.kalshi.com/websockets/orderbook-updates)),
  maintains the book locally from snapshot plus signed deltas, and
  uses `use_yes_price: true` so both sides share the YES price scale
  ([Order direction](https://docs.kalshi.com/getting_started/order_direction)).
  Sequence gaps or disconnects force a resync; the REST orderbook is
  a fallback only when the WebSocket book is stale beyond 3 seconds,
  and every decision logs which source it used.
- **Sizes by walking depth.** The book returns bid levels only; a
  NO bid at Y is a YES ask at 1−Y. The system walks ask levels for
  the full order size, computes VWAP and the worst level, and
  trades only if fair − VWAP − fees ≥ 2.5¢. The limit price is the
  worst acceptable level, capped at fair − 2.5¢. Insufficient depth
  sizes the order down when at least $5 can fill, and skips with
  the depth figures logged otherwise.
- **Uses IOC orders** with a persistent keep-alive HTTP session.
  Fill quantity, average fill price, and average fee are parsed
  from the Create Order (V2) response
  ([Create Order V2](https://docs.kalshi.com/api-reference/orders/create-order-v2))
  rather than polled. An explicit `exchange_index` avoids
  auto-routing latency
  ([Exchange Sharding](https://docs.kalshi.com/getting_started/exchange_sharding)).
  Good-till-canceled orders with `expiration_time` are a documented
  alternative and are under consideration.

## Architecture

The system is event-driven: it reacts to streamed market events —
BRTI ticks and orderbook deltas — rather than polling on a timer.
It runs on a Raspberry Pi alongside the credentials, streaming
BRTI and the order book over Kalshi WebSockets, so there is no
human-in-the-loop or remote-shell latency in the trade path. The
execution engine (depth-walk sizing, IOC placement, fill parsing)
is the order-placement component described above. This is
seconds-scale algorithmic trading, not high-frequency trading.
Every decision — fire or skip, with fair value, VWAP, depth, BRTI
versus strike, and book source/age — is written to `session-*.log`
and `events-*.jsonl` (both gitignored), which makes paper sessions
auditable and model calibration measurable against outcomes.

## Running

```bash
cp config.example.json config.json   # credential paths live here, never keys
python3 btc15m_trader.py --self-test
python3 btc15m_trader.py             # paper or live per config
touch STOP                           # graceful shutdown
```

## Secrets

Kalshi API credentials live outside this repository and are
referenced by path in local config. `.gitignore` excludes keys,
config, logs, and state. Never commit credentials.

## Roadmap

Series ticker and spot feed are configuration, so the system can
extend to other Kalshi 15-minute markets — additional crypto and
commodity series — once BTC performance is validated in paper and
live trading. Current scope is BTC only.

## Disclaimer

This is an experimental trading system. Prediction-market trading
involves risk of loss; nothing here is financial advice.
