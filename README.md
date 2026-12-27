# One paper account, two bots (from Dec 23 2026)

Strategy name: **KARP**. From Dec 28 2026 the SPY options are $3 in the money (was $7 to $9), with smaller sizes and two rules that skip trades (Murray, Dec 26 2026). Backtest with corrected option prices, $10k Mar 7 2024 to Dec 24 2026: median ~$481k ($363k–$610k), worst drop ~−41%. The version before it: ~$179k in the same test.

| Bot | File / workflow | Trades | Order ids |
|---|---|---|---|
| SPY Trio | `master_bot.py` / "Master Strategy bot (paper)" | SPY 0DTE options: noise band (6% of the balance), 15-min ORB re-entry (3%), new day high (1.5%), each $3 in the money, 1 contract allowed up to 12.5%. **Last week's zone:** the price band that held 70% of last week's SPY volume; no calls while SPY is below it, no puts while SPY is above it (`ZONE_RULE`=0 turns it off). **Three losses:** after 3 losing option trades in a row in a day, no new ones that day (`LOSS_RUN`=0 turns it off). Buys at the ask, everything sold by 12:42 PM PT (before Alpaca's 0DTE sell-out). 5% daily loss stop. | `ms...` |
| Night & Day v2 | `night_day_bot.py` / "Night & Day v2 bot" | QQQ day trades (0.83x the balance per unit, held to 3:55 PM ET with no VWAP exit; `ND_VWAP_EXIT`=1 brings the old exit back; sold before the overnight buy, and no overnight hold if that sale fails) and SMH/SOXL overnight holds, a flat 2.55x the balance every uptrend night (`ND_NIGHT_MAX`=2.63 before the 0.97 cushion, `ND_NIGHT_FLAT`): worst night in the 3-year backtest = a 20% loss. Holds are sold in the opening auction, except on red mornings (priced below the buy price at 9:26 ET): then at market at 9:35 ET (`ND_RED_WAIT`=0 turns this off) | `nd-...` |

Both use the same secrets (APCA_API_KEY_ID / APCA_API_SECRET_KEY). Logs: `logs/` (Trio) and `logs/nightday/` (Night & Day). Tests: `python -m pytest tests_ms tests_nd`.

---

# Nasdaq breakout bot (separate, off by default)

`nasdaq_breakout_bot.py` / "Nasdaq breakout bot (paper)" is not part of KARP. It trades QQQ shares, long and short, from 5-minute candles (rules from a YouTube video Murray sent, Dec 26 2026).

- **In:** at a candle close between 6:40 AM and 12:00 PM PT, when the price is above a rising 50-candle average, above the high of the last 8 candles, moving cleanly (efficiency ratio above 0.4 over 20 candles) and outside its usual 14-day range for that time. All mirrored for shorts.
- **Out:** a stop 2 average candle ranges away, resting at Alpaca, or 12:55 PM PT.
- **Size:** 1% of the balance at risk (`NQ_RISK`), never more than 1.94x the balance in shares. The size limit usually applies first.
- **Skips:** half days, and signals seen more than a minute late.
- **Backtest,** 2 cents a share worse fills, 1 in 10 signals missed, median of 400 runs from $10k: 2026 $11,564 (holding QQQ: about $11,080); Mar 7 2024 to Dec 24 2026 $14,784 (holding QQQ: about $15,510). Worst drop about 10%.

**It needs a paper account of its own.** KARP also trades QQQ, and Alpaca keeps one QQQ position per account. The bot stops if it finds other trades in the account. To turn it on: make a new paper account, add its keys as the repository secrets `NQ_APCA_API_KEY_ID` and `NQ_APCA_API_SECRET_KEY`, and add the repository **variable** `NASDAQ_BOT` = `on`. Logs: `logs/nasdaq/`. Tests: `python -m pytest tests_nq`.

---

# Master Strategy bot (Alpaca paper trading)

The bot trades the Master Strategy every weekday on an Alpaca **paper** account. It runs on GitHub Actions, so no computer needs to be on.

## Older version, no longer running: 5-Leg Safe (v9, Dec 22 2026)

The bot trades **XSP** options (mini-SPX, 1/10 the size of SPX, cash-settled). Signals come from SPY's 5-minute chart. Each trade puts 10% of the start-of-day balance into premium, at most 25 contracts.

| Trade | Signal | Option | Exit |
|---|---|---|---|
| Noise band | 7:00–9:30 AM: first 5-min close outside the day's open ± its usual move by that time (14-day average) | $7 in the money | SPY closes back inside the band or across VWAP, else 12:35 PM |
| New day high | 7:35–10:30 AM: first close at a new day high above VWAP (or new low below VWAP) | $9 in the money | SPY closes back across VWAP, else held to the cash-settled close |
| Late-day fade | 12:10 PM: SPY more than 0.3% from yesterday's close | $2 in the money, against the move | Held to the cash-settled close |
| 15-min ORB re-entry | Range 6:30–6:45 AM. Close above/below it, until 9:30 AM | $9 in the money | Close back past the breakout line, else 10:30 AM. Re-enters after a close back inside the range, up to 4 times |
| 30-min ORB re-entry | Range 6:30–7:00 AM. Close above/below it, until 10:30 AM | $9 in the money | Same as above |

**Daily loss stop (5-Leg Safe):** once the trades closed so far today have lost 5% of the start-of-day balance, no new trades open for the rest of the day (open trades keep their normal exits). Set the repo variable `DAILY_STOP` to change it (0 = off).

**Early-close days** (e.g. Christmas Eve, 10 AM PT close): everything is sold at 9:45 AM PT and no new trades open. Market holidays are skipped.

Orders are limit orders at the mid price, stepped up to 3 ticks, then given up (exits fall back to a market order).

Backtest (real XSP-equivalent prices; buys at the first trade after the signal, 5¢ worse fills, $0.57 fees, 25-contract cap, 1 in 10 signals missed): $10k on Mar 7 2024 → median ~$1.07M by Dec 18 2026 over 12 random runs ($951k–$1.23M), ~$19k at end of 2024, worst drop up to −46%. With the 5% daily loss stop: median ~$1.13M ($1.01M–$1.39M), typical worst drop −41%. The 3 Trio legs alone: median ~$419k. Picked from a search, so expect less live. ORB Duo (v6) is still in the code but switched off (`OR_LEGS = {}`).

## Files it writes (in `logs/`, saved to this repository after every run)

- `trades.csv`: one row per finished trade, in the same columns as the P/L dashboard (date, symbol, side, qty, entry_price, exit_price, pnl).
- `fills.csv`: every order, with the mid price when it was sent and the fill. This is the number that decides whether the strategy works live. The backtest assumed 2 cents per contract.
- `bot-YYYY-MM-DD.log`: everything the bot saw and did.

## One-time setup

1. **Alpaca paper keys.** Log in at alpaca.markets, switch to your **Paper** account (top left), and reset its balance to **$10,000**. Then open **API Keys** on the paper dashboard and generate a key. You'll get a Key ID and a Secret Key. Keep them private and never paste them in chat.
2. **Options level.** In the paper account's settings, check that options trading is on at **Level 3** (needed for spreads). Index options (XSP) must be enabled too.
3. **GitHub repository.** This folder becomes a private GitHub repository. Claude can create it for you once GitHub is connected.
4. **Add the keys to GitHub.** In the repository: **Settings → Secrets and variables → Actions → New repository secret**. Add two secrets:
   - `APCA_API_KEY_ID` = your paper Key ID
   - `APCA_API_SECRET_KEY` = your paper Secret Key
5. **Turn on Actions.** Open the **Actions** tab and enable workflows if GitHub asks.
6. **Test it.** Actions → **Master Strategy bot (paper)** → **Run workflow**. Outside market hours it logs "market closed" or "phase already over" and stops. That means the keys work.

From then on it starts by itself every weekday.

## Telegram alerts (optional)

The bot messages you when it opens a trade and when that trade closes, with the profit or loss. Alerts are off until both secrets below exist. If Telegram is slow or down, trading carries on and the log notes the missed alert.

1. In Telegram, open **@BotFather**, send `/newbot`, and follow the prompts. It gives you a token. Keep it private.
2. Open your new bot's chat and tap **Start**. A bot can't message you until you do.
3. Get your numeric chat ID (for example from **@userinfobot**).
4. In **Settings → Secrets and variables → Actions**, add `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID`.
5. **Actions → Telegram test → Run workflow** sends you a test message. It never places a trade.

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
