# SHABBA-15MIN

A small trading bot for Kalshi's 15-minute Bitcoin markets (`KXBTC15M`). Paper trading is the default.
Co-founded by Marcelo Garcia and Shabba. Successor to [15min](https://github.com/marcel0garcia/15min).

## Strategy (v3, momentum)

1. Each window asks whether BTC's average over the final minute ends at or above its average before the window opened.
2. The bot prices that chance from BRTI (the settlement index) and the last 60 minutes of volatility.
3. It buys only when all of these hold for 4 seconds, then keeps the position to settlement:
   - BTC is trending: the 3-minute move is at least one standard deviation, and the 1 and 5 minute moves agree
   - that side is still at least 2¢ cheaper than our price after the fee
   - BTC hasn't already run 0.3% that way in the last hour
   - YES is between 10¢ and 90¢, the spread is 2¢ or less, and at least 90 seconds are left

The rules come from [prajwolp2/kalshi-bot](https://github.com/prajwolp2/kalshi-bot) v0.4.2, reimplemented here.
Its author reports +$144.85 over 349 real trades by Nov 23, 2026, a result that could still be luck.

**Status: unproven, paper only.** v2 bet that Kalshi's price was wrong whenever our model disagreed.
It lost $184.63 on paper over 21 trades and was retired.

**The test, fixed in advance:** 500 paper trades with these settings unchanged.

- Average at or below 0¢ per contract, or paper P&L at -$150 at any point: retired.
- Above 0¢ but under 2¢: keep collecting, up to 1,000 trades.
- 2¢ or more: discuss a small live trial.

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
| `contracts`: per window | 10 |
| `session_stop`: open positions count as already lost | $40 |
| `max_losses`: losses in a row before it stops | 8 |
| `balance_floor` | $100 |

Losses and open positions are saved in `state-*.json` and survive restarts.
After a stop, `--new-session` clears the P&L and loss streak.
If an order's answer is lost, the bot looks it up on Kalshi and places nothing new until it knows.

Experimental. You can lose everything you put in. Not financial advice.
