# 10x Swing (separate paper account)

`swing_bot.py` / "10x Swing bot (paper, its own account)": a few big QQQ and SMH option spreads, up to half the balance each, one at a time, aiming for $10,000 to $100,000 in a year. The rules are at the top of `swing_bot.py`. It shares nothing with KARP but this repository: its own Alpaca paper account, order ids (`sw-...`), workflow and logs (`logs/swing/`). It refuses to trade in an account where it finds anyone else's orders.

Backtest on real option prices, Mar 2024 to Dec 2026: $10,000 fell to $2,265 and stopped. None of 230 one-year runs reached $100,000. This is a long shot being watched on paper, not a proven strategy.

Setup: a second paper account with $10,000 and options Level 3, then the repository secrets `SWING_APCA_API_KEY_ID` and `SWING_APCA_API_SECRET_KEY`. Without them the workflow does nothing. Test: run the workflow by hand while the market is closed; it prints the balance and options level, or says what is wrong. Tests: `python -m pytest tests_swing`.

---

# One paper account, two bots (from Dec 23 2026)

Strategy name: **KARP** (KARL with a 20% limit; Murray, Dec 23 2026). Backtest $10k Mar 7 2024 → median ~$478k by Dec 18 2026 ($298k–$581k), worst drop ~−42 to −46%. (15% version with 1.95: ~$372k, −38%.)

| Bot | File / workflow | Trades | Order ids |
|---|---|---|---|
| SPY Trio | `master_bot.py` / "Master Strategy bot (paper)" | SPY 0DTE options: noise band, new day high, 15-min ORB re-entry, 7.5% of the balance each (1 contract allowed up to 12.5%). Buys at the ask, everything sold by 12:42 PM PT (before Alpaca's 0DTE sell-out). 5% daily loss stop. | `ms...` |
| Night & Day v2 | `night_day_bot.py` / "Night & Day v2 bot" | QQQ day trades (0.83x the balance per unit, held to 3:55 PM ET with no VWAP exit; `ND_VWAP_EXIT`=1 brings the old exit back; sold before the overnight buy, and no overnight hold if that sale fails) and SMH/SOXL overnight holds, a flat 2.55x the balance every uptrend night (`ND_NIGHT_MAX`=2.63 before the 0.97 cushion, `ND_NIGHT_FLAT`): worst night in the 3-year backtest = a 20% loss. Holds are sold in the opening auction, except on red mornings (priced below the buy price at 9:26 ET): then at market at 9:35 ET (`ND_RED_WAIT`=0 turns this off) | `nd-...` |

Both use the same secrets (APCA_API_KEY_ID / APCA_API_SECRET_KEY). Logs: `logs/` (Trio) and `logs/nightday/` (Night & Day). Tests for Night & Day: `python -m pytest tests_nd`.

---

# Master Strategy bot (Alpaca paper trading)

The bot trades the Master Strategy every weekday on an Alpaca **paper** account. It runs on GitHub Actions, so no computer needs to be on.

## What it does each day (Pacific time): 5-Leg Safe (v9, from Dec 22 2026)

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
