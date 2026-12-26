#!/usr/bin/env python3
"""
KARP v11 (Dec 28 2026): the SPY Trio with options $3 in the money (noise band 6%, 15-min ORB re-entry 3%,
new day high 1.5% of start-of-day equity; 1 contract allowed up to 12.5%) and two rules that skip trades:
  - last week's zone: the price band holding 70% of last week's SPY volume. No calls while SPY is below
    it, no puts while SPY is above it. A skipped signal still uses up its turn, like in the backtest.
  - three losses in a row: after 3 losing option trades in a row today, no new option trades today.
Backtest and research: the "KARP + Nill rules" test. ZONE_RULE=0 / LOSS_RUN=0 switch the rules off.

Five-leg bot (v8) = Momentum Trio + 15- and 30-minute ORB re-entry legs (RE_LEGS, up to 4 trades
a day each: a close outside the opening range buys $9 ITM, sold on a close back past the line or
after the bar closing 13:30 ET; a new trade needs a close back inside the range first).

Momentum Trio (v7): three XSP 0DTE trades a day, on Alpaca (paper by default). Signals from
SPY 5-minute bars. 10% of start-of-day equity in premium per trade, at most 25 contracts.

  1. Noise band (Zarattini/Aziz/Barbon): sigma[j] = average |close of bar j / day open - 1| over
     the last 14 full days. Bars closing 10:00-12:30 ET: close above open*(1+sigma) buys an XSP
     call $7 in the money, below open*(1-sigma) a put. Sold when a SPY close falls back inside
     max(band, VWAP) (calls) / min(band, VWAP) (puts), otherwise at 15:35 ET.
  2. New day high: bars closing 10:35-13:30 ET, the first close at/above the day's high so far and
     above VWAP buys a call $9 in the money (new low below VWAP: put). Sold when SPY closes back
     across VWAP, otherwise held to cash settlement.
  3. Late-day fade: at the bar closing 15:10 ET, if SPY is more than 0.3% from yesterday's close,
     buy a $2 in-the-money option against the move. Held to cash settlement.

ORB Duo (v6, now off: OR_LEGS empty):

  v6 (active): ranges = high/low of SPY's first 15 minutes (6:30-6:45 AM PT) and first 30 minutes
  (6:30-7:00 AM PT). For each range, the first 5-min close above its high buys an XSP call $7 in the
  money (floor(X)-7), below its low a put (ceil(X)+7), up to the bar closing 9:30 AM PT. 20% of
  start-of-day equity in premium per leg. Sell when a SPY 5-min close goes back past the breakout
  line, otherwise at 12:45 PM PT. The v5 premarket ORB and spreads below are switched off
  (PREMARKET_ORB, SPREADS_ON).

Master Strategy v5 notes (kept for reference):

XSP (mini-SPX, 1/10 of SPX) options are cash-settled, so Alpaca never sells them out
before the close the way it does near-the-money SPY options. Signals still come from
SPY 5-minute bars; XSP prices = SPY x ratio (ratio read from XSP put-call parity).

  1. ORB: range = high/low of the SPY 5-min bars starting 6:00-6:25 AM PT (9:00-9:25 ET).
     First 5-min close above the high (calls) or below the low (puts), from the bars
     starting 6:30-7:55 AM PT. Buy the XSP option $5 in the money: strike floor(X)-5
     for calls, ceil(X)+5 for puts (X = XSP price). Size: 20% of start-of-day equity
     in premium. Exit when a SPY 5-min close crosses back past the middle of the range,
     otherwise sell at 12:45 PM PT (3:45 ET).
  2. 10:05 AM PT iron butterfly: sell XSP call ceil(X) and put floor(X), buy call +5 and
     put -5 (X at the close of the bar ending 1:05 PM ET). Risk 5%. Held to settlement.
  3. 11:00 AM PT call spread: sell XSP call ceil(X), buy +5 (bar ending 2:00 PM ET).
     Risk 5%. Held to settlement.
  Risk = max loss; contracts = floor(start equity x pct / max loss), max 100.
  At 1:00 PM PT the bot records the spreads' result from SPY's close x ratio (Alpaca
  cash-settles them overnight at the official index close).

Run:  python master_bot.py                 # whole day (computer)
      python master_bot.py --phase auto    # GitHub Actions: morning or afternoon by the clock
      python master_bot.py --phase morning # 5:50 AM - 9:30 AM PT  (GitHub Actions job 1)
      python master_bot.py --phase afternoon # 9:30 AM - 12:50 PM PT (job 2)
      python master_bot.py --replay 2026-12-18   # replay a past day on historical prices, no orders
      python master_bot.py --dry-run           # live data, logs what it would do, sends no orders
Env:  APCA_API_KEY_ID, APCA_API_SECRET_KEY  (paper keys)
      ALPACA_LIVE=1 to trade a live account (default paper)
      DATA_FEED=iex|sip (default iex; sip needs Alpaca's paid data plan)
                        sip also switches option quotes to the real OPRA feed
"""
import os, sys, math, json, time, argparse, logging, csv
from datetime import datetime, date, timedelta, timezone
from zoneinfo import ZoneInfo
import requests
from telegram_alerts import Alerts

ET = ZoneInfo("America/New_York")
ROOT = os.environ.get("OPT_ROOT", "SPY")   # v10 (Dec 23 2026): SPY Trio on SPY 0DTE options (was XSP)
PCT = {"orb": 0.20, "fly": 0.05, "cs": 0.05}
# v6 ORB Duo: two opening-range breakouts; each leg = (range bars, share of balance)
OR_LEGS = {}   # v6 ORB Duo legs, off in v7. Were: {"o15": dict(nb=3, pct=0.20), "o30": dict(nb=6, pct=0.20)}
# v7 Momentum Trio
# v10 SPY Trio: noise band + new day high + 15-min ORB re-entry (late fade and 30-min ORB off:
# Alpaca sells SPY 0DTE at ~3:45 ET, which kills the fade; the 30-min ORB was ~flat).
# Shares the account with the Night & Day v2 bot (QQQ/SMH/SOXL shares), so each leg is 5% of the
# start-of-day balance (combined backtest: Night & Day v2 + Trio at 5%, 1 contract allowed up to 10%).
TRIO = {"nb": dict(pct=0.06, itm=3, name="Noise band"),
        "nh": dict(pct=0.015, itm=3, name="New day high")}
NH_EXIT = 74   # SPY: sell the new-day-high leg after the bar closing 15:40 ET, before Alpaca's ~15:45 sell-out
NB_MULT, NB_FIRST, NB_END, NB_EXIT = 1.0, 5, 36, 73   # signal bars 5..35; sell after bar 72 (15:35 ET)
NH_FIRST, NH_END = 12, 48                            # signal bars 12..47
FD_BAR, FD_THR = 67, 0.003                           # bar closing 15:10 ET
# v8: ORB re-entry legs (on top of the Trio). Range = first nb bars. A close outside buys $9 ITM;
# sold on a close back past the breakout line, else after the bar closing 13:30 ET. After an exit,
# a new trade needs a close back inside the range first. Up to 4 trades a day per range.
RE_LEGS = {"r15": dict(nb=3, sig_end=36, pct=0.03, itm=3, name="15-min ORB re-entry")}
RE_MAX, RE_EXIT = 4, 48                              # max trades per range; sell after bar 47
SIG_END = 36          # last signal bar is 35 (closes 12:30 ET = 9:30 AM PT)
SPREADS_ON = False    # v6 trades no spreads
PREMARKET_ORB = False # v6 does not use the premarket range
DAILY_STOP = float(os.environ.get("DAILY_STOP", "0.05"))  # 5-Leg Safe: no new trades once closed trades lose this share of start-of-day equity (0 = off)
ONE_LOT_MAX = float(os.environ.get("ONE_LOT_MAX", "0.125"))  # if 10% buys 0 contracts, still buy 1 when it costs up to this share of start-of-day equity (0 = off)
ZONE_RULE = os.environ.get("ZONE_RULE", "1") == "1"   # no calls below / puts above last week's 70% volume zone
ZONE_BINS, ZONE_SHARE = 100, 0.70
LOSS_RUN = int(os.environ.get("LOSS_RUN", "3"))       # no new trades after this many losing trades in a row today (0 = off)
MAX_QTY = 25
ORB_ITM = 7
FLY_K, CS_K = 42, 53   # bar index whose close triggers entry (13:05 ET and 14:00 ET)
RATIO_FALLBACK = 1.0030   # XSP / SPY if parity quotes are unavailable
WIDTH = 5
ORB_OPT_STOP = None   # v5: no option stop on the ORB
SPREAD_STOP = None    # v5: spreads held to settlement
SLIP = 0.02          # backtest slippage per leg (replay only)
EOD_CLOSE = (15, 42)  # ET, sell anything still open (SPY: before Alpaca's ~15:45 sell-out)
SETTLE_T = (16, 0)    # ET, record expiring spreads
LOGDIR = os.environ.get("BOT_LOG_DIR", "logs")

log = logging.getLogger("bot")

# ---------------------------------------------------------------- helpers
def et_now():
    return datetime.now(ET)

def at(d, hh, mm):
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ET)

def occ(d, cp, k):
    return f"{ROOT}{d:%y%m%d}{cp}{int(round(k*1000)):08d}"

def bar_index(t):
    """index of an RTH bar by its start time (0 = 9:30 ET bar)."""
    return ((t.hour*60 + t.minute) - 570) // 5

# ---------------------------------------------------------------- strategy (pure; shared by live and replay)

def xsp_close(d, close_hm=(16, 0), wait_min=20):
    """Today's official XSP close (SPX / 10) from Yahoo; None if unavailable. Only used to log the
    settlement. Right at 4:00 PM Yahoo still shows the last trade before the bell (Dec 22: 731.23 and
    731.16 vs the official 731.81), so wait until its quote time is at or after the close and two reads
    a minute apart agree, for up to wait_min minutes."""
    last, stop = None, time.time() + wait_min * 60
    while True:
        px = None
        try:
            r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/%5EXSP?range=1d&interval=1d",
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            m = r.json()["chart"]["result"][0]["meta"]
            t = datetime.fromtimestamp(m["regularMarketTime"], ET)
            p = float(m["regularMarketPrice"])
            if t.date() == d and 100 < p < 5000 and (t.hour, t.minute) >= close_hm:
                px = p
        except Exception as e:
            log.warning("XSP close lookup failed: %s", e)
        if px is not None and last is not None and abs(px - last) < 0.005:
            return px
        last = px
        if time.time() > stop:
            log.warning("no settled XSP close after %d min%s", wait_min, "" if px is None else f", using {px:.2f}")
            return px
        time.sleep(60)

def option_trades(orders, d):
    """Today's option trades rebuilt from Alpaca's orders (oldest first), one per entry. Two legs can hold the
    same contract, so every sell goes to its own leg's trade first; sells the bot didn't send (Alpaca's
    expiry liquidation) go to the oldest open trade in that contract.
    Each: dict(leg, group, symbol, qty, left, cost, cash, closed) with closed = order of closing, None if open."""
    me, out, n = f"ms{d:%y%m%d}-", [], 0
    for o in orders:
        q = float(o.get("filled_qty") or 0)
        cid, sym = o.get("client_order_id") or "", o.get("symbol")
        if not q or not sym or o.get("legs"): continue
        amt = q * float(o.get("filled_avg_price") or 0) * 100
        tag = cid.split("-")[1] if cid.startswith(me) else ""
        if o.get("side") == "buy":
            if not tag.endswith("in"): continue
            g = cid.rsplit("-", 1)[0]
            t = next((t for t in out if t["group"] == g), None)
            if t is None:
                t = dict(leg=tag[:-2], group=g, symbol=sym, qty=0.0, left=0.0, cost=0.0, cash=0.0, closed=None)
                out.append(t)
            t["qty"] += q; t["left"] += q; t["cost"] += amt
        else:
            leg = tag[:-3] if tag.endswith("out") else None
            for t in sorted((t for t in out if t["symbol"] == sym and t["left"] > 1e-9), key=lambda t: t["leg"] != leg):
                m = min(q, t["left"])
                if m <= 1e-9: break
                t["left"] -= m; t["cash"] += amt * m / float(o["filled_qty"]); q -= m
                if t["left"] < 1e-9: n += 1; t["closed"] = n
    return out

def closed_pnls(orders, d):
    """P/L (before fees) of today's closed option trades, in the order they closed."""
    return [round(t["cash"] - t["cost"], 2) for t in sorted((t for t in option_trades(orders, d) if t["closed"]), key=lambda t: t["closed"])]

def alpaca_realized(orders, pos, d):
    """Closed-trade P/L today (before fees) from the bot's own filled orders. None if they can't be read."""
    try:
        return round(sum(closed_pnls(orders, d)), 2)
    except Exception as e:
        log.warning("could not work out today's P/L from Alpaca orders: %s", e)
        return None

def loss_run_hit(pnls, n):
    """True once n closed trades in a row lost money (a flat trade loses its fees, so it counts)."""
    return n > 0 and any(all(p <= 0 for p in pnls[i:i + n]) for i in range(len(pnls) - n + 1))

def value_zone(bars):
    """(low, high) of the price band around the busiest price that holds ZONE_SHARE of the volume.
    bars: (high, low, volume). Each bar's volume is spread evenly over the ZONE_BINS price steps it touched."""
    lo, hi = min(b[1] for b in bars), max(b[0] for b in bars)
    if hi <= lo: return None
    st = (hi - lo) / ZONE_BINS; v = [0.0] * ZONE_BINS
    cell = lambda p: min(max(int((p - lo) / st), 0), ZONE_BINS - 1)
    for h, l, q in bars:
        a, b = cell(l), cell(h)
        for x in range(a, b + 1): v[x] += q / (b - a + 1)
    i = j = v.index(max(v)); t, need = v[i], ZONE_SHARE * sum(v)
    while t < need and (i > 0 or j < ZONE_BINS - 1):
        up = v[j + 1] if j < ZONE_BINS - 1 else -1
        dn = v[i - 1] if i > 0 else -1
        if up >= dn: j += 1; t += up
        else: i -= 1; t += dn
    return lo + i * st, lo + (j + 1) * st

def zone_blocks(zone, up, S):
    """A call while SPY is below last week's zone, or a put while it is above it."""
    return bool(zone) and (S < zone[0] if up else S > zone[1])

def settled_today(d):
    """Option symbols already written to the trade log as settled today."""
    try:
        with open(os.path.join(LOGDIR, "trades.csv")) as f:
            return {r["symbol"].split(" ")[0] for r in csv.DictReader(f)
                    if r["date"] == str(d) and "settled" in r["symbol"]}
    except Exception:
        return set()

class Day:
    """Holds today's bars and works out the signals exactly as the backtest does."""
    def __init__(self, d):
        self.d = d
        self.pre = []   # bars starting 9:00-9:25 ET
        self.rth = {}   # index -> bar (dict t,o,h,l,c)
        self.range_ready = True

    def load(self, bars):
        self.pre = [b for b in bars if 540 <= b["t"].hour*60+b["t"].minute < 570]
        self.rth = {bar_index(b["t"]): b for b in bars if 570 <= b["t"].hour*60+b["t"].minute < 960}

    def range(self):
        if not self.pre or not self.range_ready: return None
        return max(b["h"] for b in self.pre), min(b["l"] for b in self.pre)

    def orb_signal(self):
        """(k, up, S) for the first close outside the range in bars 0..17, or None."""
        r = self.range()
        if not r: return None
        hi, lo = r
        last = max(self.rth) if self.rth else -1
        for k in range(18):
            b = self.rth.get(k)
            if b is None:
                if k < last: continue      # no trades in that 5 minutes (thin feed): skip it
                return None                # not complete yet
            if b["c"] > hi: return (k, True, b["c"])
            if b["c"] < lo: return (k, False, b["c"])
        return ("none",)

def or_range(day, nb):
    bs = [day.rth.get(k) for k in range(nb)]
    if any(b is None for b in bs): return None
    return max(b["h"] for b in bs), min(b["l"] for b in bs)

def or_signal(day, nb):
    """(k, up, S, line) for the first close outside the first-nb-bars range in bars nb..SIG_END-1."""
    r = or_range(day, nb)
    if not r: return None
    hi, lo = r
    last = max(day.rth) if day.rth else -1
    for k in range(nb, SIG_END):
        b = day.rth.get(k)
        if b is None:
            if k < last: continue
            return None
        if b["c"] > hi: return (k, True, b["c"], hi)
        if b["c"] < lo: return (k, False, b["c"], lo)
    return ("none",)

# -- v7 Momentum Trio (pure)
def vwap(day, k):
    num = den = 0.0
    for j in range(k + 1):
        b = day.rth.get(j)
        if b is None: continue
        v = b.get("v") or 0
        num += (b["h"] + b["l"] + b["c"]) / 3 * v; den += v
    return num / den if den else day.rth[k]["c"]

def noise_sigma(hist):
    """hist: list of past full days (oldest first), each a list of 78 (open, close) pairs by bar.
    Returns sigma per bar index from the last 14 days, or None."""
    h = hist[-14:]
    if len(h) < 14: return None
    return [sum(abs(day[j][1] / day[0][0] - 1) for day in h) / 14 for j in range(78)]

def _first_missing(day, j):
    """None if bar j is present; 'skip' if it is missing but later bars exist; 'wait' if not yet complete."""
    if j in day.rth: return None
    last = max(day.rth) if day.rth else -1
    return "skip" if j < last else "wait"

def nb_band(day, sig, j):
    o = day.rth[0]["o"]
    return o * (1 + NB_MULT * sig[j]), o * (1 - NB_MULT * sig[j])

def nb_signal(day, sig):
    if sig is None or 0 not in day.rth: return None
    for j in range(NB_FIRST, NB_END):
        m = _first_missing(day, j)
        if m == "skip": continue
        if m == "wait": return None
        u, l = nb_band(day, sig, j); c = day.rth[j]["c"]
        if c > u: return (j, True, c)
        if c < l: return (j, False, c)
    return ("none",)

def nb_stop(day, sig, j, up):
    u, l = nb_band(day, sig, j); c = day.rth[j]["c"]; vw = vwap(day, j)
    return c < max(u, vw) if up else c > min(l, vw)

def nh_signal(day):
    for j in range(NH_FIRST, NH_END):
        m = _first_missing(day, j)
        if m == "skip": continue
        if m == "wait": return None
        prev = [day.rth[k] for k in range(j) if k in day.rth]
        if not prev: continue
        hi = max(b["h"] for b in prev); lo = min(b["l"] for b in prev)
        c = day.rth[j]["c"]; vw = vwap(day, j)
        if c >= hi and c > vw: return (j, True, c)
        if c <= lo and c < vw: return (j, False, c)
    return ("none",)

def nh_stop(day, j, up):
    c = day.rth[j]["c"]; vw = vwap(day, j)
    return (c - vw) * (1 if up else -1) < 0

def fd_signal(day, prev_close):
    if prev_close is None: return ("none",)
    b = day.rth.get(FD_BAR)
    if b is None: return None
    m = b["c"] / prev_close - 1
    if abs(m) < FD_THR: return ("none",)
    return (FD_BAR, m < 0, b["c"])

def re_side(day, nb, j):
    """+1 close above the first-nb-bars range, -1 below, 0 inside, None if range/bar unknown."""
    r = or_range(day, nb); b = day.rth.get(j)
    if not r or b is None: return None
    hi, lo = r
    return 1 if b["c"] > hi else (-1 if b["c"] < lo else 0)

def re_replay(day, cfg, upto):
    """The ORB re-entry leg walked through bars up to `upto` with every signal taken, as in the backtest:
    (signals so far, armed, the trade it would be in now as dict(up, k) or None)."""
    r = or_range(day, cfg["nb"]); n, armed, cur = 0, True, None
    if not r: return n, armed, cur
    for j in range(cfg["nb"], upto + 1):
        if j not in day.rth: continue
        if cur:
            if j >= RE_EXIT - 1 or (day.rth[j]["c"] - (r[0] if cur["up"] else r[1])) * (1 if cur["up"] else -1) < 0: cur = None
            armed = False
        elif j < cfg["sig_end"] and n < RE_MAX:
            sd = re_side(day, cfg["nb"], j)
            if sd == 0: armed = True
            elif armed: armed = False; n += 1; cur = dict(up=sd > 0, k=j)
    return n, armed, cur

def trio_strike(up, X, itm):
    return (math.floor(X) - itm, "C") if up else (math.ceil(X) + itm, "P")

def orb_strike(up, X):
    return (math.floor(X) - ORB_ITM, "C") if up else (math.ceil(X) + ORB_ITM, "P")

def tick(px, up):
    """XSP options trade in $0.05 steps at $3 and above, $0.01 below."""
    if px is None: return None
    if ROOT == "SPY" or px < 3: return round(px, 2)   # SPY options trade in pennies at every price
    f = math.ceil if up else math.floor
    return round(f(round(px / 0.05, 6)) * 0.05, 2)

def spread_legs(kind, S):
    """list of (cp, strike, side) with side -1 = sell, +1 = buy."""
    c, p = math.ceil(S), math.floor(S)
    if kind == "fly":
        legs = [("C", c, -1), ("P", p, -1), ("C", c + WIDTH, 1), ("P", p - WIDTH, 1)]
    else:
        legs = [("C", c, -1), ("C", c + WIDTH, 1)]
    return legs

def contracts(equity, pct, maxloss_per_contract):
    if maxloss_per_contract <= 0: return 0
    return min(MAX_QTY, int(equity * pct // maxloss_per_contract))

# ---------------------------------------------------------------- Alpaca
class Alpaca:
    def __init__(self, dry=False):
        self.kid = os.environ.get("APCA_API_KEY_ID", "")
        self.sec = os.environ.get("APCA_API_SECRET_KEY", "")
        live = os.environ.get("ALPACA_LIVE") == "1"
        self.base = "https://api.alpaca.markets" if live else "https://paper-api.alpaca.markets"
        self.data = "https://data.alpaca.markets"
        self.feed = os.environ.get("DATA_FEED", "iex")
        self.dry = dry
        self.s = requests.Session()
        h = {"APCA-API-SECRET-KEY": self.sec}
        if self.kid: h["APCA-API-KEY-ID"] = self.kid
        self.s.headers.update(h)

    def _req(self, method, url, **kw):
        for i in range(4):
            try:
                r = self.s.request(method, url, timeout=20, **kw)
                if r.status_code == 429 or r.status_code >= 500:
                    time.sleep(2 + 2*i); continue
                return r
            except requests.RequestException as e:
                log.warning("network error %s, retrying", e); time.sleep(2 + 2*i)
        raise RuntimeError(f"{method} {url} failed")

    def get(self, path, base=None, **params):
        r = self._req("GET", (base or self.base) + path, params=params)
        if r.status_code >= 400: raise RuntimeError(f"GET {path}: {r.status_code} {r.text[:300]}")
        return r.json()

    # account / clock
    def account(self): return self.get("/v2/account")
    def clock(self): return self.get("/v2/clock")
    def is_trading_day(self, d):
        cal = self.get("/v2/calendar", start=d.isoformat(), end=d.isoformat())
        return bool(cal) and cal[0]["date"] == d.isoformat()
    def close_hm(self, d):
        """Market close (ET) from Alpaca's calendar: (16, 0) normally, (13, 0) on early-close days."""
        try:
            cal = self.get("/v2/calendar", start=d.isoformat(), end=d.isoformat())
            h, m = cal[0]["close"].split(":")[:2]
            return int(h), int(m)
        except Exception as e:
            log.warning("calendar close time unknown (%s), assuming 4:00 PM ET", e)
            return 16, 0

    # data
    def _bars(self, d, feed, end=None):
        start = at(d, 9, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        p = dict(timeframe="5Min", start=start, feed=feed, adjustment="raw", limit=1000)
        if end: p["end"] = end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        js = self.get("/v2/stocks/SPY/bars", base=self.data, **p)
        return {datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET):
                dict(o=b["o"], h=b["h"], l=b["l"], c=b["c"], v=b.get("v", 0)) for b in js.get("bars") or []}

    def bars_today(self, d):
        """Completed 5-min SPY bars from 9:00 ET. With the paid data plan (DATA_FEED=sip) these
        are the same consolidated bars the backtest used. On the free plan the consolidated
        feed is held back 15 minutes, so bars older than that come from it and newer ones
        from IEX (IEX has almost no premarket trades, so the premarket range is only known
        from 9:45 ET on the free plan)."""
        now = et_now()
        if self.feed == "sip":
            m = self._bars(d, "sip")
        else:
            m = {}
            if now - timedelta(minutes=16) > at(d, 9, 0):
                m.update(self._bars(d, "sip", end=now - timedelta(minutes=16)))
            sip_last = max(m) if m else None
            for t, b in self._bars(d, "iex").items():
                if sip_last is None or t > sip_last: m[t] = b
            self.sip_until = (sip_last + timedelta(minutes=5)) if sip_last else at(d, 9, 0)
        out = [dict(t=t, **b) for t, b in sorted(m.items()) if t + timedelta(minutes=5) <= now]
        return out

    def history(self, d, days=30):
        """Full regular-session days before d (oldest first): ({date: [(open, close) x 78]}, prev_close)."""
        start = at(d - timedelta(days=days), 9, 30).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        end = at(d, 0, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        out, token = [], None
        while True:
            p = dict(timeframe="5Min", start=start, end=end, feed="sip", adjustment="raw", limit=10000)
            if token: p["page_token"] = token
            js = self.get("/v2/stocks/SPY/bars", base=self.data, **p)
            out += js.get("bars") or []
            token = js.get("next_page_token")
            if not token: break
        byday = {}
        for b in out:
            t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
            k = bar_index(t)
            if 0 <= k < 78: byday.setdefault(t.date(), {})[k] = (b["o"], b["c"])
        full = [[m[k] for k in range(78)] for dd, m in sorted(byday.items()) if len(m) == 78]
        last_day = max(byday) if byday else None
        prev_close = byday[last_day][max(byday[last_day])][1] if last_day else None
        return full, prev_close

    def last_week_bars(self, d):
        """(high, low, volume) of every regular-hours 5-min SPY bar in the last trading week before d's week."""
        mon = d - timedelta(days=d.weekday())
        z = lambda x: x.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        weeks, token = {}, None
        while True:
            p = dict(timeframe="5Min", start=z(at(mon - timedelta(days=14), 9, 30)), end=z(at(mon, 0, 0)), feed="sip",
                     adjustment="raw", limit=10000)
            if token: p["page_token"] = token
            js = self.get("/v2/stocks/SPY/bars", base=self.data, **p)
            for b in js.get("bars") or []:
                t = datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET)
                if 0 <= bar_index(t) < 78:
                    weeks.setdefault(t.date() - timedelta(days=t.weekday()), []).append((b["h"], b["l"], b.get("v", 0)))
            token = js.get("next_page_token")
            if not token: break
        return weeks[max(weeks)] if weeks else []

    def quotes(self, symbols):
        js = self.get("/v1beta1/options/quotes/latest", base=self.data,
                      symbols=",".join(symbols), feed="opra" if self.feed == "sip" else "indicative")
        q = {}
        for s, v in (js.get("quotes") or {}).items():
            bp, ap = v.get("bp") or 0, v.get("ap") or 0
            if ap > 0 and bp >= 0:
                q[s] = dict(bid=bp, ask=ap, mid=round((bp + ap) / 2, 2))
        return q

    # orders
    def submit(self, body):
        if self.dry:
            log.info("DRY RUN order: %s", json.dumps(body)); return {"id": "dry", "status": "filled", "dry": True}
        r = self._req("POST", self.base + "/v2/orders", json=body)
        if r.status_code >= 400:
            log.error("order rejected %s: %s", r.status_code, r.text[:400]); return None
        return r.json()

    def order(self, oid): return self.get(f"/v2/orders/{oid}")
    def cancel(self, oid):
        if self.dry: return
        self._req("DELETE", self.base + f"/v2/orders/{oid}")
    def orders_today(self, d):
        after = at(d, 0, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        return self.get("/v2/orders", status="all", after=after, limit=500, nested="true", direction="asc")
    def positions(self):
        return {p["symbol"]: p for p in self.get("/v2/positions")}

    def work_order(self, make_body, prices, wait=20):
        """Try each limit price in turn (wait seconds each). Returns (filled_qty, avg_price)."""
        filled, cost = 0, 0.0
        target = None
        for i, px in enumerate(prices):
            body = make_body(px, None if target is None else target - filled)
            body["client_order_id"] = body["client_order_id"][:40] + f"-{i}"
            if target is None: target = int(body["qty"])
            if self.dry:
                log.info("DRY RUN order: %s", json.dumps(body))
                return target, (px if px is not None else 0.0)
            o = self.submit(body)
            if not o: return filled, (cost / filled if filled else None)
            oid = o["id"]
            t_end = time.time() + wait
            while time.time() < t_end:
                time.sleep(2)
                o = self.order(oid)
                if o["status"] in ("filled", "canceled", "rejected", "expired"): break
            if o["status"] != "filled":
                self.cancel(oid); time.sleep(1); o = self.order(oid)
            q = int(float(o.get("filled_qty") or 0))
            if q:
                filled += q; cost += q * float(o.get("filled_avg_price") or px)
            if filled >= target: break
        return filled, (cost / filled if filled else None)

# ---------------------------------------------------------------- live bot
class Bot:
    def __init__(self, api, d):
        self.api, self.d = api, d
        self.day = Day(d)
        os.makedirs(LOGDIR, exist_ok=True)
        self.state_file = os.path.join(LOGDIR, f"state-{d}.json")
        self.st = {"orb": None, "fly": None, "cs": None, "orb_done": False, "fly_done": False, "cs_done": False,
                   "ratio": None, "o15": None, "o30": None, "o15_done": False, "o30_done": False}
        self.equity = None
        self.cut = None
        self.alerts = Alerts(enabled=not getattr(api, "dry", False))
        log.info("Telegram alerts: %s", "on" if self.alerts.on else "off")

    # -- XSP price from SPY: ratio from put-call parity on XSP quotes (call - put + strike)
    def ratio(self, spy):
        if ROOT == "SPY": return 1.0
        base = self.st.get("ratio") or RATIO_FALLBACK
        k0 = round(spy * base)
        syms = []
        for k in range(k0 - 2, k0 + 3):
            syms += [occ(self.d, "C", k), occ(self.d, "P", k)]
        try:
            q = self.api.quotes(syms)
        except Exception as e:
            log.warning("ratio quotes failed: %s", e); q = {}
        best = None
        for k in range(k0 - 2, k0 + 3):
            c, p = q.get(occ(self.d, "C", k)), q.get(occ(self.d, "P", k))
            if not c or not p: continue
            if best is None or abs(c["mid"] - p["mid"]) < best[0]:
                best = (abs(c["mid"] - p["mid"]), (k + c["mid"] - p["mid"]) / spy)
        if best and 0.99 < best[1] < 1.02:
            self.st["ratio"] = best[1]
        elif not q:
            log.warning("NO XSP QUOTES from Alpaca's data feed; using ratio %.5f", base)
        return self.st.get("ratio") or base

    # -- persistence: local file plus a rebuild from Alpaca orders (for GitHub Actions)
    def save(self):
        json.dump(self.st, open(self.state_file, "w"), indent=1, default=str)

    def restore(self):
        if os.path.exists(self.state_file):
            self.st.update(json.load(open(self.state_file))); log.info("state restored from file")
            return
        pos = self.api.positions()
        orders = self.api.orders_today(self.d)
        tries = {}
        for o in orders:
            cid = o.get("client_order_id", "")
            if not cid.startswith(f"ms{self.d:%y%m%d}-"): continue
            g = cid.rsplit("-", 1)[0]; t = tries.setdefault(g, [cid.split("-")[1], 0, True])
            t[1] += float(o.get("filled_qty") or 0)
            t[2] = t[2] and o.get("status") in ("filled", "canceled", "expired", "rejected")
        for tag, fq, final in tries.values():
            if tag.endswith("in") and not fq and final:
                leg = tag[:-2]
                if leg in TRIO: self.st[leg + "_done"] = True
                if leg in TRIO: log.info("%s: an earlier run's entry got no fill, done for today", leg)
        trades = option_trades(orders, self.d)
        for o in orders:
            cid = o.get("client_order_id", "")
            if not cid.startswith(f"ms{self.d:%y%m%d}-"): continue
            tag = cid.split("-")[1]
            q = int(float(o.get("filled_qty") or 0))
            if not q: continue
            if tag == "orbin":
                self.st["orb_done"] = True
                sym = o["symbol"]
                if sym in pos:
                    self.st["orb"] = dict(symbol=sym, qty=int(float(pos[sym]["qty"])),
                                          fill=float(o.get("filled_avg_price") or pos[sym]["avg_entry_price"]), open=True,
                                          up=sym[9] == "C")
            elif tag in ("flyin", "csin"):
                kind = tag[:-2]; self.st[kind + "_done"] = True
                legs = [(l["symbol"][9], int(l["symbol"][10:]) / 1000, -1 if l["side"] == "sell" else 1)
                        for l in o.get("legs") or []]
                credit = -float(o.get("filled_avg_price") or 0)
                still = all(l["symbol"] in pos for l in o.get("legs") or [])
                self.st[kind] = dict(legs=legs, qty=q, credit=abs(credit), open=still)
            elif tag in ("orbout",) and self.st["orb"]:
                self.st["orb"]["open"] = False
            elif tag.endswith("in") and tag[:-2] in OR_LEGS:
                leg = tag[:-2]; self.st[leg + "_done"] = True
                sym = o["symbol"]
                if sym in pos:
                    self.st[leg] = dict(symbol=sym, qty=int(float(pos[sym]["qty"])),
                                        fill=float(o.get("filled_avg_price") or pos[sym]["avg_entry_price"]), open=True,
                                        up=sym[9] == "C", line=None)
            elif tag.endswith("out") and tag[:-3] in OR_LEGS and self.st.get(tag[:-3]):
                self.st[tag[:-3]]["open"] = False
        # SPY legs: each leg's own fills, because two legs can hold the same contract in one Alpaca position
        for t in trades:
            leg, sym = t["leg"], t["symbol"]
            if leg not in TRIO and leg not in RE_LEGS: continue
            if leg in TRIO: self.st[leg + "_done"] = True
            left = int(round(t["left"]))
            self.st[leg] = dict(symbol=sym, qty=left or int(round(t["qty"])), fill=t["cost"] / t["qty"] / 100,
                                open=left > 0 and sym in pos, up=sym[9] == "C", k=-1, strike=int(sym[-8:]) / 1000)
        self.st["closed"] = closed_pnls(orders, self.d)
        self.st["rebuilt"] = True
        # daily loss stop: today's closed-trade P/L. Worked out from Alpaca's own fills, because the
        # trade log in this checkout can be older than the morning run's (a queued run checks out the
        # commit from when it was triggered). The log is only a fallback, and the lower of the two wins.
        al = alpaca_realized(orders, pos, self.d)
        logged = None
        try:
            with open(os.path.join(LOGDIR, "trades.csv")) as f:
                logged = sum(float(r["pnl"]) for r in csv.DictReader(f)
                             if r["date"] == str(self.d) and "settled" not in r["symbol"])
        except Exception:
            pass
        vals = [v for v in (al, logged) if v is not None]
        self.st["realized"] = min(vals) if vals else 0.0
        log.info("closed trades today: %.2f from Alpaca fills, %s from the trade log",
                 al if al is not None else float("nan"), "none" if logged is None else f"{logged:.2f}")
        # a run that starts after the close must not settle legs another run already settled
        self.st["already_settled"] = sorted(settled_today(self.d))
        log.info("state rebuilt from Alpaca orders: %s", self.st)

    # -- Telegram alerts (queued; must never raise into the trading code)
    def alert(self, make_text):
        try:
            acct = "paper" if "paper" in getattr(self.api, "base", "paper") else "LIVE"
            now = datetime.now(ZoneInfo("America/Los_Angeles"))
            self.alerts.send(f"{make_text()}\n{now:%-I:%M %p} PT, {acct} account")
        except Exception as e:
            log.warning("Telegram alert skipped (%s)", type(e).__name__)

    def entry_text(self, trade, action, qty, fill):
        leg, _, sym = trade.partition(" ")
        if action != "buy":
            return f"🔵 OPENED {qty} x {trade}\nCredit ${fill:.2f} each"
        cfg = TRIO.get(leg) or RE_LEGS.get(leg) or {}
        what = f"{ROOT} {int(sym[-8:]) / 1000:g} {'call' if sym[-9] == 'C' else 'put'}"
        return f"🔵 BOUGHT {qty} x {what}\n{cfg.get('name', leg)}\nPaid ${fill:.2f} each (${fill * 100 * qty:,.0f} total)"

    def exit_text(self, symbol, qty, entry, exit_, pnl):
        name = symbol
        if len(symbol) > 18 and symbol[9] in "CP" and symbol[10:18].isdigit():   # option code -> plain strike
            name = f"{symbol[:3]} {int(symbol[10:18]) / 1000:g} " + symbol[18:].replace(symbol[:3] + " ", "", 1).strip()
        return (f"{'🟢' if pnl >= 0 else '🔴'} CLOSED {qty} x {name}\n${entry:.2f} → ${exit_:.2f}\n"
                f"P/L {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} before fees")

    # -- trade log in the dashboard's format
    def record(self, symbol, side, qty, entry, exit_, pnl):
        fn = os.path.join(LOGDIR, "trades.csv")
        new = not os.path.exists(fn)
        with open(fn, "a", newline="") as f:
            w = csv.writer(f)
            if new: w.writerow(["date", "symbol", "side", "qty", "entry_price", "exit_price", "pnl"])
            w.writerow([self.d, symbol, side, qty, round(entry, 2), round(exit_, 2), round(pnl, 2)])
        self.st["realized"] = self.st.get("realized", 0.0) + pnl
        self.st.setdefault("closed", []).append(round(pnl, 2))
        log.info("TRADE %s %s x%d entry %.2f exit %.2f P/L $%.2f", symbol, side, qty, entry, exit_, pnl)
        self.alert(lambda: self.exit_text(symbol, qty, entry, exit_, pnl))

    def fill_log(self, trade, action, qty, mid, fill):
        fn = os.path.join(LOGDIR, "fills.csv")
        new = not os.path.exists(fn)
        with open(fn, "a", newline="") as f:
            w = csv.writer(f)
            if new: w.writerow(["time_et", "trade", "action", "qty", "mid_at_order", "fill", "worse_than_mid"])
            worse = None if mid is None or fill is None else round((fill - mid) if action in ("buy", "close") else (mid - fill), 3)
            w.writerow([et_now().strftime("%Y-%m-%d %H:%M:%S"), trade, action, qty, mid, None if fill is None else round(fill, 3), worse])
        if action in ("buy", "open (credit)"):   # closes are announced by record(), with the P/L
            self.alert(lambda: self.entry_text(trade, action, qty, fill))

    # -- ORB
    def orb_entry(self, sig):
        k, up, S = sig
        X = S * self.ratio(S)
        K, cp = orb_strike(up, X)
        sym = occ(self.d, cp, K)
        q = self.api.quotes([sym]).get(sym)
        if not q or q["mid"] < 0.05:
            log.info("ORB: no usable quote for %s (XSP ~%.2f), skipping", sym, X); self.st["orb_done"] = True; return
        qty = contracts(self.equity, PCT["orb"], q["mid"] * 100)
        if qty < 1:
            log.info("ORB: account too small for 1 contract at %.2f", q["mid"]); self.st["orb_done"] = True; return
        log.info("ORB signal: bar %d close %.2f %s range, buying %d x %s (mid %.2f)", k, S, "above" if up else "below", qty, sym, q["mid"])
        cid = f"ms{self.d:%y%m%d}-orbin-{int(time.time())}"
        def body(px, rem):
            return dict(symbol=sym, qty=str(rem or qty), side="buy", type="limit", time_in_force="day",
                        limit_price=f"{px:.2f}", client_order_id=cid)
        step = 0.05 if q["mid"] >= 3 else 0.01
        prices = [tick(q["mid"] + i * step, True) for i in range(4)]
        filled, avg = self.api.work_order(body, prices)
        self.st["orb_done"] = True
        if filled:
            self.st["orb"] = dict(symbol=sym, qty=filled, fill=avg, open=True, up=up)
            self.fill_log("orb " + sym, "buy", filled, q["mid"], avg)
            log.info("ORB filled %d @ %.2f", filled, avg)
        else:
            log.info("ORB: no fill, skipped for today")
        self.save()

    def orb_exit(self, why):
        o = self.st["orb"]; sym = o["symbol"]
        q = self.api.quotes([sym]).get(sym) or dict(bid=0, mid=0)
        log.info("ORB exit (%s): selling %d x %s, bid %.2f mid %.2f", why, o["qty"], sym, q["bid"], q["mid"])
        cid = f"ms{self.d:%y%m%d}-orbout-{int(time.time())}"
        def body(px, rem):
            b = dict(symbol=sym, qty=str(rem or o["qty"]), side="sell", time_in_force="day",
                     client_order_id=cid)
            if px is None: b["type"] = "market"
            else: b.update(type="limit", limit_price=f"{max(px, 0.01):.2f}")
            return b
        m = q["mid"]
        step = 0.05 if m >= 3 else 0.01
        filled, avg = self.api.work_order(body, [tick(m, False), tick(m - step, False), tick(m - 2 * step, False), None] if m > 0 else [None], wait=12)
        if filled:
            o["open"] = False
            self.fill_log("orb " + sym, "sell", filled, m if m > 0 else None, avg)
            self.record(sym + f" (ORB {'call' if o['up'] else 'put'})", "buy", filled, o["fill"], avg, (avg - o["fill"]) * 100 * filled)
        self.save()

    def orb_manage(self):
        o = self.st["orb"]
        if not o or not o.get("open"): return
        r = self.day.range()
        if not r: return
        hi, lo = r; mid = (hi + lo) / 2
        sg = 1 if o["up"] else -1
        # any completed bar after entry closing back past the middle
        last = max(self.day.rth) if self.day.rth else -1
        b = self.day.rth.get(last)
        if b and (b["c"] - mid) * sg < 0:
            return self.orb_exit(f"SPY closed {b['c']:.2f} back past range middle {mid:.2f}")
        if ORB_OPT_STOP is None: return
        q = self.api.quotes([o["symbol"]]).get(o["symbol"])
        if q and q["mid"] <= o["fill"] * (1 - ORB_OPT_STOP):
            return self.orb_exit(f"option mid {q['mid']:.2f} is down 30% from {o['fill']:.2f}")

    # -- v6 opening-range legs
    def leg_entry(self, leg, sig):
        k, up, S, line = sig
        X = S * self.ratio(S)
        K, cp = orb_strike(up, X)
        sym = occ(self.d, cp, K)
        self.st[leg + "_done"] = True
        held = [self.st[l]["symbol"] for l in OR_LEGS if self.st.get(l) and self.st[l].get("open")]
        q = self.api.quotes([sym]).get(sym)
        if not q or q["mid"] < 0.05:
            log.info("%s: no usable quote for %s (" + ROOT + " ~%.2f), skipping", leg, sym, X); self.save(); return
        qty = contracts(self.equity, OR_LEGS[leg]["pct"], q["mid"] * 100)
        if qty < 1:
            log.info("%s: account too small for 1 contract at %.2f", leg, q["mid"]); self.save(); return
        log.info("%s signal: bar %d close %.2f %s %.2f, buying %d x %s (mid %.2f)%s", leg, k, S, "above" if up else "below",
                 line, qty, sym, q["mid"], " (same option as the other leg)" if sym in held else "")
        cid = f"ms{self.d:%y%m%d}-{leg}in-{int(time.time())}"
        def body(px, rem):
            return dict(symbol=sym, qty=str(rem or qty), side="buy", type="limit", time_in_force="day",
                        limit_price=f"{px:.2f}", client_order_id=cid)
        step = 0.05 if q["mid"] >= 3 else 0.01
        filled, avg = self.api.work_order(body, [tick(q["mid"] + i * step, True) for i in range(4)])
        if filled:
            self.st[leg] = dict(symbol=sym, qty=filled, fill=avg, open=True, up=up, line=line)
            self.fill_log(leg + " " + sym, "buy", filled, q["mid"], avg)
            log.info("%s filled %d @ %.2f", leg, filled, avg)
        else:
            log.info("%s: no fill, skipped for today", leg)
        self.save()

    def leg_exit(self, leg, why):
        o = self.st[leg]; sym = o["symbol"]
        q = None
        for i in range(3):   # a missing quote is usually momentary: retry before falling back to market
            q = self.api.quotes([sym]).get(sym)
            if q: break
            time.sleep(10)
        q = q or dict(bid=0, mid=0)
        log.info("%s exit (%s): selling %d x %s, bid %.2f mid %.2f", leg, why, o["qty"], sym, q["bid"], q["mid"])
        cid = f"ms{self.d:%y%m%d}-{leg}out-{int(time.time())}"
        def body(px, rem):
            b = dict(symbol=sym, qty=str(rem or o["qty"]), side="sell", time_in_force="day", client_order_id=cid)
            if px is None: b["type"] = "market"
            else: b.update(type="limit", limit_price=f"{max(px, 0.01):.2f}")
            return b
        m = q["mid"]; step = 0.05 if m >= 3 else 0.01
        if ROOT == "SPY" and q.get("bid"):
            filled, avg = self.api.work_order(body, [round(q["bid"], 2), round(max(q["bid"] - 0.03, 0.01), 2), None], wait=6)
        else:
            filled, avg = self.api.work_order(body, [tick(m, False), tick(m - step, False), tick(m - 2 * step, False), None] if m > 0 else [None], wait=12)
        if filled:
            o["open"] = False
            self.fill_log(leg + " " + sym, "sell", filled, m if m > 0 else None, avg)
            name = f"{sym} ({'15' if leg == 'o15' else '30'}-min ORB {'call' if o['up'] else 'put'})"
            self.record(name, "buy", filled, o["fill"], avg, (avg - o["fill"]) * 100 * filled)
        self.save()

    def leg_manage(self, leg, last):
        o = self.st.get(leg)
        if not o or not o.get("open"): return
        line = o.get("line")
        if line is None:
            r = or_range(self.day, OR_LEGS[leg]["nb"])
            if not r: return
            line = o["line"] = r[0] if o["up"] else r[1]
        b = self.day.rth.get(last)
        sg = 1 if o["up"] else -1
        if b and (b["c"] - line) * sg < 0:
            self.leg_exit(leg, f"SPY closed {b['c']:.2f} back past the breakout line {line:.2f}")

    # -- v7 Momentum Trio legs
    def trio_entry(self, leg, sig):
        if DAILY_STOP and self.equity and self.st.get("realized", 0.0) <= -DAILY_STOP * self.equity:
            log.info("%s: daily loss stop hit (closed trades %.2f), no new trades today", leg, self.st["realized"])
            self.st[leg + "_done"] = True; self.st[leg + "_stop"] = True; self.save(); return
        if loss_run_hit(self.st.get("closed") or [], LOSS_RUN):
            log.info("%s: %d losing trades in a row (%s), no new trades today", leg, LOSS_RUN, self.st["closed"])
            self.st[leg + "_done"] = True; self.st[leg + "_stop"] = True; self.save(); return
        k, up, S = sig
        if ZONE_RULE and zone_blocks(getattr(self, "zone", None), up, S):
            log.info("%s: signal bar %d close %.2f, %s skipped: SPY is %s last week's zone %.2f-%.2f", leg, k, S,
                     "call" if up else "put", "below" if up else "above", *self.zone)
            self.st[leg + "_done"] = True; self.save(); return
        cfg = TRIO.get(leg) or RE_LEGS[leg]
        X = S * self.ratio(S)
        K, cp = trio_strike(up, X, cfg["itm"])
        sym = occ(self.d, cp, K)
        self.st[leg + "_done"] = True
        q = self.api.quotes([sym]).get(sym)
        if not q or q["mid"] < 0.05:
            log.info("%s: no usable quote for %s (" + ROOT + " ~%.2f), skipping", leg, sym, X); self.save(); return
        qty = contracts(self.equity, cfg["pct"], q["mid"] * 100)
        if qty < 1 and ONE_LOT_MAX and q["mid"] * 100 <= ONE_LOT_MAX * self.equity:
            qty = 1
            log.info("%s: 1 contract at %.2f is over %.0f%% but within %.0f%% of equity, buying 1", leg, q["mid"], cfg["pct"] * 100, ONE_LOT_MAX * 100)
        if qty < 1:
            log.info("%s: account too small for 1 contract at %.2f", leg, q["mid"]); self.save(); return
        log.info("%s (%s) signal: bar %d close %.2f, buying %d x %s (mid %.2f)", leg, cfg["name"], k, S, qty, sym, q["mid"])
        cid = f"ms{self.d:%y%m%d}-{leg}in-{int(time.time())}"
        def body(px, rem):
            return dict(symbol=sym, qty=str(rem or qty), side="buy", type="limit", time_in_force="day",
                        limit_price=f"{px:.2f}", client_order_id=cid)
        if ROOT == "SPY":   # tight spreads: buy at the ask right away (backtest: no missed fills at the ask)
            filled, avg = self.api.work_order(body, [round(q["ask"] + x, 2) for x in (0, 0.02, 0.05)], wait=6)
        else:
            step = 0.05 if q["mid"] >= 3 else 0.01
            filled, avg = self.api.work_order(body, [tick(q["mid"] + i * step, True) for i in range(4)])
        if filled:
            self.st[leg] = dict(symbol=sym, qty=filled, fill=avg, open=True, up=up, k=k, strike=K)
            self.fill_log(leg + " " + sym, "buy", filled, q["mid"], avg)
            log.info("%s filled %d @ %.2f", leg, filled, avg)
        else:
            log.info("%s: no fill, this signal is skipped", leg)
        self.save()

    def trio_name(self, leg):
        o = self.st[leg]
        return f"{o['symbol']} {ROOT} {'call' if o['up'] else 'put'} ({(TRIO.get(leg) or RE_LEGS[leg])['name']})"

    def trio_exit(self, leg, why):
        o = self.st[leg]; sym = o["symbol"]
        q = None
        for i in range(3):
            q = self.api.quotes([sym]).get(sym)
            if q: break
            time.sleep(10)
        q = q or dict(bid=0, mid=0)
        log.info("%s exit (%s): selling %d x %s, bid %.2f mid %.2f", leg, why, o["qty"], sym, q["bid"], q["mid"])
        cid = f"ms{self.d:%y%m%d}-{leg}out-{int(time.time())}"
        def body(px, rem):
            b = dict(symbol=sym, qty=str(rem or o["qty"]), side="sell", time_in_force="day", client_order_id=cid)
            if px is None: b["type"] = "market"
            else: b.update(type="limit", limit_price=f"{max(px, 0.01):.2f}")
            return b
        m = q["mid"]; step = 0.05 if m >= 3 else 0.01
        filled, avg = self.api.work_order(body, [tick(m, False), tick(m - step, False), tick(m - 2 * step, False), None] if m > 0 else [None], wait=12)
        if not filled and not getattr(self.api, "dry", False):
            filled, avg = self.closed_elsewhere(sym, o["qty"])
            if filled: why = "closed by Alpaca"
        if filled:
            o["open"] = False
            self.fill_log(leg + " " + sym, "sell", filled, m if m > 0 else None, avg)
            self.record(self.trio_name(leg), "buy", filled, o["fill"], avg, (avg - o["fill"]) * 100 * filled)
        self.save()

    def closed_elsewhere(self, sym, qty):
        """After a sell that didn't fill (e.g. 403 40310000 'uncovered': the contract is no longer held),
        look for a sell of this contract that someone else made today (Alpaca's own expiry liquidation).
        Returns (qty, avg price) of that sell, or (0, None) and tries one market order if still held."""
        try:
            if sym in self.api.positions():
                log.warning("%s still held after the sell failed: trying a market order", sym)
                return self.api.work_order(lambda px, rem: dict(symbol=sym, qty=str(rem or qty), side="sell", type="market",
                    time_in_force="day", client_order_id=f"ms{self.d:%y%m%d}-retry-{int(time.time())}"), [None], wait=15)
            sells = [x for x in self.api.orders_today(self.d) if x.get("symbol") == sym and x.get("side") == "sell"
                     and float(x.get("filled_qty") or 0) > 0 and not x.get("client_order_id", "").startswith(f"ms{self.d:%y%m%d}-")]
            if sells:
                q = sum(float(x["filled_qty"]) for x in sells)
                px = sum(float(x["filled_qty"]) * float(x["filled_avg_price"]) for x in sells) / q
                log.warning("%s was already sold by someone else (Alpaca liquidation?): %d @ %.2f", sym, q, px)
                return int(q), px
            log.warning("%s is not held and no other sell was found: check the account by hand", sym)
        except Exception as e:
            log.warning("could not check what happened to %s: %s", sym, e)
        return 0, None

    def trio_step(self, last, do):
        """do = "exit" sells what's due, "entry" takes new signals. Sells run first, so a loss on this bar counts
        before a new trade on the same bar."""
        late_ok = 1 if getattr(self.api, "feed", "sip") == "sip" else 2
        for leg in TRIO:
            o = self.st.get(leg)
            if not self.st.get(leg + "_done"):
                if do != "entry": continue
                if leg == "nb": sig = nb_signal(self.day, self.sigma)
                elif leg == "nh": sig = nh_signal(self.day)
                else: sig = fd_signal(self.day, self.prev_close)
                if leg == "nb" and self.sigma is None:
                    log.info("nb: no 14-day history, skipping today"); self.st[leg + "_done"] = True; self.save(); continue
                if sig == ("none",):
                    log.info("%s: no signal today", leg); self.st[leg + "_done"] = True; self.save()
                elif sig:
                    if last > sig[0] + late_ok:
                        log.info("%s: signal bar %s was missed, skipping", leg, sig[0]); self.st[leg + "_done"] = True; self.save()
                    else:
                        self.trio_entry(leg, sig)
            elif do == "exit" and o and o.get("open") and last > o.get("k", -1) and last in self.day.rth:
                if leg == "nb":
                    if last <= NB_EXIT - 1 and nb_stop(self.day, self.sigma, last, o["up"]):
                        self.trio_exit(leg, f"SPY closed {self.day.rth[last]['c']:.2f} back inside the band/VWAP")
                    elif last >= NB_EXIT - 1:
                        self.trio_exit(leg, "15:35 ET time exit")
                elif leg == "nh":
                    if ROOT == "SPY" and last >= NH_EXIT - 1:
                        self.trio_exit(leg, "15:40 ET: sold before Alpaca's 0DTE sell-out")
                    elif last <= 76 and nh_stop(self.day, last, o["up"]):
                        self.trio_exit(leg, f"SPY closed {self.day.rth[last]['c']:.2f} back across VWAP {vwap(self.day, last):.2f}")
        if 70 <= last <= 76 and any(self.st.get(l) and self.st[l].get("open") for l in ("nh", "fd")):
            self.ratio(self.day.rth[last]["c"])   # fresh ratio for the settlement estimate

    def re_step(self, last):
        """ORB re-entry legs: walk every completed bar once, in order, like the backtest. A signal the bot doesn't
        trade (rule, no fill, missed bar) still counts as one of the day's 4 and is followed to its exit as a
        "ghost", so the next signals are the same ones the backtest takes."""
        late_ok = 1 if getattr(self.api, "feed", "sip") == "sip" else 2
        for leg, cfg in RE_LEGS.items():
            if leg + "_scan" not in self.st and self.st.get("rebuilt"):   # restarted mid-day
                n, armed, cur = re_replay(self.day, cfg, last - 1)
                self.st[leg + "_n"], self.st[leg + "_armed"] = n, armed
                self.st[leg + "_ghost"] = None if (self.st.get(leg) or {}).get("open") else cur
                self.st[leg + "_scan"] = max(last - 1, cfg["nb"] - 1)
            done = self.st.get(leg + "_scan", cfg["nb"] - 1)
            for j in range(done + 1, last + 1):
                if j not in self.day.rth: continue
                o, ghost = self.st.get(leg), self.st.get(leg + "_ghost")
                if o and o.get("open"):
                    if j <= o.get("k", -1): continue
                    up = o["up"]; r = or_range(self.day, cfg["nb"])
                    line = (r[0] if up else r[1]) if r else None
                    c = self.day.rth[j]["c"]
                    if j <= RE_EXIT - 1 and line is not None and (c - line) * (1 if up else -1) < 0:
                        self.trio_exit(leg, f"SPY closed {c:.2f} back past the breakout line {line:.2f}")
                    elif j >= RE_EXIT - 1:
                        self.trio_exit(leg, "13:30 ET time exit")
                    self.st[leg + "_armed"] = False
                elif ghost:
                    r = or_range(self.day, cfg["nb"]); c = self.day.rth[j]["c"]
                    line = (r[0] if ghost["up"] else r[1]) if r else c
                    if j >= RE_EXIT - 1 or (c - line) * (1 if ghost["up"] else -1) < 0: self.st[leg + "_ghost"] = None
                    self.st[leg + "_armed"] = False
                elif j < cfg["sig_end"] and self.st.get(leg + "_n", 0) < RE_MAX and not self.st.get(leg + "_stop"):
                    side = re_side(self.day, cfg["nb"], j)
                    if side is None: continue
                    if side == 0: self.st[leg + "_armed"] = True
                    elif self.st.get(leg + "_armed", True):
                        self.st[leg + "_armed"] = False
                        self.st[leg + "_n"] = self.st.get(leg + "_n", 0) + 1
                        if last > j + late_ok:
                            log.info("%s: signal bar %d was missed, waiting for the next one", leg, j)
                        else:
                            self.trio_entry(leg, (j, side > 0, self.day.rth[j]["c"]))
                        if not (self.st.get(leg) or {}).get("open"):
                            self.st[leg + "_ghost"] = dict(up=side > 0, k=j)
                self.st[leg + "_scan"] = j
            self.save()

    # -- spreads
    def spread_value(self, kind):
        """cost to close one spread at mid now (positive = pay)."""
        sp = self.st[kind]
        syms = [occ(self.d, cp, k) for cp, k, s in sp["legs"]]
        q = self.api.quotes(syms)
        if any(s not in q for s in syms): return None, None
        mid = sum(-s * q[sym]["mid"] for (cp, k, s), sym in zip(sp["legs"], syms))
        nat = sum((q[sym]["ask"] if s < 0 else -q[sym]["bid"]) for (cp, k, s), sym in zip(sp["legs"], syms))
        return round(mid, 2), round(nat, 2)

    def spread_open(self, kind, S):
        X = S * self.ratio(S)
        legs = spread_legs(kind, X)
        syms = [occ(self.d, cp, k) for cp, k, s in legs]
        q = self.api.quotes(syms)
        if any(s not in q for s in syms):
            log.info("%s: missing quotes for %s, skipping", kind, [x for x in syms if x not in q]); return
        credit = round(sum(-s * q[sym]["mid"] for (cp, k, s), sym in zip(legs, syms)), 2)
        if credit - SLIP * len(legs) <= 0.03:
            log.info("%s: credit %.2f too small, skipping", kind, credit); return
        maxloss = WIDTH - credit
        qty = contracts(self.equity, PCT[kind], maxloss * 100)
        if qty < 1:
            log.info("%s: account too small", kind); return
        log.info("%s: SPY %.2f XSP %.2f legs %s credit %.2f max loss %.2f -> %d", kind, S, X, syms, credit, maxloss, qty)
        cid = f"ms{self.d:%y%m%d}-{kind}in-{int(time.time())}"
        def body(px, rem):
            return dict(order_class="mleg", qty=str(rem or qty), type="limit", time_in_force="day",
                        limit_price=f"{-px:.2f}", client_order_id=cid,
                        legs=[dict(symbol=sym, ratio_qty="1", side="sell" if s < 0 else "buy",
                                   position_intent="sell_to_open" if s < 0 else "buy_to_open")
                              for (cp, k, s), sym in zip(legs, syms)])
        filled, avg = self.api.work_order(body, [credit, credit - 0.01, credit - 0.02, credit - 0.03])
        if filled:
            avg = abs(avg)
            self.st[kind] = dict(legs=legs, qty=filled, credit=avg, open=True)
            self.fill_log(kind, "open (credit)", filled, credit, avg)
            log.info("%s filled %d @ credit %.2f", kind, filled, avg)
        self.save()

    def spread_close(self, kind, why):
        sp = self.st[kind]
        syms = [occ(self.d, cp, k) for cp, k, s in sp["legs"]]
        mid, nat = self.spread_value(kind)
        log.info("%s exit (%s): cost to close mid %s natural %s", kind, why, mid, nat)
        cid = f"ms{self.d:%y%m%d}-{kind}out-{int(time.time())}"
        def body(px, rem):
            b = dict(order_class="mleg", qty=str(rem or sp["qty"]), time_in_force="day",
                     client_order_id=cid,
                     legs=[dict(symbol=sym, ratio_qty="1", side="buy" if s < 0 else "sell",
                                position_intent="buy_to_close" if s < 0 else "sell_to_close")
                           for (cp, k, s), sym in zip(sp["legs"], syms)])
            if px is None: b["type"] = "market"
            else: b.update(type="limit", limit_price=f"{px:.2f}")
            return b
        m = mid if mid is not None else nat
        filled, avg = self.api.work_order(body, [m, m + 0.02, m + 0.05, None] if m is not None else [None], wait=12)
        if filled:
            sp["open"] = False
            self.fill_log(kind, "close", filled, m, avg)
            name = (f"XSP ~{sp['legs'][0][1]:g} iron butterfly ±$5 0DTE" if kind == "fly"
                    else f"XSP {sp['legs'][0][1]:g}/{sp['legs'][1][1]:g} call spread 0DTE")
            self.record(name, "sell", filled, sp["credit"], avg, (sp["credit"] - avg) * 100 * filled)
        self.save()

    def spread_manage(self, kind):
        sp = self.st[kind]
        if not sp or not sp.get("open") or SPREAD_STOP is None: return
        mid, nat = self.spread_value(kind)
        if mid is None: return
        maxloss = WIDTH - sp["credit"]
        if sp["credit"] - mid <= -SPREAD_STOP * maxloss:
            self.spread_close(kind, f"loss {sp['credit']-mid:.2f} reached 50% of max loss {maxloss:.2f}")

    def end_of_day(self):
        o = self.st["orb"]
        if o and o.get("open"): self.orb_exit("end of day")
        for leg in OR_LEGS:
            if self.st.get(leg) and self.st[leg].get("open"): self.leg_exit(leg, "12:45 PM PT close")
        for leg in ("nb",) + (("nh",) if ROOT == "SPY" else ()) + tuple(RE_LEGS):
            if self.st.get(leg) and self.st[leg].get("open"): self.trio_exit(leg, "end of day (missed its exit)")
        self.st["eod_done"] = True; self.save()

    def settle(self, spy_close):
        """Record expiring spreads: cash-settled at the index close (estimated as SPY close x ratio)."""
        if ROOT == "SPY":   # SPY legs are all sold by 15:42 ET; nothing is held to the close
            left = [l for l in ("nb", "nh") + tuple(RE_LEGS) if self.st.get(l) and self.st[l].get("open")]
            if left: log.warning("still open at the close (Alpaca will deal with them): %s", left)
            self.st["settled"] = True; self.save(); return
        spot = spy_close * (self.st.get("ratio") or RATIO_FALLBACK)
        ch, cm = self.api.close_hm(self.d) if hasattr(self.api, "close_hm") else (16, 0)
        real = None if getattr(self.api, "dry", False) else xsp_close(self.d, (ch, cm))
        if real:
            log.info("XSP official close %.2f (SPY x ratio estimate was %.2f)", real, spot)
            spot = real
        pos = self.api.positions()
        orders = self.api.orders_today(self.d)
        for kind in ("fly", "cs"):
            sp = self.st[kind]
            if not sp or not sp.get("open"): continue
            syms = [occ(self.d, cp, k) for cp, k, s in sp["legs"]]
            name = (f"XSP ~{sp['legs'][0][1]:g} iron butterfly ±$5 0DTE" if kind == "fly"
                    else f"XSP {sp['legs'][0][1]:g}/{sp['legs'][1][1]:g} call spread 0DTE")
            if any(s in pos for s in syms) or self.api.dry:
                intr = sum(-s * (max(spot - k, 0) if cp == "C" else max(k - spot, 0)) for cp, k, s in sp["legs"])
                cost = intr  # what the position costs to close at expiration, per spread
                log.info("%s held to settlement: XSP ~%.2f, settlement cost %.2f (Alpaca settles at the official close)", kind, spot, cost)
                self.record(name + " (settled)", "sell", sp["qty"], sp["credit"], cost, (sp["credit"] - cost) * 100 * sp["qty"])
            else:
                # closed by Alpaca: add up today's fills on these symbols that the bot did not send
                cash = 0.0
                for od in orders:
                    if od.get("client_order_id", "").startswith(f"ms{self.d:%y%m%d}-"): continue
                    for leg in ([od] + (od.get("legs") or [])):
                        if leg.get("symbol") in syms and float(leg.get("filled_qty") or 0):
                            q = float(leg["filled_qty"]) * 100 * float(leg.get("filled_avg_price") or 0)
                            cash += q if leg["side"] == "sell" else -q
                cost = -cash / (100 * sp["qty"])
                log.warning("%s was CLOSED BY ALPACA before expiration (cost to close %.2f per spread)", kind, cost)
                self.record(name + " (closed by Alpaca)", "sell", sp["qty"], sp["credit"], cost, (sp["credit"] - cost) * 100 * sp["qty"])
            sp["open"] = False
        done = set(self.st.get("already_settled") or []) | settled_today(self.d)
        for leg in ("nh", "fd", "nb"):
            o = self.st.get(leg)
            if not o or not o.get("open"): continue
            if o.get("symbol") in done:
                log.info("%s %s was already settled by an earlier run, not recording it again", leg, o["symbol"])
                o["open"] = False; continue
            K = o.get("strike") or int(o["symbol"][-8:]) / 1000
            value = max(spot - K, 0) if o["up"] else max(K - spot, 0)
            log.info("%s held to settlement: XSP ~%.2f, strike %g, worth %.2f", leg, spot, K, value)
            self.record(self.trio_name(leg) + " settled", "buy", o["qty"], o["fill"], value, (value - o["fill"]) * 100 * o["qty"])
            o["open"] = False
        self.st["settled"] = True; self.save()

    def flatten_shares(self):
        """Paper accounts can be assigned SPY shares at expiration; sell them at the open."""
        p = self.api.positions().get("SPY")
        if not p: return
        q = int(float(p["qty"]))
        log.warning("found %d SPY shares left from an assignment, closing them", q)
        self.api.submit(dict(symbol="SPY", qty=str(abs(q)), side="sell" if q > 0 else "buy", type="market",
                             time_in_force="day", client_order_id=f"ms{self.d:%y%m%d}-flat-{int(time.time())}"))

    def early_close_exit(self, last):
        """Early-close day (e.g. Christmas Eve, 1 PM ET): sell every open option 15 minutes before
        the close and take no new trades, instead of leaving time exits that would fall after the close."""
        if self.st.get("early_done"): return
        for leg in list(TRIO) + list(RE_LEGS):
            o = self.st.get(leg)
            if o and o.get("open"):
                self.trio_exit(leg, "early close today: selling 25 min before the bell")
            self.st[leg + "_done"] = True; self.st[leg + "_stop"] = True
        self.st["early_done"] = True; self.save()

    # -- main loop
    def run(self, phase):
        d = self.d
        start_t, end_t = {"all": ((8, 50), (16, 5)), "morning": ((8, 50), (12, 34)),
                          "afternoon": ((12, 34), (16, 5))}[phase]
        ch, cm = self.api.close_hm(d) if hasattr(self.api, "close_hm") else (16, 0)
        self.cut = None
        if (ch, cm) < (16, 0):
            # bar index whose close is 25 min before the bell (13:00 -> bar 36, the 12:30-12:35 bar).
            # Alpaca starts selling expiring SPY options itself 15 min before the close (3:45 PM ET on
            # normal days, 12:45 PM ET on Dec 24 2026), so the bot must be out before then.
            self.cut = (ch * 60 + cm - 25 - 570) // 5 - 1
            log.info("EARLY CLOSE today at %d:%02d ET: everything is sold after bar %d, no fade", ch, cm, self.cut)
            if phase == "afternoon":
                log.info("early close: the morning run handles the whole day"); return
            end_t = (ch, cm + 10) if cm + 10 < 60 else (ch + 1, cm + 10 - 60)
        if et_now() > at(d, *end_t):
            log.info("phase %s already over", phase); return
        while et_now() < at(d, *start_t): time.sleep(20)
        self.restore()
        acct = self.api.account()
        self.equity = float(acct.get("last_equity") or acct["equity"])
        log.info("start-of-day equity $%.2f (%s)", self.equity, "paper" if "paper" in self.api.base else "LIVE")
        self.sigma, self.prev_close = None, None
        if TRIO:
            try:
                hist, self.prev_close = self.api.history(d)
                self.sigma = noise_sigma(hist)
                log.info("history: %d full days, previous close %s, noise band ready: %s", len(hist), self.prev_close, self.sigma is not None)
            except Exception as e:
                log.warning("history fetch failed (%s): noise band and fade off today", e)
        self.zone = None
        if ZONE_RULE and (TRIO or RE_LEGS):
            try:
                wk = self.api.last_week_bars(d)
                self.zone = value_zone(wk) if len(wk) >= 78 else None
            except Exception as e:
                log.warning("last week's bars failed (%s)", e)
            if self.zone: log.info("last week's zone: %.2f to %.2f (no calls below it, no puts above it)", *self.zone)
            else: log.warning("last week's zone is unknown: the zone rule is off today")
        if phase in ("all", "morning"):
            while et_now() < at(d, 9, 30, ): time.sleep(10)
            self.flatten_shares()
        done_bars = -99
        while et_now() < at(d, *end_t):
            now = et_now()
            # wait for the next 5-min bar to complete (+12 s for data to land)
            bars = self.api.bars_today(d)
            self.day.load(bars)
            if getattr(self.api, "feed", "sip") != "sip":
                self.day.range_ready = getattr(self.api, "sip_until", at(d, 9, 0)) >= at(d, 9, 30)
            last = max(self.day.rth) if self.day.rth else -1
            if last != done_bars:
                done_bars = last
                self.step(last)
            if now >= at(d, *EOD_CLOSE) and not self.st.get("eod_done"):
                self.end_of_day()
            if now >= at(d, *SETTLE_T) and not self.st.get("settled"):
                closes = {k: b["c"] for k, b in self.day.rth.items()}
                if 77 in closes:
                    self.settle(closes[77]); break
            nxt = now.replace(second=0, microsecond=0) + timedelta(minutes=5 - now.minute % 5)
            time.sleep(max(5, (nxt - et_now()).total_seconds() + 12))
        if (phase != "morning" or self.cut is not None) and not self.st.get("settled") and self.day.rth:
            log.warning("no 4:00 PM bar yet, recording expirations from the last bar")
            self.settle(self.day.rth[max(self.day.rth)]["c"])
        log.info("phase %s finished", phase)

    def step(self, last):
        if last < 0: return
        b = self.day.rth[last]
        log.info("bar %s close %.2f", b["t"].strftime("%H:%M"), b["c"])
        if self.cut is not None and last >= self.cut:
            self.early_close_exit(last); return
        if TRIO: self.trio_step(last, "exit")
        if RE_LEGS: self.re_step(last)
        if TRIO: self.trio_step(last, "entry")
        late_ok = 1 if getattr(self.api, "feed", "sip") == "sip" else 2
        for leg, cfg in OR_LEGS.items():
            if not self.st.get(leg + "_done") and last < SIG_END:
                sig = or_signal(self.day, cfg["nb"])
                if sig and sig != ("none",):
                    if last > sig[0] + late_ok:
                        log.info("%s: signal bar %s was missed, skipping", leg, sig[0]); self.st[leg + "_done"] = True; self.save()
                    else:
                        self.leg_entry(leg, sig)
            elif not self.st.get(leg + "_done") and last >= SIG_END:
                log.info("%s: no breakout today", leg); self.st[leg + "_done"] = True; self.save()
            elif self.st.get(leg) and self.st[leg].get("open") and last > 0:
                self.leg_manage(leg, last)
        if not PREMARKET_ORB:
            self.st["orb_done"] = True
        if not self.st["orb_done"] and last <= 17:
            sig = self.day.orb_signal()
            late_ok = 1 if getattr(self.api, "feed", "sip") == "sip" else 4  # free data plan: range known only at 9:45 ET
            if sig == ("none",) or (sig and sig[0] != last and last > sig[0] + late_ok):
                # no breakout by 11:00 ET, or bot started too late to enter on the signal bar
                if sig == ("none",): log.info("ORB: no breakout today")
                else: log.info("ORB: signal bar %s was missed, skipping", sig[0])
                self.st["orb_done"] = True; self.save()
            elif sig and sig != ("none",):
                self.orb_entry(sig)
        elif not self.st["orb_done"] and last > 17:
            self.st["orb_done"] = True; self.save()
        self.orb_manage()
        for kind, kb in (("fly", FLY_K), ("cs", CS_K)) if SPREADS_ON else ():
            if not self.st.get(kind + "_done") and kb <= last <= kb + 1 and kb in self.day.rth:
                self.spread_open(kind, self.day.rth[kb]["c"])
                self.st[kind + "_done"] = True; self.save()
            elif not self.st.get(kind + "_done") and last > kb + 1:
                log.info("%s: entry bar missed, skipping", kind)
                self.st[kind + "_done"] = True; self.save()
            if kb < last <= 76: self.spread_manage(kind)
        if SPREADS_ON and 70 <= last <= 76:
            self.ratio(b["c"])   # keep the ratio fresh for the settlement estimate

# ---------------------------------------------------------------- replay (historical prices, no orders)
def replay(d, api=None):
    """Runs the v5 signals on a past day with historical SPY 5-min bars and XSP option trade
    prices. Fills use last trade +/- SLIP per leg. Returns per-contract P/L per trade."""
    api = api or Alpaca()
    start = at(d, 9, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    end = at(d, 16, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    js = api.get("/v2/stocks/SPY/bars", base=api.data, timeframe="5Min", start=start, end=end, feed="sip", adjustment="raw", limit=1000)
    bars = [dict(t=datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET), o=b["o"], h=b["h"], l=b["l"], c=b["c"]) for b in js["bars"]]
    day = Day(d); day.load(bars)
    C = {k: b["c"] for k, b in day.rth.items()}
    cache = {}
    def opt_bars(sym):
        if sym not in cache:
            j = api.get("/v1beta1/options/bars", base=api.data, symbols=sym, timeframe="5Min", start=start, end=end, limit=1000)
            cache[sym] = [(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET), x["c"]) for x in (j.get("bars") or {}).get(sym, [])]
        return cache[sym]
    def px(sym, k, fresh=25):  # close of the option bar starting at or before bar k's start
        t0 = at(d, 9, 30) + timedelta(minutes=5 * k)
        s = [(t, c) for t, c in opt_bars(sym) if t <= t0]
        if not s or (t0 - s[-1][0]).total_seconds() > fresh * 60: return None
        return s[-1][1]
    def ratio(k):
        spy = C[k]; k0 = round(spy * RATIO_FALLBACK); best = None
        for K in range(k0 - 2, k0 + 3):
            c, p = px(occ(d, "C", K), k), px(occ(d, "P", K), k)
            if c is None or p is None: continue
            if best is None or abs(c - p) < best[0]: best = (abs(c - p), (K + c - p) / spy)
        return best[1] if best and 0.99 < best[1] < 1.02 else RATIO_FALLBACK
    R = ratio(FLY_K); settle = C[max(C)] * R
    out = []
    sig = day.orb_signal()
    if sig and sig != ("none",):
        k, up, S = sig; K, cp = orb_strike(up, S * R); sym = occ(d, cp, K)
        a = px(sym, k, fresh=0)
        if a is not None and a >= 0.5:
            e = a + SLIP; hi, lo = day.range(); mid = (hi + lo) / 2; sg = 1 if up else -1
            ex = None; why = "3:45 ET"
            for kk in range(k + 1, 75):
                if (C[kk] - mid) * sg < 0: why = "mid"; b = px(sym, kk); ex = None if b is None else b - SLIP; break
            else:
                b = px(sym, 74); ex = None if b is None else b - SLIP
            if ex is None: ex = max(settle - K, 0) if up else max(K - settle, 0); why += " (no price, settled)"
            out.append(dict(leg="orb", sym=sym, entry=round(e, 2), exit=round(ex, 2), why=why, pnl=round((ex - e) * 100, 2), maxrisk=round(e * 100, 2)))
    for kind, kb in (("fly", FLY_K), ("cs", CS_K)):
        X = C[kb] * R
        legs = spread_legs(kind, X); syms = [occ(d, cp, k) for cp, k, s in legs]
        pr = [px(s, kb) for s in syms]
        if None in pr: continue
        cr = sum(-s * p for (cp, k, s), p in zip(legs, pr)) - len(legs) * SLIP
        if cr <= 0.03: continue
        pnl = (cr - sum(-s * (max(settle - k, 0) if cp == "C" else max(k - settle, 0)) for cp, k, s in legs)) * 100
        out.append(dict(leg=kind, sym=",".join(syms), entry=round(cr, 2), why="settled", pnl=round(pnl, 2), maxrisk=round((WIDTH - cr) * 100, 2)))
    return out

def replay_v6(d, api=None):
    """ORB Duo on a past day: historical SPY bars and XSP option trade prices, last trade +/- SLIP."""
    api = api or Alpaca()
    start = at(d, 9, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    end = at(d, 16, 0).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    js = api.get("/v2/stocks/SPY/bars", base=api.data, timeframe="5Min", start=start, end=end, feed="sip", adjustment="raw", limit=1000)
    bars = [dict(t=datetime.fromisoformat(b["t"].replace("Z", "+00:00")).astimezone(ET), o=b["o"], h=b["h"], l=b["l"], c=b["c"]) for b in js["bars"]]
    day = Day(d); day.load(bars)
    C = {k: b["c"] for k, b in day.rth.items()}
    cache = {}
    def px(sym, k, fresh=25):
        if sym not in cache:
            j = api.get("/v1beta1/options/bars", base=api.data, symbols=sym, timeframe="5Min", start=start, end=end, limit=1000)
            cache[sym] = [(datetime.fromisoformat(x["t"].replace("Z", "+00:00")).astimezone(ET), x["c"]) for x in (j.get("bars") or {}).get(sym, [])]
        t0 = at(d, 9, 30) + timedelta(minutes=5 * k)
        s = [(t, c) for t, c in cache[sym] if t <= t0]
        if not s or (t0 - s[-1][0]).total_seconds() > fresh * 60: return None
        return s[-1][1]
    out = []
    for leg, cfg in OR_LEGS.items():
        sig = or_signal(day, cfg["nb"])
        if not sig or sig == ("none",): continue
        k, up, S, line = sig
        R = None; k0 = round(S * RATIO_FALLBACK); best = None
        for K in range(k0 - 2, k0 + 3):
            c, p = px(occ(d, "C", K), k), px(occ(d, "P", K), k)
            if c is not None and p is not None and (best is None or abs(c - p) < best[0]): best = (abs(c - p), (K + c - p) / S)
        R = best[1] if best and 0.99 < best[1] < 1.02 else RATIO_FALLBACK
        K, cp = orb_strike(up, S * R); sym = occ(d, cp, K)
        a = px(sym, k, fresh=0)
        if a is None or a < 0.5: continue
        e = a + SLIP; sg = 1 if up else -1; ex = None; why = "3:45 ET"
        for kk in range(k + 1, 75):
            if (C[kk] - line) * sg < 0: why = "line"; ex = px(sym, kk); break
        else:
            ex = px(sym, 74)
        if ex is None: continue
        ex -= SLIP
        out.append(dict(leg=leg, sym=sym, entry=round(e, 2), exit=round(ex, 2), why=why, pnl=round((ex - e) * 100, 2)))
    return out

# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--phase", default="all", choices=["all", "morning", "afternoon", "auto"])
    ap.add_argument("--replay")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    os.makedirs(LOGDIR, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(os.path.join(LOGDIR, f"bot-{et_now():%Y-%m-%d}.log"))])
    logging.Formatter.converter = lambda *x: et_now().timetuple()
    if a.replay:
        for r in replay_v6(date.fromisoformat(a.replay)): print(r)
        return
    api = Alpaca(dry=a.dry_run)
    d = et_now().date()
    if not api.is_trading_day(d):
        log.info("market closed today (%s)", d); return
    phase = a.phase
    if phase == "auto":  # GitHub Actions: pick the phase from the time of day
        phase = "morning" if et_now() < at(d, 12, 30) else "afternoon"
    Bot(api, d).run(phase)

if __name__ == "__main__":
    main()
