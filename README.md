# Master Strategy bot (Alpaca paper trading)

The bot trades the Master Strategy every weekday on an Alpaca **paper** account. It runs on GitHub Actions, so no computer needs to be on.

## What it does each day (Pacific time)

| Time | Action |
|---|---|
| 6:00–6:30 AM | Marks the premarket range (high and low of the 5-minute bars) |
| 6:35–8:00 AM | On the first 5-minute close above the high or below the low, buys a call 3 strikes below the price (or a put 3 strikes above). Size: 5% of the start-of-day balance |
| Every 5 minutes | Sells the ORB option if SPY closes back past the middle of the range, or the option is down 30% |
| 11:00 AM | Sells an at-the-money iron butterfly with $5 wings (10%) and an at-the-money $5 call spread (15%) |
| Every 5 minutes | Closes either spread if its loss reaches 50% of its maximum loss |
| 12:50 PM | Sells the ORB option if it is still open |
| 1:00 PM | Butterfly and call spread expire. The bot records their result from SPY's close |

Sizing is the start-of-day balance × the risk share ÷ the trade's maximum loss, rounded down to whole contracts, with at most 200 contracts. Orders are limit orders at the mid price. If an order doesn't fill, the bot moves the price 1 cent at a time, up to 3 cents, then gives up. Exits fall back to a market order.

## Files it writes (in `logs/`, saved to this repository after every run)

- `trades.csv`: one row per finished trade, in the same columns as the P/L dashboard (date, symbol, side, qty, entry_price, exit_price, pnl).
- `fills.csv`: every order, with the mid price when it was sent and the fill. This is the number that decides whether the strategy works live. The backtest assumed about 3 cents per leg.
- `bot-YYYY-MM-DD.log`: everything the bot saw and did.

## One-time setup

1. **Alpaca paper keys.** Log in at alpaca.markets, switch to your **Paper** account (top left), and reset its balance to **$10,000**. Then open **API Keys** on the paper dashboard and generate a key. You'll get a Key ID and a Secret Key. Keep them private and never paste them in chat.
2. **Options level.** In the paper account's settings, check that options trading is on at **Level 3** (needed for spreads).
3. **GitHub repository.** This folder becomes a private GitHub repository. Claude can create it for you once GitHub is connected.
4. **Add the keys to GitHub.** In the repository: **Settings → Secrets and variables → Actions → New repository secret**. Add two secrets:
   - `APCA_API_KEY_ID` = your paper Key ID
   - `APCA_API_SECRET_KEY` = your paper Secret Key
5. **Turn on Actions.** Open the **Actions** tab and enable workflows if GitHub asks.
6. **Test it.** Actions → **Master Strategy bot (paper)** → **Run workflow**. Outside market hours it logs "market closed" or "phase already over" and stops. That means the keys work.

From then on it starts by itself every weekday.

## Market data: free vs. paid

- **Free (default):** Alpaca's free plan only shows live prices from the IEX exchange, which has almost no premarket trading. The full SPY prices are held back 15 minutes. So on the free plan the bot only knows the 6:00–6:30 AM range at **6:45 AM**, and enters ORB trades that broke out earlier at the 6:45–6:50 AM price instead of the signal price. The 11 AM trades are not affected.
- **Paid ($99/month, "Algo Trader Plus"):** real-time prices from all exchanges, the same data the backtest used. ORB entries then match the backtest exactly. To switch, subscribe in Alpaca, then in GitHub add a repository **variable** (Settings → Secrets and variables → Actions → Variables) named `DATA_FEED` with the value `sip`.

## Things to watch during the 30-day test

- **Expiration.** The backtest holds the butterfly and call spread to the 1:00 PM PT close, and most of their profit comes in the final minutes. Alpaca's policy is to start closing near-the-money expiring spreads at about 12:45 PM PT. If that happens, the trade shows up as "closed by Alpaca" in `trades.csv`. This is the most important thing the paper test will show.
- **Assignment.** If a short option finishes in the money, the paper account may be assigned SPY shares. The bot sells them at the next morning's open.
- **Day-trade limits.** If Alpaca still applies the old $25,000 pattern-day-trader rule to accounts under $25,000, some orders may be rejected. The log will say so.

## Running it on a computer instead

```
pip install requests
export APCA_API_KEY_ID=...  APCA_API_SECRET_KEY=...
python master_bot.py            # runs the whole day; start it before 6:00 AM PT
python master_bot.py --dry-run  # live data, logs orders without sending them
python master_bot.py --replay 2026-12-18   # replays a past day on historical prices (no orders)
```
