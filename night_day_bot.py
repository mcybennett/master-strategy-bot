"""Night & Day v2 paper-trading bot (Alpaca PAPER account only).

Night: if SMH is above its 200-day average near the close, hold chips overnight: buy at 12:55 PM PT
       and sell at the next open. The size depends on how wild recent nights were: up to 2x the
       balance in SMH, and above that part of the SMH is swapped for SOXL (3x), up to NIGHT_MAX in all (2.63x since Dec 23 2026).
Day:   every half hour (7:00 AM to 12:00 PM PT) look at QQQ. If the price is outside its usual
       range for that time of day (14-day average move) and on the same side of VWAP, buy it (up)
       or short it (down) with 1x the balance. A second unit of the same size uses 1.5x the usual
       range. A unit is closed when a half-hour check shows the price back across VWAP, or at
       12:55 PM PT.
3:50:  (Dec 28 2026) SPY's one-minute candle that starts at 3:50 PM ET (12:50 PM PT) is "strong" when
       its body is at least 70% of its range. Strong up: no chips are bought that night. Strong up or
       down: at 3:51 buy same-day SPX options about 10 points in the money in the candle's direction,
       held to the cash settlement at the 4:00 PM close.

The bot keeps no state of its own. Everything it needs to know (what it holds, what it already
did today) is read back from Alpaca's orders, so a restart or a stale checkout cannot confuse it.
"""
import csv
import datetime as dt
import math
import os
import statistics
import sys
import time
from zoneinfo import ZoneInfo

import requests

import standby

ET = ZoneInfo("America/New_York")
PT = ZoneInfo("America/Los_Angeles")
TRADE_URL = "https://paper-api.alpaca.markets"  # paper only, on purpose: never make this a setting
DATA_URL = "https://data.alpaca.markets"

DAY_FUND = "QQQ"
UNITS = {"a": 1.0, "b": 1.5}       # unit name -> multiple of the usual move
UNIT_LABEL = {"a": "day trend", "b": "strong day trend"}
CUSHION = 0.97                     # keeps orders a little under the margin limit
# Shared account (Dec 23 2026): the SPY Trio option bot (orders "ms-...") trades in the same account,
# so each QQQ unit is 0.83x the balance instead of 0.97x, leaving room for the option premium.
UNIT_SIZE = float(os.environ.get("ND_UNIT_SIZE", "0.83"))   # times the balance, per unit
LOOKBACK = 14                      # days in the usual-move average
TREND_FUND, TREND_DAYS = "SMH", 200
NIGHT_1X, NIGHT_3X = "SMH", "SOXL"
FUNDS = {DAY_FUND, NIGHT_1X, NIGHT_3X}
NIGHT_RISK = 0.035                 # wanted swing of the balance in a usual night
NIGHT_MAX = float(os.environ.get("ND_NIGHT_MAX", "2.63"))  # chip exposure, times the balance (was 3.2). KARL 20%: 2.63 x 0.97 cushion = 2.55x (SMH + some SOXL):
                                   # worst night of Mar 2024-Dec 2026 = a 20% loss (Murray chose 20%, Dec 23 2026 1:57 AM PT)
NIGHT_FLAT = os.environ.get("ND_NIGHT_FLAT", "1") == "1"   # KARL: hold NIGHT_MAX every uptrend night (backtest ~$372k)
NIGHT_GAPS = 20                    # nights used to measure the usual swing
BARS = 78                          # 5-minute bars in a full day
CHECKS = list(range(5, 72, 6))     # bar index whose close is a half-hour check: 10:00 ... 15:30 ET
LAST_ENTRY = 65                    # 15:00 ET (12:00 PT)
MAX_ENTRY_DELAY = 10 * 60          # seconds after a check in which a new trade may still open
MAX_ROUND_TRIPS = 7                # per unit and day, as in the backtest
MAX_RUN = 285 * 60                 # hand over to the next run after this long, if it is ready
HARD_RUN = 330 * 60                # hand over after this long in any case: GitHub stops a job at 350 min
TAG = "nd"
DONE = ("filled", "canceled", "expired", "rejected")
# Red mornings: when an overnight hold is priced below its buy price just before the open, skip the
# opening auction and sell at market 5 minutes after the open (9:35 ET). Backtest: about +8%.
RED_WAIT = os.environ.get("ND_RED_WAIT", "1") == "1"
# QQQ day trades: hold to 3:55 PM ET with no VWAP exit (backtest on real quotes: $517k -> $543k).
# ND_VWAP_EXIT=1 brings the old exit back (sell at a half-hour check that is across VWAP).
VWAP_EXIT = os.environ.get("ND_VWAP_EXIT", "0") == "1"
RED_WAIT_MIN = 5
# The 3:50 PM ET candle rules. ND_SKIP_350=0 / ND_SPX_350=0 switch them off, one by one.
SKIP_350 = os.environ.get("ND_SKIP_350", "1") == "1"   # no chip night after a strong up candle
SPX_350 = os.environ.get("ND_SPX_350", "1") == "1"     # buy SPX options after a strong candle
BODY_350 = 0.70                    # a strong candle: body / range, prices in whole cents
SPX_PCT, SPX_ONE_LOT = 0.05, 0.125 # premium as a share of the start-of-day balance; 1 contract may cost up to 12.5%
SPX_MAX_QTY, SPX_ITM = 25, 10
SPX_LIMITS = (0, 0.20, 0.50)       # limit prices tried in turn, above the first ask
SPX_WAIT = 6                       # seconds per limit price
SPX_MAX_SPREAD = 0.15              # no trade when the ask is over 15% above the middle price
# iex = free plan (one exchange, so its candle differs from the full-market one on some days);
# sip = Alpaca's paid plan: full-market candle and real option quotes.
FEED = os.environ.get("DATA_FEED") or "iex"


def at(day, hour, minute, second=0):
    return dt.datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=ET)


def bar_end(day, j):
    """The moment bar j closes."""
    return at(day, 9, 30) + dt.timedelta(minutes=5 * (j + 1))


# ---------------------------------------------------------------- strategy (no broker calls)

def usual_move(history, j):
    """Average absolute move from the open to bar j's close, over the last LOOKBACK full days."""
    days = history[-LOOKBACK:]
    if len(days) < LOOKBACK:
        return None
    return sum(abs(d["close"][j] / d["open"] - 1) for d in days) / LOOKBACK


def decide(side, price, vwap, day_open, prev_close, move, mult, may_enter, vwap_exit=None):
    """Returns (exit_now, new_side). side: 1 holding the up fund, -1 the down fund, 0 nothing."""
    vwap_exit = VWAP_EXIT if vwap_exit is None else vwap_exit
    exit_now = vwap_exit and ((side == 1 and price < vwap) or (side == -1 and price > vwap))
    if side and not exit_now:
        return False, 0
    if not may_enter:
        return exit_now, 0
    upper = max(day_open, prev_close) * (1 + mult * move)
    lower = min(day_open, prev_close) * (1 - mult * move)
    if price > upper and price > vwap:
        return exit_now, 1
    if price < lower and price < vwap:
        return exit_now, -1
    return exit_now, 0


def night_size(gaps):
    """(SMH, SOXL) as multiples of the balance, from the last overnight price gaps.

    Alpaca needs 50% of the SMH and 75% of the SOXL as margin; each mix here needs 100% at most.
    """
    if len(gaps) < NIGHT_GAPS:
        raise RuntimeError(f"only {len(gaps)} overnight gaps")
    if NIGHT_FLAT:   # KARL (Dec 23 2026): same size every night, NIGHT_MAX x the balance
        exposure = NIGHT_MAX
    else:
        exposure = min(NIGHT_RISK / statistics.stdev(gaps[-NIGHT_GAPS:]), NIGHT_MAX)
    triple = max((exposure - 2) / 1.5, 0)
    single = exposure if exposure <= 2 else 2 - 1.5 * triple
    return single * CUSHION, triple * CUSHION


def candle_body(bar):
    """Body / range of a price bar, above zero for an up candle. Whole cents, as in the backtest."""
    o, h, l, c = (round(bar[k] * 100) for k in "ohlc")
    return (c - o) / (h - l) if h > l else 0.0


def strong(body):
    """1 for a strong up candle, -1 for a strong down one, 0 for the rest (or no candle)."""
    if body is None or abs(body) < BODY_350 - 1e-9:
        return 0
    return 1 if body > 0 else -1


def spx_symbol(day, side, strike):
    return f"SPXW{day:%y%m%d}{'C' if side > 0 else 'P'}{int(strike) * 1000:08d}"


def spx_strike(side, level):
    """The 5-point strike nearest to SPX_ITM points in the money."""
    if side > 0:
        return 5 * math.floor((level - SPX_ITM + 2.5) / 5)
    return 5 * math.ceil((level + SPX_ITM - 2.5) / 5)


def spx_contracts(balance, price):
    n = min(int(balance * SPX_PCT // (price * 100)), SPX_MAX_QTY)
    return 1 if n < 1 and price * 100 <= SPX_ONE_LOT * balance else n


def spx_tick(price):
    """SPX options trade in $0.10 steps from $3 up and $0.05 below. Rounds up."""
    step = 0.10 if price >= 3 else 0.05
    return round(math.ceil(round(price / step, 6)) * step, 2)


# ---------------------------------------------------------------- Alpaca

class ApiError(Exception):
    def __init__(self, status, text):
        super().__init__(f"Alpaca answered {status}: {text[:200]}")
        self.status = status


class Alpaca:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({
            "APCA-API-KEY-ID": os.environ.get("APCA_API_KEY_ID", ""),
            "APCA-API-SECRET-KEY": os.environ.get("APCA_API_SECRET_KEY", ""),
        })

    def call(self, method, url, tries=5, **kw):
        """Retries busy/network errors. Order posts are safe to repeat: their client id is unique."""
        for i in range(tries):
            try:
                r = self.s.request(method, url, timeout=20, **kw)
            except requests.RequestException as e:
                if i == tries - 1:
                    raise ApiError(0, type(e).__name__)
                time.sleep(1 + i)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1 + 2 * i)
                continue
            if r.status_code >= 400:
                raise ApiError(r.status_code, r.text)
            return r.json() if r.text else None
        raise ApiError(429, "still busy after several tries")

    # account
    def now(self):
        return dt.datetime.now(ET)

    def sleep(self, seconds):
        time.sleep(seconds)

    def equity(self):
        return float(self.call("GET", TRADE_URL + "/v2/account")["equity"])

    def start_equity(self):
        """The balance at the last close."""
        a = self.call("GET", TRADE_URL + "/v2/account")
        return float(a.get("last_equity") or a["equity"])

    def positions(self):
        """Shares per symbol, below zero for a short."""
        return {p["symbol"]: int(float(p["qty"])) for p in self.call("GET", TRADE_URL + "/v2/positions")}

    def orders(self, after):
        """Every order sent since `after`, oldest first."""
        out, seen, start = [], set(), after.isoformat()
        while True:
            page = self.call("GET", TRADE_URL + "/v2/orders", params={
                "status": "all", "limit": 500, "after": start, "direction": "asc", "nested": "false"})
            new = [o for o in page if o["id"] not in seen]
            out += new
            seen.update(o["id"] for o in new)
            if len(page) < 500 or not new:
                return out
            start = page[-1]["submitted_at"]

    def order(self, client_id):
        try:
            return self.call("GET", TRADE_URL + "/v2/orders:by_client_order_id",
                             params={"client_order_id": client_id})
        except ApiError as e:
            if e.status == 404:
                return None
            raise

    def submit(self, symbol, side, qty, client_id, tif):
        return self.call("POST", TRADE_URL + "/v2/orders", json={
            "symbol": symbol, "side": side, "qty": str(qty), "type": "market",
            "time_in_force": tif, "client_order_id": client_id})

    def submit_limit(self, symbol, side, qty, client_id, price):
        return self.call("POST", TRADE_URL + "/v2/orders", json={
            "symbol": symbol, "side": side, "qty": str(qty), "type": "limit", "limit_price": f"{price:.2f}",
            "time_in_force": "day", "client_order_id": client_id})

    def cancel(self, order_id):
        try:
            self.call("DELETE", f"{TRADE_URL}/v2/orders/{order_id}")
        except ApiError as e:
            if e.status not in (404, 422):  # already filled or gone
                raise

    def calendar(self, start, end):
        """{date: (open, close)} for the trading days in the range."""
        rows = self.call("GET", TRADE_URL + "/v2/calendar",
                         params={"start": str(start), "end": str(end)})
        out = {}
        for r in rows:
            d = dt.date.fromisoformat(r["date"])
            out[d] = tuple(at(d, *map(int, r[k].split(":"))) for k in ("open", "close"))
        return out

    # prices
    def bars(self, symbol, timeframe, start, end, feed):
        out, token = [], None
        while True:
            p = {"timeframe": timeframe, "start": start.isoformat(), "end": end.isoformat(),
                 "feed": feed, "adjustment": "split", "limit": 10000}
            if token:
                p["page_token"] = token
            j = self.call("GET", f"{DATA_URL}/v2/stocks/{symbol}/bars", params=p)
            out += j.get("bars") or []
            token = j.get("next_page_token")
            if not token:
                return out

    def snapshot(self, symbol):
        return self.call("GET", f"{DATA_URL}/v2/stocks/{symbol}/snapshot", params={"feed": "iex"})

    def option_quotes(self, symbols):
        """{symbol: (bid, ask)} for the contracts that have both."""
        j = self.call("GET", f"{DATA_URL}/v1beta1/options/quotes/latest", tries=2, params={
            "symbols": ",".join(symbols), "feed": "opra" if FEED == "sip" else "indicative"})
        return {s: (q["bp"], q["ap"]) for s, q in (j.get("quotes") or {}).items()
                if (q.get("bp") or 0) > 0 and (q.get("ap") or 0) >= q["bp"]}

    def spx_close(self, day):
        """The official SPX close of `day` from Yahoo, or None while it is not known. Only for the log:
        Alpaca settles the options itself."""
        try:
            r = requests.get("https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=1mo&interval=1d",
                             headers={"User-Agent": "Mozilla/5.0"}, timeout=10)
            j = r.json()["chart"]["result"][0]
            if day == self.now().date():
                m = j["meta"]
                t = dt.datetime.fromtimestamp(m["regularMarketTime"], ET)
                return float(m["regularMarketPrice"]) if t >= at(day, 16, 0) else None
            for t, c in zip(j["timestamp"], j["indicators"]["quote"][0]["close"]):
                if c and dt.datetime.fromtimestamp(t, ET).date() == day:
                    return round(float(c), 2)
        except Exception as e:
            print(f"SPX close lookup failed ({type(e).__name__})")
        return None


def parse(ts):
    return dt.datetime.fromisoformat(ts[:19] + "+00:00").astimezone(ET)


def price_now(api, symbol):
    """Live price: the last IEX trade, or the middle of the IEX quote if that trade is old."""
    s = api.snapshot(symbol)
    trade, quote = s.get("latestTrade") or {}, s.get("latestQuote") or {}
    now = api.now()
    if trade.get("p") and (now - parse(trade["t"])).total_seconds() < 60:
        return trade["p"]
    bid, ask = quote.get("bp") or 0, quote.get("ap") or 0
    if bid > 0 and ask > 0 and ask / bid - 1 < 0.005:
        return (bid + ask) / 2
    if trade.get("p") and (now - parse(trade["t"])).total_seconds() < 300:
        return trade["p"]
    raise RuntimeError(f"no fresh price for {symbol}")


def full_days(api, symbol, day, sessions):
    """The last LOOKBACK full trading days before `day`: open and all 78 five-minute closes."""
    prior = [d for d in sorted(sessions) if d < day and sessions[d][1].time() == dt.time(16)][-LOOKBACK:]
    raw = api.bars(symbol, "5Min", at(prior[0], 9, 30), at(prior[-1], 16, 0), "sip")
    by_day = {d: {} for d in prior}
    for b in raw:
        t = parse(b["t"])
        j = (t.hour * 60 + t.minute - 570) // 5
        if t.date() in by_day and 0 <= j < BARS:
            by_day[t.date()][j] = b
    out = []
    for d in prior:
        got = by_day[d]
        if len(got) < 60:
            raise RuntimeError(f"{symbol}: only {len(got)} price bars on {d}")
        closes, last = [], got[min(got)]["o"]
        for j in range(BARS):
            last = got[j]["c"] if j in got else last
            closes.append(last)
        out.append({"date": d, "open": got[min(got)]["o"], "close": closes})
    return out


def today_so_far(api, symbol, day, j):
    """(open, VWAP up to the close of bar j).

    The free data plan holds back full-market bars for 15 minutes, so the newest bars come from
    the IEX exchange, with their volume scaled up to full-market size.
    """
    start, end = at(day, 9, 30), bar_end(day, j)
    cut = min(end, api.now() - dt.timedelta(minutes=16))
    cut = start + dt.timedelta(minutes=5 * int((cut - start).total_seconds() // 300))
    keep = lambda rows, a, b: [x for x in rows if a <= parse(x["t"]) < b]
    sip = keep(api.bars(symbol, "5Min", start, cut - dt.timedelta(seconds=1), "sip"), start, cut) if cut > start else []
    if not sip:
        raise RuntimeError(f"{symbol}: no full-market prices for today yet")
    pv = sum(b["vw"] * b["v"] for b in sip)
    v = sum(b["v"] for b in sip)
    if cut < end:
        iex = keep(api.bars(symbol, "5Min", start, end - dt.timedelta(seconds=1), "iex"), start, end)
        old = sum(b["v"] for b in iex if parse(b["t"]) < cut)
        scale = v / old if old else 1
        for b in iex:
            if parse(b["t"]) >= cut:
                pv += b["vw"] * b["v"] * scale
                v += b["v"] * scale
    return sip[0]["o"], pv / v


# ---------------------------------------------------------------- output

LOG_DIR = os.environ.get("LOG_DIR", "logs")


def is_option(symbol):
    """An option contract code like SPY261223C00690000 (the shared Trio bot's trades)."""
    return len(symbol) > 15 and symbol[-9] in "CP" and symbol[-8:].isdigit()


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": "Night & Day v2 (paper)\n" + text}, timeout=10)
    except requests.RequestException:
        print("Telegram alert failed")  # never print the error itself: it holds the token


class Bot:
    def __init__(self, api, day, sessions):
        self.api, self.day, self.sessions = api, day, sessions
        self.ds = day.strftime("%Y%m%d")
        self.prev = max(d for d in sessions if d < day)
        self.history = None
        self.seen = {}          # orders read one by one: Alpaca's order list can lag behind them
        self.body = None        # body of today's 3:50 candle, once known

    def log(self, msg):
        now = self.api.now()
        line = f"{now.astimezone(PT):%H:%M:%S} PT  {msg}"
        print(line, flush=True)
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(f"{LOG_DIR}/bot-{self.day}.log", "a") as f:
            f.write(line + "\n")

    # ---- what already happened, read from Alpaca

    def mine(self):
        """This bot's orders, by client id. Goes back far enough to cover a long weekend."""
        since = at(self.prev, 0, 0) - dt.timedelta(days=5)
        out = {o["client_order_id"]: o for o in self.api.orders(since)
               if (o.get("client_order_id") or "").startswith(TAG + "-")}
        for cid, o in self.seen.items():   # Dec 30 2026: the list still showed 11 of 12 filled
            old = out.get(cid)
            if old is None or self.filled(o) > self.filled(old) or (
                    self.filled(o) == self.filled(old) and o["status"] in DONE):
                out[cid] = o
        return out

    def look(self, cid):
        """One order, read by its id, and remembered."""
        o = self.api.order(cid)
        if o:
            self.seen[cid] = o
        return o

    @staticmethod
    def filled(o):
        return int(float(o.get("filled_qty") or 0)) if o else 0

    # An order id is nd-DATE-day-UNIT-CHECK-open or nd-DATE-night-SYMBOL-open, and the orders that
    # close that trade have the same id with -close0, -close1, ... at the end.

    @staticmethod
    def exits(orders):
        """{base: [(shares, price, filled_at)]}: what closed each trade.

        The two QQQ units share one position. If a trade's own orders closed more than it had, the
        extra shares closed the other unit of that day, and count for it.
        """
        size, out, extra = {}, {}, []
        for k, o in orders.items():
            if k.endswith("-open") and Bot.filled(o):
                size[k[:-5]], out[k[:-5]] = Bot.filled(o), []
        for base, left in list(size.items()):
            own = [o for k, o in orders.items() if k.startswith(base + "-close") and Bot.filled(o)]
            for o in sorted(own, key=lambda o: o["filled_at"] or ""):
                q = min(Bot.filled(o), left)
                left -= q
                price = float(o["filled_avg_price"])
                if q:
                    out[base].append((q, price, o["filled_at"]))
                if Bot.filled(o) > q:
                    extra.append([base, Bot.filled(o) - q, price, o["filled_at"]])
            size[base] = left
        for base, q, price, when in extra:
            _, day, kind = base.split("-")[:3]
            for other in size:
                same = other.split("-")[1:3] == [day, kind] and all(
                    orders[other + "-open"][f] == orders[base + "-open"][f] for f in ("symbol", "side"))
                n = min(q, size[other]) if same else 0
                if n:
                    out[other].append((n, price, when))
                    size[other] -= n
                    q -= n
        return out

    def closed(self, orders, base):
        """Shares closed of the trade `base`."""
        return sum(q for q, _, _ in self.exits(orders).get(base, []))

    def open_trades(self, orders):
        """Trades not fully closed: [{base, kind, unit, side, symbol, qty, date}]."""
        out = []
        for cid, o in orders.items():
            if not cid.endswith("-open"):
                continue
            base = cid[:-5]
            left = self.filled(o) - self.closed(orders, base)
            if left > 0:
                p = cid.split("-")
                out.append({"base": base, "date": p[1], "kind": p[2], "unit": p[3], "symbol": o["symbol"],
                            "side": 1 if o["side"] == "buy" else -1, "qty": left})
        return out

    # ---- orders

    def send(self, symbol, side, qty, cid, tif="day", wait=60):
        """Sends an order once. A repeat of the same id finds the first one instead."""
        o = self.look(cid)
        if o is None:
            try:
                o = self.api.submit(symbol, side, qty, cid, tif)
            except ApiError as e:
                self.log(f"ORDER REFUSED {side} {qty} {symbol}: {e}")
                return None
            self.log(f"sent {side} {qty} {symbol} ({cid})")
            self.seen[cid] = o
        waited = 0
        while o["status"] not in DONE and waited < wait:
            self.api.sleep(1)
            waited += 1
            o = self.look(cid) or o
        return o

    def stop(self, o):
        """Cancels an order and waits until Alpaca says it is over, so its last fills are counted."""
        self.api.cancel(o["id"])
        for _ in range(10):
            self.api.sleep(1)
            o = self.look(o["client_order_id"]) or o
            if o["status"] in DONE:
                break
        return o

    def open(self, symbol, side, dollars, base, label):
        """Opens a trade at the market price. If Alpaca refuses the size, tries smaller ones."""
        price = price_now(self.api, symbol)
        o = None
        for part in (1, 0.9, 0.75):
            qty = int(dollars * part / price)
            if qty < 1:
                self.log(f"skip {label}: ${dollars * part:.0f} does not buy one share of {symbol}")
                return
            o = self.send(symbol, "buy" if side == 1 else "sell", qty, base + "-open")
            if o:
                break
        if o is None:
            telegram(f"Alpaca refused the {symbol} order ({label}). No trade.")
            return
        if o["status"] != "filled":
            o = self.stop(o)
        n, verb = self.filled(o), "Bought" if side == 1 else "Shorted"
        if n:
            self.log(f"{verb.upper()} {n} {symbol} at {float(o['filled_avg_price']):.3f}, price seen {price:.3f} [{label}]")
            telegram(f"{verb} {n} {symbol} at ${float(o['filled_avg_price']):.2f} ({label})")
        else:
            self.log(f"NOT FILLED: {label} {symbol}")

    def close(self, t):
        """Closes a trade and does not give up: tries again with a new order if one is not filled."""
        base, symbol, side = t["base"], t["symbol"], t["side"]
        for n in range(1, 6):
            orders = self.mine()
            held = max(self.api.positions().get(symbol, 0) * side, 0)
            left = min(self.filled(orders.get(base + "-open")) - self.closed(orders, base), held)
            if left < 1:
                break
            cid = f"{base}-close{n}"
            if cid in orders and orders[cid]["status"] in DONE:
                continue
            o = self.send(symbol, "sell" if side == 1 else "buy", left, cid)
            if o and o["status"] not in DONE and self.stop(o)["status"] not in DONE:
                self.log(f"{cid} could still fill: no further order for now")
                break
        r = self.trade_row(self.mine(), base)
        if not r and not self.api.positions().get(symbol, 0):
            self.log(f"WARNING: Alpaca holds no {symbol}, but the orders of [{base}] do not add up")
            return
        if not r:
            self.log(f"WARNING: {symbol} [{base}] is still open")
            telegram(f"Warning: could not close {symbol}. Check the account.")
            return
        self.log(f"CLOSED {r['qty']} {symbol} at {r['exit_price']:.3f}, P/L ${r['pnl']:.2f} [{base}]")
        telegram(f"Closed {r['qty']} {symbol} at ${r['exit_price']:.2f}: {'+' if r['pnl'] >= 0 else '-'}${abs(r['pnl']):.2f}")

    # ---- the plan

    def guard(self):
        """Stops if this is not the account set aside for this bot."""
        # The SPY Trio option bot shares this account: its options (SPY/XSP contracts) and its
        # orders (ids starting "ms") are expected and left alone.
        other = {s for s in set(self.api.positions()) - FUNDS if not is_option(s)}
        foreign = [o for o in self.api.orders(self.api.now() - dt.timedelta(days=30))
                   if not (o.get("client_order_id") or "").startswith((TAG + "-", "ms"))
                   and o["symbol"] not in FUNDS and not is_option(o["symbol"])]
        if other or foreign:
            raise SystemExit("STOPPED: this account is used by something else (other positions or orders found). "
                             "Use the keys of the paper account made for Night & Day.")

    def red(self, t, orders):
        """True if the hold is priced below what it was bought at, just before the open."""
        try:
            paid = float(orders[t["base"] + "-open"]["filled_avg_price"])
            now = price_now(self.api, t["symbol"])
        except Exception as e:  # no price: sell in the auction as usual
            self.log(f"no pre-open price for {t['symbol']} ({type(e).__name__}): selling at the open")
            return False
        if now < paid:
            self.log(f"{t['symbol']} is at {now:.2f} before the open, below the {paid:.2f} paid: "
                     f"selling {RED_WAIT_MIN} min after the open instead of in the auction")
            return True
        return False

    def sell_night(self):
        """Overnight hold: sell in the opening auction (on red mornings 5 min after the open),
        or at market if that did not work."""
        holds = [t for t in self.open_trades(self.mine()) if t["kind"] == "night" and t["date"] < self.ds]
        if not holds:
            return
        op = self.sessions[self.day][0]
        self.wait_until(op - dt.timedelta(minutes=4))   # look at the pre-open price as late as possible
        orders = self.mine()
        wait = []
        for t in holds:
            cid = t["base"] + "-close0"
            if self.api.now() < op - dt.timedelta(minutes=3) and self.api.order(cid) is None:
                if RED_WAIT and self.red(t, orders):
                    wait.append(t)
                    continue
                try:
                    self.api.submit(t["symbol"], "sell", t["qty"], cid, "opg")
                    self.log(f"sent sell-at-the-open for {t['qty']} {t['symbol']}")
                except ApiError as e:
                    self.log(f"opening order refused ({e}); will sell at market right after the open")
        self.wait_until(op + dt.timedelta(seconds=20))
        for t in holds:
            if t in wait:
                continue
            cid, waited = t["base"] + "-close0", 0
            o = self.look(cid)
            while o and o["status"] not in DONE and waited < 60:
                self.api.sleep(5)
                waited += 5
                o = self.look(cid)
            if o and o["status"] not in DONE:
                self.stop(o)
            self.close(t)
        if wait:
            # Done before the first QQQ check (10:00) and the SPY option buys, so no buying-power clash.
            self.wait_until(op + dt.timedelta(minutes=RED_WAIT_MIN, seconds=5))
            for t in wait:
                self.close(t)   # market order, retried until sold; warns if it can't

    def check(self, j):
        """One half-hour check of QQQ."""
        late = (self.api.now() - bar_end(self.day, j)).total_seconds()
        try:
            if self.history is None:
                self.history = full_days(self.api, DAY_FUND, self.day, self.sessions)
            day_open, vwap = today_so_far(self.api, DAY_FUND, self.day, j)
            price = price_now(self.api, DAY_FUND)
        except (RuntimeError, ApiError) as e:
            self.log(f"check skipped, {e}")
            return
        prev_close, move = self.history[-1]["close"][-1], usual_move(self.history, j)
        self.log(f"{DAY_FUND} {price:.3f} | open {day_open:.3f} | VWAP {vwap:.3f} | usual range "
                 f"{min(day_open, prev_close) * (1 - move):.3f} to {max(day_open, prev_close) * (1 + move):.3f}")
        if abs(day_open / prev_close - 1) > 0.4:
            self.log("open is over 40% from the last close, likely a split. No day trades today.")
            return
        orders = self.mine()
        held = {t["unit"]: t for t in self.open_trades(orders) if t["kind"] == "day" and t["date"] == self.ds}
        may_enter = j <= LAST_ENTRY and late <= MAX_ENTRY_DELAY
        plan = {}
        for u, mult in UNITS.items():
            trips = sum(1 for k in orders if k.startswith(f"{TAG}-{self.ds}-day-{u}-") and k.endswith("-open"))
            plan[u] = decide(held[u]["side"] if u in held else 0, price, vwap, day_open, prev_close, move, mult,
                             may_enter and trips < MAX_ROUND_TRIPS)
        # Close first: Alpaca does not hold a long and a short of one symbol at the same time.
        for u, (exit_now, _) in plan.items():
            if exit_now:
                self.close(held[u])
        for u, (_, new) in plan.items():
            if new:
                self.open(DAY_FUND, new, UNIT_SIZE * self.api.equity(),
                          f"{TAG}-{self.ds}-day-{u}-{j:02d}", UNIT_LABEL[u])

    def close_day(self):
        for t in self.open_trades(self.mine()):
            if t["kind"] == "day":
                self.close(t)

    def uptrend(self):
        rows = self.api.bars(TREND_FUND, "1Day", at(self.day, 0, 0) - dt.timedelta(days=330),
                             at(self.day, 0, 0) - dt.timedelta(seconds=1), "sip")
        closes = [b["c"] for b in rows][-(TREND_DAYS - 1):]
        if len(closes) < TREND_DAYS - 1:
            raise RuntimeError(f"only {len(closes)} days of {TREND_FUND} prices")
        price = price_now(self.api, TREND_FUND)
        avg = (sum(closes) + price) / TREND_DAYS
        self.log(f"{TREND_FUND} {price:.2f} vs 200-day average {avg:.2f}")
        return price > avg

    def night_gaps(self):
        """SMH's last overnight moves between full trading days, this morning's included."""
        days = [d for d in sorted(self.sessions) if d <= self.day
                and self.sessions[d][1].time() == dt.time(16)][-(NIGHT_GAPS + 1):]
        end = self.api.now() - dt.timedelta(minutes=16)
        rows = self.api.bars(NIGHT_1X, "5Min", at(days[0], 9, 30), end, "sip")
        first, last = {}, {}
        for b in rows:
            t = parse(b["t"])
            if 570 <= t.hour * 60 + t.minute < 960:
                first.setdefault(t.date(), b["o"])
                last[t.date()] = b["c"]
        if any(d not in first for d in days):
            raise RuntimeError(f"{NIGHT_1X}: prices are missing for some days")
        return [first[b] / last[a] - 1 for a, b in zip(days, days[1:])]

    # ---- the 3:50 PM ET candle

    def candle_350(self):
        """Body of today's 3:50 candle, or None if it can't be read. Waits up to 20 seconds for it."""
        while self.body is None:
            try:
                rows = self.api.bars("SPY", "1Min", at(self.day, 15, 50), at(self.day, 15, 50, 59), FEED)
            except ApiError as e:
                self.log(f"3:50 candle not read: {e}")
                return None
            rows = [b for b in rows if parse(b["t"]) == at(self.day, 15, 50)]
            if rows:
                b = rows[0]
                self.body = candle_body(b)
                name = {1: "strong up", -1: "strong down", 0: "not strong"}[strong(self.body)]
                self.log(f"3:50 candle ({FEED}): open {b['o']:.2f} high {b['h']:.2f} low {b['l']:.2f} "
                         f"close {b['c']:.2f}, body {self.body:+.0%}: {name}")
            elif self.api.now() >= at(self.day, 15, 51, 22):
                self.log("no 3:50 candle came through")
                return None
            else:
                self.api.sleep(2)
        return self.body

    def spx_orders(self, orders, ds=None):
        base = f"{TAG}-{ds or self.ds}-spx-"
        return [o for k, o in orders.items() if k.startswith(base)]

    def spx_level(self):
        """SPX now, from the prices of SPX calls and puts (call - put + strike)."""
        guess = price_now(self.api, "SPY") * 10.03
        mid = 5 * round(guess / 5)
        strikes = range(mid - 30, mid + 31, 5)
        q = self.api.option_quotes([spx_symbol(self.day, s, k) for k in strikes for s in (1, -1)])
        best = None
        for k in strikes:
            c, p = (q.get(spx_symbol(self.day, s, k)) for s in (1, -1))
            if c and p:
                diff = (sum(c) - sum(p)) / 2
                if best is None or abs(diff) < abs(best[1]):
                    best = k, diff
        if best is None:
            raise RuntimeError("no SPX option quotes")
        level = best[0] + best[1]
        if abs(level / guess - 1) > 0.01:
            raise RuntimeError(f"SPX level {level:.0f} does not fit SPY")
        return level

    def buy_spx(self):
        """Strong 3:50 candle: buy same-day SPX options in its direction. Held to settlement."""
        sent = self.spx_orders(self.mine())
        for o in sent:   # left behind by a run that was killed
            if o["status"] not in DONE:
                self.api.cancel(o["id"])
        if sent or self.api.now() >= at(self.day, 15, 52, 30):
            return
        side = strong(self.candle_350())
        if not side:
            return
        for n in range(3):   # a missing quote is usually momentary
            try:
                symbol = spx_symbol(self.day, side, spx_strike(side, self.spx_level()))
                quote = self.api.option_quotes([symbol]).get(symbol)
                if quote:
                    break
            except RuntimeError as e:
                if n == 2:
                    raise
                self.log(f"trying again: {e}")
            self.api.sleep(3)
        if not quote:
            self.log(f"no SPX trade: no quote for {symbol}")
            return
        bid, ask = quote
        if ask > (bid + ask) / 2 * (1 + SPX_MAX_SPREAD):
            self.log(f"no SPX trade: {symbol} quote too wide ({bid:.2f} / {ask:.2f})")
            return
        balance = self.api.start_equity()
        want = spx_contracts(balance, ask)
        if want < 1:
            self.log(f"no SPX trade: one {symbol} at {ask:.2f} costs over {SPX_ONE_LOT:.1%} of ${balance:,.0f}")
            return
        self.log(f"buying {want} {symbol}, bid {bid:.2f} ask {ask:.2f}")
        got, paid = 0, 0.0
        for n, extra in enumerate(SPX_LIMITS):
            if got >= want or self.api.now() >= at(self.day, 15, 53, 30):
                break
            price = spx_tick(ask + extra)
            if spx_contracts(balance, price) < 1:
                break
            cid = f"{TAG}-{self.ds}-spx-{n}"
            try:
                o = self.api.submit_limit(symbol, "buy", want - got, cid, price)
            except ApiError as e:
                o = self.api.order(cid)   # a repeat after a lost answer is refused, but the first one counts
                if o is None:
                    self.log(f"ORDER REFUSED buy {want - got} {symbol}: {e}")
                    telegram(f"Alpaca refused the SPX option order (3:50 candle). {got} bought.")
                    break
            waited = 0
            while o["status"] not in DONE and waited < SPX_WAIT:
                self.api.sleep(1)
                waited += 1
                o = self.api.order(cid) or o
            if o["status"] not in DONE:
                self.api.cancel(o["id"])
                for _ in range(5):   # it may still fill until the cancel is confirmed
                    self.api.sleep(1)
                    o = self.api.order(cid) or o
                    if o["status"] in DONE:
                        break
                else:
                    self.log(f"cancel of {cid} not confirmed: no further order")
                    got, paid = got + self.filled(o), paid + self.filled(o) * float(o["filled_avg_price"] or 0)
                    break
            got, paid = got + self.filled(o), paid + self.filled(o) * float(o["filled_avg_price"] or 0)
        if got:
            self.log(f"BOUGHT {got} {symbol} at {paid / got:.2f}, held to the 4:00 settlement [3:50 candle]")
            telegram(f"Bought {got} SPX {symbol[-8:-3].lstrip('0')} {'call' if side > 0 else 'put'} at "
                     f"${paid / got:.2f} (3:50 candle), held to the 1:00 PM PT close")
        else:
            self.log(f"NOT FILLED: {symbol} [3:50 candle]")

    def spx_cost(self):
        return sum(self.filled(o) * float(o["filled_avg_price"] or 0) * 100 for o in self.spx_orders(self.mine())
                   if self.filled(o))

    def spx_rows(self, orders, known):
        """Trade-log rows of settled SPX trades whose day is not in `known` yet."""
        rows = []
        for ds in sorted({k.split("-")[1] for k in orders if k.split("-")[2] == "spx"}):
            day = dt.datetime.strptime(ds, "%Y%m%d").date()
            fills = [o for o in self.spx_orders(orders, ds) if self.filled(o)]
            if not fills or str(day) in known or self.api.now() < at(day, 16, 0):
                continue
            close = self.api.spx_close(day)
            if close is None:
                self.log(f"the SPX close of {day} is not known yet: that trade is logged by a later run")
                continue
            symbol = fills[0]["symbol"]
            call, strike = symbol[-9] == "C", int(symbol[-8:]) / 1000
            n = sum(self.filled(o) for o in fills)
            entry = sum(self.filled(o) * float(o["filled_avg_price"]) for o in fills) / n
            value = max(close - strike if call else strike - close, 0)
            pnl = round(n * (value - entry) * 100, 2)
            name = f"{strike:g} {'call' if call else 'put'}"
            rows.append({"date": str(day), "symbol": f"SPXW {name} (3:50 candle)", "side": "long", "qty": n,
                         "entry_price": round(entry, 4), "exit_price": round(value, 4), "pnl": pnl})
            self.log(f"SETTLED {n} SPXW {name} at {value:.2f} (SPX close {close:.2f}), P/L ${pnl:.2f} before fees")
            telegram(f"SPX {name} settled at ${value:.2f}: {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}")
        return rows

    def wait_for_spx_close(self):
        """After an SPX trade: wait until its settlement price is known and steady, 15 minutes at most."""
        if not self.spx_cost():
            return
        self.wait_until(at(self.day, 16, 1))
        last = None
        while self.api.now() < at(self.day, 16, 15):
            now = self.api.spx_close(self.day)
            if now is not None and now == last:
                return
            last = now
            self.api.sleep(60)

    def buy_night(self):
        base = f"{TAG}-{self.ds}-night-"
        if any(k.startswith(base) for k in self.mine()):
            return
        if SKIP_350 and strong(self.candle_350()) > 0:
            self.log("strong up candle at 3:50: no chips tonight")
            telegram("No overnight chips tonight: strong up candle at 12:50 PM PT.")
            return
        if not self.uptrend():
            self.log("chips are below their 200-day average: staying in cash tonight")
            return
        single, triple = night_size(self.night_gaps())
        self.log(f"overnight size: {single:.2f}x {NIGHT_1X} + {triple:.2f}x {NIGHT_3X}")
        # Chips use all of the overnight margin, so an SPX trade's premium comes out of their size.
        equity = self.api.equity()
        equity = max(equity - self.spx_cost(), 0) if self.api.now() < at(self.day, 16, 0) else equity
        for symbol, size in ((NIGHT_1X, single), (NIGHT_3X, triple)):
            if size > 0:
                self.open(symbol, 1, size * equity, base + symbol, "overnight hold")

    # ---- records

    @staticmethod
    def trade_row(orders, base):
        b = orders.get(base + "-open")
        outs = Bot.exits(orders).get(base, [])
        q = Bot.filled(b)
        if not q or sum(n for n, _, _ in outs) < q:
            return None
        long = b["side"] == "buy"
        entry = float(b["filled_avg_price"])
        exit_ = sum(n * price for n, price, _ in outs) / q
        _, _, kind, unit = base.split("-")[:4]
        label = "overnight hold" if kind == "night" else UNIT_LABEL[unit]
        name = {"QQQ": "Nasdaq", "SMH": "chips", "SOXL": "3x chips"}[b["symbol"]]
        return {"date": str(max(parse(when) for _, _, when in outs).date()),
                "symbol": f"{b['symbol']} {name} {'up' if long else 'down'} ({label.capitalize()})",
                "side": "long" if long else "short", "qty": q, "entry_price": round(entry, 4),
                "exit_price": round(exit_, 4), "pnl": round(q * (exit_ - entry) * (1 if long else -1), 2)}

    def save_trades(self):
        """Rewrites the rows of the days Alpaca was asked about, and keeps older rows."""
        orders = self.mine()
        rows = [r for r in (self.trade_row(orders, k[:-5]) for k in orders if k.endswith("-open")) if r]
        path = f"{LOG_DIR}/trades.csv"
        cols = ["date", "symbol", "side", "qty", "entry_price", "exit_price", "pnl"]
        first = str(self.prev)
        rows = [r for r in rows if r["date"] >= first]
        old = []
        if os.path.exists(path):
            with open(path) as f:   # settled SPX trades have no closing order, so their rows are kept
                old = [r for r in csv.DictReader(f) if r["date"] < first or r["symbol"].startswith("SPXW")]
        rows += self.spx_rows(orders, {r["date"] for r in old if r["symbol"].startswith("SPXW")})
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerows(sorted(old + rows, key=lambda r: r["date"]))

    def next_run_ready(self):
        """True if the afternoon run has its machine and is waiting (or if there is no way to tell)."""
        ready = standby.running("afternoon")
        if ready is False:
            self.log("the next run has not started yet: carrying on")
        return ready is not False

    def wait_until(self, when):
        while True:
            left = (when - self.api.now()).total_seconds()
            if left <= 0:
                return
            self.api.sleep(min(left, 30))

    def run(self):
        """Works through what is left of today. Returns when the day or this run's time is over."""
        started = self.api.now()
        op, cl = self.sessions[self.day]
        if cl.time() != dt.time(16):
            self.log("early close today: no trades, and any overnight hold is kept until the next full day")
            return
        self.guard()
        if self.api.now() >= cl:
            self.log(f"the market has closed for today. Keys work, balance ${self.api.equity():,.2f}")
            self.save_trades()
            return
        self.log(f"start. Balance ${self.api.equity():,.2f}")
        self.wait_until(op - dt.timedelta(minutes=15))
        self.sell_night()
        for n, j in enumerate(CHECKS):
            due = bar_end(self.day, j) + dt.timedelta(seconds=5)
            following = bar_end(self.day, CHECKS[n + 1]) if n + 1 < len(CHECKS) else at(self.day, 15, 55)
            if self.api.now() >= following:
                continue
            ran = (due - started).total_seconds()
            if ran > MAX_RUN and (ran > HARD_RUN or self.next_run_ready()):
                self.save_trades()
                self.log("handing over to the next run")
                return
            self.wait_until(due)
            self.check(j)
        if SPX_350:
            self.wait_until(at(self.day, 15, 51, 2))
            try:
                self.buy_spx()
            except Exception as e:   # never let this stop the 3:55 sales and buys
                self.log(f"SPX trade stopped: {type(e).__name__} {e}")
                telegram("The SPX trade (3:50 candle) stopped with an error. Check the account for an SPX option.")
        self.wait_until(at(self.day, 15, 55))
        self.close_day()
        # The QQQ sale must be done before the overnight buy, or the two would share buying power.
        left = [t for t in self.open_trades(self.mine()) if t["kind"] == "day"]
        if left and self.api.positions().get(DAY_FUND, 0):
            self.log(f"WARNING: {DAY_FUND} day trade still open after the close attempt: no overnight hold tonight")
            telegram(f"No overnight hold tonight: the {DAY_FUND} day trade could not be closed. Check the account.")
        else:
            self.buy_night()
        self.wait_for_spx_close()
        self.save_trades()
        self.log(f"done for today. Balance ${self.api.equity():,.2f}")


def main():
    if not os.environ.get("APCA_API_KEY_ID") and not os.environ.get("APCA_API_SECRET_KEY"):
        print("No Alpaca keys yet. Add them as repository secrets (see README).")
        return
    api = Alpaca()
    today = api.now().date()
    sessions = api.calendar(today - dt.timedelta(days=45), today)
    if today not in sessions:
        print("market closed today (the keys work)")
        return
    try:
        Bot(api, today, sessions).run()
    except Exception as e:
        telegram(f"The bot stopped with an error: {type(e).__name__}. The next run picks up from Alpaca.")
        raise


if __name__ == "__main__":
    sys.exit(main())
