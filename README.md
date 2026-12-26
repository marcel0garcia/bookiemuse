# SHABBA-15MIN

A small trading bot for Kalshi's 15-minute Bitcoin markets (`KXBTC15M`). Paper trading is the default.
Co-founded by Marcelo Garcia and Shabba. Successor to [15min](https://github.com/marcel0garcia/15min).

## Strategy

1. Each window asks whether BTC's average over the final minute ends at or above its average before the window opened.
2. The bot prices that chance from BRTI (the settlement index) and the last 60 minutes of volatility.
3. It buys a side only when all of these hold, then keeps it to settlement:
   - Kalshi's price is at least 8¢ cheaper than ours after the fee
   - the gap has lasted 5 seconds
   - BTC is at least $25 from the strike
   - there are 9 to 2.5 minutes left

It decides on every BRTI tick, about once a second. Most windows have no trade.

**Status: unproven.** Public studies find these prices efficient. The rule above is the closest thing to an edge
in one of them, and it was not statistically significant.

## Run

Needs Python 3.9+ on Linux or macOS.

```bash
pip install -r requirements.txt
cp config.example.json config.json        # paths to your keys, never the keys themselves
python3 btc15m_trader.py                  # paper
python3 score.py events-paper-*.jsonl     # is it working?
touch STOP                                # stop; delete the file before the next run
python3 -m pytest tests -q                # needs: pip install pytest
```

Real money needs both `"paper_mode": false` in `config.json` and `--live` on the command line.

## Limits (live)

| Setting | Default |
|---|---|
| `bet`: most to spend per window, fees included | $20 |
| `session_stop`: open positions count as already lost | $80 |
| `max_losses`: losses in a row before it stops | 4 |
| `balance_floor` | $100 |

Losses and open positions are saved in `state-*.json` and survive restarts.
After a stop, `--new-session` clears the P&L and loss streak.
If an order's answer is lost, the bot looks it up on Kalshi and places nothing new until it knows.

Experimental. You can lose everything you put in. Not financial advice.
