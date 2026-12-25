"""10x Swing paper-trading bot (its own Alpaca PAPER account, never KARP's).

A long shot at $10,000 -> $100,000 in a year: a few big QQQ / SMH option spreads, one at a time.

Entry  Once a day, 15 minutes before the close. Up: the price and its 50-day average are above the
       200-day average, the fund closed below its 20-day average in the last 5 days, and it is now
       above yesterday's high. Down is the mirror image, with puts. If both funds signal, the one
       that moved more in 63 trading days goes first.
Spread The monthly expiry nearest 75 days out (60 to 95). Buy a strike between at the money and 4%
       beyond it; sell the nearest strike at least 5% of the fund's price further out that keeps the
       cost at or under a third of the width. Up to half the balance.
Exit   Every 15 minutes: sell at twice the cost or at half the cost (two checks in a row), 21 days
       before expiry, or when the account reaches $100,000.
End    No new trades at $100,000, below $2,500, or a year after the first trade.

The bot keeps no state of its own: what it holds and did is read back from Alpaca, so a restart
cannot confuse it. Order ids: sw-ENTRYDATE-openN and sw-ENTRYDATE-closeN.
"""
import csv
import datetime as dt
import os
import sys

import requests

# The Alpaca client (retries, clock, calendar, prices) is the one Night & Day already uses.
from night_day_bot import DATA_URL, ET, PT, TRADE_URL, Alpaca, ApiError, at, parse, price_now

FUNDS = ("QQQ", "SMH")
SIZE = 0.5                        # share of the balance in one trade
TAKE, STOP = 2.0, 0.5             # sell at these multiples of the cost
TARGET, FLOOR = 100_000, 2_500    # the plan ends at either
TARGET_FLAT = 0.97 * TARGET       # "reached" once in cash: selling can land a little under the mark
RUN_DAYS = 365                    # no new trades this long after the first one
FAST, SLOW, PULL, LOOK, MOVE = 50, 200, 20, 5, 63
DTE_MIN, DTE_MAX, DTE_WANT, DTE_EXIT = 60, 95, 75, 21
OTM_MAX, MIN_WIDTH, MAX_COST = 0.04, 0.05, 1 / 3
GIVE_UP = {"QQQ": 0.00025, "SMH": 0.0015}  # most paid over the middle price, share of the fund price
MAX_QTY = 25
MAX_LEG_SPREAD = 0.01             # skip strikes quoted wider than this share of the fund price
CHECK_MIN, BEFORE_CLOSE = 15, 15  # minutes
STEPS, STEP_WAIT = 3, 45          # price steps per order, seconds each
MAX_RUN = 285 * 60                # hand over to the next queued run after this long
TAG = "sw"
DONE = ("filled", "canceled", "expired", "rejected")
LOG_DIR = os.environ.get("LOG_DIR", "logs/swing")


# ---------------------------------------------------------------- strategy (no broker calls)

def signal(daily, price):
    """1 up, -1 down, 0 nothing. daily: [(high, low, close)] up to yesterday, oldest first."""
    if len(daily) < SLOW + LOOK:
        raise RuntimeError(f"only {len(daily)} days of prices")
    closes = [d[2] for d in daily]
    avg = lambda n: (sum(closes[-(n - 1):]) + price) / n
    fast, slow = avg(FAST), avg(SLOW)
    n = len(closes)
    gaps = [closes[k] - sum(closes[k - PULL + 1:k + 1]) / PULL for k in range(n - LOOK, n)]
    high, low = daily[-1][0], daily[-1][1]
    if price > slow and fast > slow and min(gaps) < 0 and price > high:
        return 1
    if price < slow and fast < slow and max(gaps) > 0 and price < low:
        return -1
    return 0


def third_friday(year, month):
    d = dt.date(year, month, 15)
    return d + dt.timedelta((4 - d.weekday()) % 7)


def pick_expiry(day):
    out = []
    for k in range(1, 6):
        m = day.month + k - 1
        e = third_friday(day.year + m // 12, m % 12 + 1)
        if DTE_MIN <= (e - day).days <= DTE_MAX:
            out.append(e)
    return min(out, key=lambda e: abs((e - day).days - DTE_WANT)) if out else None


def pick_spread(mids, up, price, budget):
    """(long strike, short strike, cost) using as much of the budget as possible, or None."""
    sg, best = 1 if up else -1, None
    ks = sorted(mids, key=lambda k: sg * k)
    for a in ks:
        if not -0.005 <= sg * (a / price - 1) <= OTM_MAX:
            continue
        for b in ks:
            width = sg * (b - a)
            if width < MIN_WIDTH * price:
                continue
            cost = mids[a] - mids[b]
            if 0.15 * width < cost <= MAX_COST * width:
                qty = int(budget // (cost * 100 * 1.03))
                if qty and (best is None or qty * cost > best[0] * 1.02):
                    best = (qty * cost, a, b, cost)
                break
    return best[1:] if best else None


# ---------------------------------------------------------------- Alpaca

class SwingAlpaca(Alpaca):
    def account(self):
        return self.call("GET", TRADE_URL + "/v2/account")

    def spread_orders(self, after):
        """Every order since `after`, oldest first, with the legs inside their order."""
        out, seen, start = [], set(), after.isoformat()
        while True:
            page = self.call("GET", TRADE_URL + "/v2/orders", params={
                "status": "all", "limit": 500, "after": start, "direction": "asc", "nested": "true"})
            new = [o for o in page if o["id"] not in seen]
            out += new
            seen.update(o["id"] for o in new)
            if len(page) < 500 or not new:
                return out
            start = page[-1]["submitted_at"]

    def daily(self, symbol, day):
        rows = self.bars(symbol, "1Day", at(day, 0, 0) - dt.timedelta(days=330),
                         at(day, 0, 0) - dt.timedelta(seconds=1), "sip")
        return [(b["h"], b["l"], b["c"]) for b in rows]

    def strikes(self, fund, expiry, up, price):
        """{strike: contract symbol}"""
        lo, hi = (0.96, 1.30) if up else (0.70, 1.04)
        out, token = {}, None
        while True:
            p = {"underlying_symbols": fund, "expiration_date": str(expiry), "status": "active",
                 "type": "call" if up else "put", "limit": 1000,
                 "strike_price_gte": f"{price * lo:.2f}", "strike_price_lte": f"{price * hi:.2f}"}
            if token:
                p["page_token"] = token
            j = self.call("GET", TRADE_URL + "/v2/options/contracts", params=p)
            out.update({float(c["strike_price"]): c["symbol"] for c in j.get("option_contracts") or []
                        if c.get("tradable") and str(c.get("multiplier")) == "100"})
            token = j.get("next_page_token")
            if not token:
                return out

    def quotes(self, symbols):
        """{contract: (bid, ask)}"""
        out = {}
        for i in range(0, len(symbols), 100):
            j = self.call("GET", DATA_URL + "/v1beta1/options/quotes/latest",
                          params={"symbols": ",".join(symbols[i:i + 100]), "feed": "indicative"})
            for s, q in (j.get("quotes") or {}).items():
                if q.get("ap", 0) > 0 and q["ap"] >= q.get("bp", 0):
                    out[s] = (q.get("bp", 0), q["ap"])
        return out

    def submit_spread(self, long, short, qty, opening, limit, client_id):
        """limit: dollars paid (opening) or received (closing) per share. Alpaca wants a credit below zero."""
        sides = (("buy", "buy_to_open"), ("sell", "sell_to_open")) if opening else \
                (("sell", "sell_to_close"), ("buy", "buy_to_close"))
        return self.call("POST", TRADE_URL + "/v2/orders", json={
            "order_class": "mleg", "qty": str(qty), "type": "limit", "time_in_force": "day",
            "limit_price": f"{limit if opening else -limit:.2f}", "client_order_id": client_id,
            "legs": [{"symbol": s, "ratio_qty": "1", "side": sd, "position_intent": i}
                     for s, (sd, i) in zip((long, short), sides)]})


# ---------------------------------------------------------------- output

def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": "10x Swing (paper)\n" + text}, timeout=10)
    except requests.RequestException:
        print("Telegram alert failed")  # never print the error itself: it holds the token


def strike(symbol):
    return int(symbol[-8:]) / 1000


def expiry_of(symbol):
    return dt.datetime.strptime(symbol[-15:-9], "%y%m%d").date()


class Trade:
    """One spread, put together from its orders."""

    def __init__(self, base, orders):
        self.base = base
        self.entered = dt.datetime.strptime(base.split("-")[1], "%Y%m%d").date()
        self.bought = self.sold = 0
        self.paid = self.got = 0.0     # dollars per share times contracts
        self.closed_on = None
        self.long = self.short = None
        self.unwound = False           # closed piece by piece after an early exercise
        for o in orders:
            q = int(float(o.get("filled_qty") or 0))
            if not q or not o.get("legs"):
                continue
            opening = "-open" in o["client_order_id"]
            leg = {l["side"]: l for l in o["legs"]}
            net = float(leg["buy"]["filled_avg_price"]) - float(leg["sell"]["filled_avg_price"])
            if opening:
                self.long, self.short = leg["buy"]["symbol"], leg["sell"]["symbol"]
                self.bought += q
                self.paid += q * net
            else:
                self.sold += q
                self.got -= q * net
                self.closed_on = parse(o["filled_at"] or o["updated_at"]).date()
        for o in orders:
            q = int(float(o.get("filled_qty") or 0))
            if "-unwind-" in o["client_order_id"] and q and self.long:
                self._unwound(o, q * (1 if o["side"] == "sell" else -1))
        self.left = 0 if self.unwound else self.bought - self.sold
        self.cost = self.paid / self.bought if self.bought else 0.0
        self.fund = self.long[:-15] if self.long else None

    def _unwound(self, o, sold):
        """Adds one closing order (shares or a single option) after an early exercise."""
        price = float(o["filled_avg_price"])
        if len(o["symbol"]) > 10:
            self.got += sold * price
        else:   # shares came or went at the strike of the option that was exercised
            self.got += sold * (price - strike(self.short)) / 100
        self.unwound, self.closed_on = True, parse(o["filled_at"] or o["updated_at"]).date()

    @property
    def up(self):
        return self.long[-9] == "C"

    @property
    def pnl(self):
        return 100 * (self.got - self.paid)

    def name(self):
        e = expiry_of(self.long)
        return (f"{self.fund} {strike(self.long):g}/{strike(self.short):g} "
                f"{'call' if self.up else 'put'} spread {e:%b} {e.year}")


# ---------------------------------------------------------------- the plan

class Bot:
    def __init__(self, api, day, sessions):
        self.api, self.day, self.sessions = api, day, sessions
        self.last = sessions[day][1] - dt.timedelta(minutes=BEFORE_CLOSE)
        self.before = 0     # what the previous price check said

    def log(self, msg):
        line = f"{self.api.now().astimezone(PT):%H:%M:%S} PT  {msg}"
        print(line, flush=True)
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(f"{LOG_DIR}/bot-{self.day}.log", "a") as f:
            f.write(line + "\n")

    def tell(self, msg):
        self.log(msg)
        telegram(msg)

    def wait_until(self, when):
        while (left := (when - self.api.now()).total_seconds()) > 0:
            self.api.sleep(min(left, 30))

    def trades(self):
        """All trades of the past year, oldest first."""
        by = {}
        for o in self.api.spread_orders(self.api.now() - dt.timedelta(days=RUN_DAYS + 60)):
            cid = o.get("client_order_id") or ""
            if cid.startswith(TAG + "-"):
                by.setdefault("-".join(cid.split("-")[:2]), []).append(o)
        return [t for t in (Trade(b, os_) for b, os_ in sorted(by.items())) if t.bought]

    def guard(self):
        """Stops if these are the keys of an account something else trades in, such as KARP's."""
        foreign = [o for o in self.api.spread_orders(self.api.now() - dt.timedelta(days=30))
                   if not (o.get("client_order_id") or "").startswith(TAG + "-")]
        mine = {s for t in self.trades() if t.left or t.unwound for s in (t.long, t.short)} | set(FUNDS)
        other = set(self.api.positions()) - mine
        if foreign or other:
            raise SystemExit("STOPPED: another bot or person trades in this account. "
                             "10x Swing needs the keys of its own paper account.")
        if int(self.api.account().get("options_trading_level") or 0) < 3:
            raise SystemExit("STOPPED: this paper account needs options Level 3 (spreads).")

    # ---- orders

    def work(self, long, short, qty, opening, prices, base):
        """Tries each limit price in turn. Returns the number of spreads filled."""
        word = "open" if opening else "close"
        used = sum(1 for o in self.api.spread_orders(self.api.now() - dt.timedelta(days=RUN_DAYS + 60))
                   if (o.get("client_order_id") or "").startswith(f"{base}-{word}"))
        done = 0
        for n, limit in enumerate(prices):
            cid = f"{base}-{word}{used + n}"
            try:
                o = self.api.submit_spread(long, short, qty - done, opening, limit, cid)
            except ApiError as e:
                self.tell(f"Alpaca refused the order ({word} {qty - done} x {long}/{short} at ${limit:.2f}): {e}")
                return done
            waited = 0
            while o["status"] not in DONE and waited < STEP_WAIT:
                self.api.sleep(3)
                waited += 3
                o = self.api.order(cid) or o
            if o["status"] not in DONE:
                self.api.cancel(o["id"])
                # The next order may only go out once this one is certainly dead, or both could fill.
                for _ in range(20):
                    self.api.sleep(1)
                    o = self.api.order(cid) or o
                    if o["status"] in DONE:
                        break
                else:
                    self.tell("Alpaca has not confirmed a cancel. No more orders until the next check.")
                    return done + int(float(o.get("filled_qty") or 0))
            done += int(float(o.get("filled_qty") or 0))
            self.log(f"{word} {qty} x {long}/{short} at ${limit:.2f}: {done} filled")
            if done >= qty:
                break
        return done

    def quote(self, long, short):
        """(bid, middle, ask) of the spread, or None."""
        q = self.api.quotes([long, short])
        if long not in q or short not in q:
            return None
        (lb, la), (sb, sa) = q[long], q[short]
        width = abs(strike(short) - strike(long))
        keep = lambda v: max(0.0, min(width, v))
        return keep(lb - sa), keep((lb + la - sb - sa) / 2), keep(la - sb)

    # ---- exits

    def check_exit(self, t, last):
        """One price check of the open spread. True if it was sold."""
        days = (expiry_of(t.long) - self.day).days
        q = self.quote(t.long, t.short)
        if q is None:
            self.before = 0
            self.log(f"no quote for {t.name()}, check skipped")
            return False
        bid, mid, ask = q
        usable = ask - bid <= t.cost   # a very wide quote says little about what the spread is worth
        hit = 0 if not usable else 1 if mid >= TAKE * t.cost else -1 if mid <= STOP * t.cost else 0
        twice, self.before = hit and hit == self.before, hit
        self.log(f"{t.left} x {t.name()}: worth ${mid:.2f} (bid {bid:.2f}, ask {ask:.2f}), paid ${t.cost:.2f}, "
                 f"{days} days left")
        why = None
        if twice:
            why = "it doubled" if hit > 0 else "it lost half its value"
        elif last and days <= DTE_EXIT:
            why = f"{days} days to expiry"
        elif usable and float(self.api.account()["cash"]) + 100 * t.left * mid >= TARGET:
            why = f"the account reached ${TARGET:,}"
        if not why:
            return False
        if bid < 0.01:
            self.log(f"wants to sell ({why}) but nobody is bidding; trying again at the next check")
            return False
        prices = [round(max(mid - (mid - bid) * k / STEPS, 0.01), 2) for k in range(STEPS + 1)]
        self.work(t.long, t.short, t.left, False, prices, t.base)
        now = next(x for x in self.trades() if x.base == t.base)
        if now.left:
            self.tell(f"Could not sell all of {t.name()} ({why}): {now.left} left. Trying again at the next check.")
            return False
        self.tell(f"Sold {now.bought} x {t.name()} at ${now.got / now.sold:.2f}, paid ${now.cost:.2f} ({why}): "
                  f"{'+' if now.pnl >= 0 else '-'}${abs(now.pnl):,.0f}. Balance ${self.balance():,.0f}")
        return True

    def assigned(self, t):
        """The short option was exercised early: shares appeared. Close the shares and what is left."""
        if not self.api.positions().get(t.fund) and not t.unwound:
            return False
        self.tell(f"The {t.fund} option sold in {t.name()} was exercised early. Closing everything in this trade.")
        for symbol in (t.fund, t.short, t.long):   # the short option before the long one that covers it
            n = self.api.positions().get(symbol, 0)
            if n:
                cid = f"{t.base}-unwind-{symbol}-{self.api.now():%m%d%H%M}"
                try:
                    self.api.submit(symbol, "sell" if n > 0 else "buy", abs(n), cid, "day")
                    self.api.sleep(10)
                except ApiError as e:
                    self.tell(f"Could not close {symbol}: {e}. Trying again at the next check.")
        return True

    # ---- entry

    def balance(self):
        return float(self.api.account()["equity"])

    def finished(self, trades):
        """Why the plan is over, or None. Only asked while in cash."""
        b = self.balance()
        if b >= TARGET_FLAT:
            return f"the account reached its goal: ${b:,.0f}"
        if b < FLOOR:
            return f"the account is under ${FLOOR:,}: ${b:,.0f}"
        if trades and (self.day - trades[0].entered).days >= RUN_DAYS:
            return f"the year is over: ${b:,.0f}"
        return None

    def enter(self):
        found = []
        for fund in FUNDS:
            daily, price = self.api.daily(fund, self.day), price_now(self.api, fund)
            s = signal(daily, price)
            self.log(f"{fund} {price:.2f}: {('no signal', 'UP signal', 'DOWN signal')[s]}")
            if s:
                found.append((abs(price / daily[-MOVE][2] - 1), fund, s > 0, price))
        for _, fund, up, price in sorted(found, reverse=True):
            if self.buy(fund, up, price):
                return

    def buy(self, fund, up, price):
        expiry = pick_expiry(self.day)
        if not expiry:
            self.log("no monthly expiry in range")
            return False
        chain = self.api.strikes(fund, expiry, up, price)
        if not chain:                       # a holiday Friday: that month expires on Thursday
            expiry -= dt.timedelta(days=1)
            chain = self.api.strikes(fund, expiry, up, price)
        quotes = self.api.quotes(list(chain.values()))
        mids = {k: sum(quotes[s]) / 2 for k, s in chain.items()
                if s in quotes and quotes[s][0] > 0 and quotes[s][1] - quotes[s][0] <= MAX_LEG_SPREAD * price}
        budget = SIZE * self.balance()
        best = pick_spread(mids, up, price, budget)
        if not best:
            self.log(f"{fund}: no spread fits a ${budget:,.0f} trade ({len(mids)} strikes quoted for {expiry})")
            return False
        a, b, mid = best
        _, _, ask = self.quote(chain[a], chain[b]) or (0, 0, mid)
        most = max(min(ask, mid + GIVE_UP[fund] * price), mid)
        qty = min(int(budget // (most * 100)), MAX_QTY)
        if qty < 1:
            self.log(f"{fund}: one {a:g}/{b:g} spread costs ${most * 100:,.0f}, over the ${budget:,.0f} limit")
            return False
        prices = [round(mid + (most - mid) * k / STEPS, 2) for k in range(STEPS + 1)]
        base = f"{TAG}-{self.day:%Y%m%d}"
        got = self.work(chain[a], chain[b], qty, True, prices, base)
        if not got:
            self.tell(f"{fund} {a:g}/{b:g} {'call' if up else 'put'} spread did not fill at up to ${most:.2f}. "
                      "No trade today.")
            return True                     # one try a day; tomorrow needs a fresh signal
        t = next(x for x in self.trades() if x.base == base)
        self.tell(f"Bought {t.bought} x {t.name()} at ${t.cost:.2f} (${100 * t.paid:,.0f}). "
                  f"Sells at ${TAKE * t.cost:.2f} or ${STOP * t.cost:.2f}.")
        return True

    # ---- records

    def save(self):
        """Rewrites trades.csv from Alpaca's own orders."""
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(f"{LOG_DIR}/trades.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["date", "symbol", "side", "qty", "entry_price", "exit_price", "pnl"])
            for t in self.trades():
                if t.closed_on and not t.left:
                    w.writerow([t.closed_on, f"{t.name()} bought {t.entered:%b} {t.entered.day} ({t.fund} swing)",
                                "long", t.bought, round(t.cost, 4), round(t.got / t.bought, 4), round(t.pnl, 2)])

    def run(self):
        started = self.api.now()
        self.guard()
        if started >= self.last + dt.timedelta(minutes=10):
            self.save()
            self.log(f"today's work is over. Keys work, balance ${self.balance():,.2f}")
            return
        opened = self.sessions[self.day][0]
        when = opened + dt.timedelta(minutes=CHECK_MIN)
        while when < started - dt.timedelta(minutes=1):
            when += dt.timedelta(minutes=CHECK_MIN)
        when = min(when, self.last)
        while True:
            trades = self.trades()
            now = self.api.positions()
            held = next((t for t in trades if t.left > 0 or
                         t.unwound and any(now.get(s) for s in (t.fund, t.long, t.short))), None)
            if not held:
                if why := self.finished(trades):
                    self.log(f"the plan is over, {why}. No new trades.")
                    self.save()
                    return
                when = self.last            # in cash there is nothing to watch until the entry check
            if (when - started).total_seconds() > MAX_RUN:
                self.save()
                self.log("handing over to the next run")
                return
            self.wait_until(when)
            last = when >= self.last
            try:
                if held:
                    if not self.assigned(held):
                        self.check_exit(held, last)
                elif not any(t.closed_on == self.day or t.entered == self.day for t in trades):
                    self.enter()
            except (ApiError, RuntimeError) as e:   # a bad price or a busy server: the next check tries again
                self.before = 0
                self.log(f"check failed: {e}")
            if last:
                break
            when = min(when + dt.timedelta(minutes=CHECK_MIN), self.last)
            while when < self.api.now():
                when += dt.timedelta(minutes=CHECK_MIN)
            when = min(when, self.last)
        self.save()
        self.log(f"done for today. Balance ${self.balance():,.2f}")


def main():
    if not os.environ.get("APCA_API_KEY_ID") or not os.environ.get("APCA_API_SECRET_KEY"):
        print("No keys yet: add SWING_APCA_API_KEY_ID and SWING_APCA_API_SECRET_KEY as repository secrets.")
        return
    api = SwingAlpaca()
    today = api.now().astimezone(ET).date()
    sessions = api.calendar(today, today)
    if today not in sessions:
        Bot(api, today, {today: (at(today, 9, 30), at(today, 16, 0))}).guard()
        a = api.account()
        print(f"Market closed today. Keys work: account ending {a['account_number'][-4:]}, "
              f"balance ${float(a['equity']):,.2f}, options Level {a['options_trading_level']}.")
        return
    try:
        Bot(api, today, sessions).run()
    except Exception as e:
        telegram(f"The bot stopped with an error: {type(e).__name__}. The next run picks up from Alpaca.")
        raise


if __name__ == "__main__":
    sys.exit(main())
