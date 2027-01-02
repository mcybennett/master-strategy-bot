# Blend: the bot that trades the paper account (from Dec 31 2026)

`blend_bot.py` + `blend_core.py`, workflow "Blend bot (paper)". Order ids `bl-...`, logs in `logs/blend/`. KARP (below) is switched off.

**Status: promising, not proven.** Every rule was published by others, and the sizes were set on past data only, re-set every six months. But the five ideas were chosen after several rounds of tests on the same years, so only new trading days can prove it.

| Idea | Rule | Most it can use of the balance |
|---|---|---|
| Trend | QQQ closed above its 200-day average: hold TQQQ | 0.46x |
| Dip, 2-day RSI | QQQ or SPY above its 200-day average with 2-day RSI under 5 or 10: hold until it is above its 5-day average | 0.27x |
| Weak close | QQQ or SPY in the bottom 10% or 20% of the day's range at 12:50 PM PT: hold one night | 0.84x |
| Turn of the month | QQQ from the month's last 5 trading days through its first 2 to 3 | 0.39x |
| Day trade | Every half hour, 7:00 AM to 12:30 PM PT: QQQ above its usual range for that time and above VWAP: TQQQ. Below both: SQQQ. Sold when back inside, or at 12:50 PM PT | 0.36x, times up to 4 when QQQ is calm (so at most 0.48x in TQQQ or SQQQ) |

The exact rules and sizes are in `blend_core.py`. All holdings together are scaled down so that a 7% overnight fall in QQQ and SPY costs at most 19% of the balance. A bigger gap would cost more. On early-close days the bot does nothing.

**Backtest** (full-market prices, 2 basis points a trade, margin interest, sizes from earlier data only), $10k on Jul 1 2016 to Dec 30 2026: 32.5% a year, worst drop -36%, worst day -12%, 18 of 21 half-years up. 2022 lost 21% and 2026 made only 5%. Holding QQQ made 19.9% a year with a -35% drop. Without the day trade, which can only be tested from 2016, the rest made 15.5% a year from 2005, with a -53% drop. Most of the profit comes from the leveraged Nasdaq trend.

**Sizes** are for January to June 2027 and are meant to be re-set in July.

**To go back to KARP:** put the `schedule` lines back in `master-bot.yml` and `night-day.yml`, and comment them out in `blend.yml`. Sell the Blend's holdings first: KARP refuses to trade next to other shares.

Tests: `python -m pytest tests_bl`.

---

# Switched off on Dec 31 2026: KARP, two bots on one paper account

Strategy name: **KARP**. From Dec 28 2026 the SPY options are $3 in the money (was $7 to $9), with smaller sizes and two rules that skip trades (Murray, Dec 26 2026). Backtest with corrected option prices, $10k Mar 7 2024 to Dec 24 2026: median ~$481k ($363k–$610k), worst drop ~−41%. The version before it: ~$179k in the same test.

| Bot | File / workflow | Trades | Order ids |
|---|---|---|---|
| SPY Trio | `master_bot.py` / "Master Strategy bot (paper)" | SPY 0DTE options: noise band (6% of the balance), 15-min ORB re-entry (3%), new day high (1.5%), each $3 in the money, 1 contract allowed up to 12.5%. **Last week's zone:** the price band that held 70% of last week's SPY volume; no calls while SPY is below it, no puts while SPY is above it (`ZONE_RULE`=0 turns it off). **Three losses:** after 3 losing option trades in a row in a day, no new ones that day (`LOSS_RUN`=0 turns it off). Buys at the ask, everything sold by 12:42 PM PT (before Alpaca's 0DTE sell-out). 5% daily loss stop. | `ms...` |
| Night & Day v2 | `night_day_bot.py` / "Night & Day v2 bot" | QQQ day trades (0.83x the balance per unit, held to 3:55 PM ET with no VWAP exit; `ND_VWAP_EXIT`=1 brings the old exit back; sold before the overnight buy, and no overnight hold if that sale fails) and SMH/SOXL overnight holds, a flat 2.55x the balance every uptrend night (`ND_NIGHT_MAX`=2.63 before the 0.97 cushion, `ND_NIGHT_FLAT`): worst night in the 3-year backtest = a 20% loss. Holds are sold in the opening auction, except on red mornings (priced below the buy price at 9:26 ET): then at market at 9:35 ET (`ND_RED_WAIT`=0 turns this off) | `nd-...` |

**3:50 candle rules (from Dec 28 2026, in `night_day_bot.py`; Murray, Dec 27 2026).** They read SPY's one-minute candle that starts at 3:50 PM ET (12:50 PM PT). It is strong when its body is at least 70% of its range.

- **Skip:** after a strong up candle, no SMH/SOXL is bought that night. `ND_SKIP_350`=0 turns it off.
- **SPX trade:** after a strong candle up or down, at 12:51 PM PT the bot buys same-day SPXW calls (up) or puts (down) about 10 points in the money, and holds them to the cash settlement at the close. Size: 5% of the day's starting balance, or 1 contract if it costs at most 12.5%; never over 25. The whole premium can be lost. The premium comes out of that night's chip size. Order ids `nd-DATE-spx-0` to `-2`. `ND_SPX_350`=0 turns it off.
- **Data:** the free plan only has the IEX exchange's candle, which differs from the full-market one on some days. Backtest, $10k Mar 7 2024 to Dec 24 2026, median of 400 runs: ~$744k (worst drop -48%) on full-market candles, ~$589k (-51%) on IEX candles, ~$428k (-43%) without the rules. `DATA_FEED`=`sip` uses the full-market candle and real option quotes (needs Alpaca's paid plan; without it, the candle cannot be read and neither rule acts).

The switches are repository variables (Settings → Secrets and variables → Actions → Variables).

**Morning and afternoon runs.** GitHub stops a run after 6 hours, so each bot's day is split in two. The two runs have separate queues: the afternoon run gets its machine about an hour early and waits until the morning run is done (`standby.py`). If the afternoon run is not there yet, the morning Night & Day run carries on for one or two more half-hour checks.

Both use the same secrets (APCA_API_KEY_ID / APCA_API_SECRET_KEY). Logs: `logs/` (Trio) and `logs/nightday/` (Night & Day). Tests: `python -m pytest tests_ms tests_nd tests_wb tests_sb`.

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

## Webull paper version

`webull_bot.py` runs the same rules on Webull's **paper** account. The strategy files are shared, so a rule change reaches both brokers. Prices still come from Alpaca. `webull_broker.py` can only reach Webull's paper address, never a real-money account.

1. On webull.com: avatar → **Developer Console** → **Sandbox (PaperTrade)** → Access Credentials → API Keys. Apply, register an application, generate the key.
2. Add the repository secrets `WEBULL_APP_KEY` and `WEBULL_APP_SECRET`.
3. **Actions → Webull check → Run workflow.** This tests the keys and marks the paper account's value as the $10,000 start. During market hours, tick "test orders" to try one of each order type.
4. The two Webull bots then run on weekdays by themselves. Logs are in `logs/webull/`.

If you reset the Webull paper account, run **Webull check** again: the bots stop until you do.

Differences from Alpaca: chips are sold at the market price seconds after the open (no opening-auction order), and Webull's help page says options expiring the same day can't be opened after 3:40 PM ET, which may block the 3:51 PM SPX trade.

## Share swap check (alerts only)

`swap_check.py` reads new SEC filings every weekday morning and sends a Telegram message when a company opens a split-off share swap (its subsidiary's shares for its own). It has no broker keys and never trades. It also messages you if it cannot read the filings.

It needs one more repository secret, `SEC_CONTACT`: an email address, which the SEC asks every automatic reader to give. Test it with **Actions → Share swap check → Run workflow**.
