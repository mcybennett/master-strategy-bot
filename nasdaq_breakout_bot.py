"""Nasdaq breakout paper-trading bot (Alpaca PAPER account only). QQQ shares, long and short.

At the close of every 5-minute candle from 9:40 AM to 3:00 PM ET (6:40 AM to 12:00 PM PT) it buys
QQQ when all of these are true, and shorts it when all are true the other way round:
  1. the price is above its moving average, and that average is rising
  2. the candle closed above the high of the 8 candles before it
  3. the efficiency ratio is above 0.4 (the price moved in a clean line, not back and forth)
  4. the price is outside the noise band: the usual move by this time of day over the last 14 days
The stop is 2 average candle ranges away and never moves. Whatever is left is closed at 3:55 PM ET.

It needs a paper account of its OWN. It trades QQQ, and so does the Night & Day bot, and Alpaca
keeps one QQQ position per account, so the two would close each other's trades. It stops at once if
it finds anything it did not open itself.

The bot keeps no state. What it holds, and where the stop belongs, is read back from Alpaca's
orders, so a restart is safe.
"""
import csv
import datetime as dt
import os
import sys

import requests

import night_day_bot as nd
from night_day_bot import DONE, ET, PT, ApiError, at, bar_end, parse

SYMBOL = "QQQ"
TAG = "nq"
RISK = float(os.environ.get("NQ_RISK", "0.01"))   # share of the balance lost if the stop is hit
MAX_SIZE = 2.0 * nd.CUSHION       # most shares, times the balance (a normal margin account allows 2)
COST = 0.02                       # expected slippage a share each way, counted when sizing
AVERAGE = 50                      # exponential moving average, in candles
BREAKOUT = 8                      # candles whose high or low must be broken
ER_CANDLES, ER_MIN = 20, 0.4      # efficiency ratio
ATR_CANDLES, STOP_ATR = 14, 2.0   # average candle range, and how many of them to the stop
FIRST_CHECK, LAST_CHECK = 1, 65   # candle index: closes at 9:40 and 15:00 ET
OUT = (15, 55)
WARMUP_DAYS = 8                   # days of candles, so the averages have settled
MAX_ENTRY_DELAY = 60              # seconds after a candle's close in which a trade may still open
MAX_RUN = 285 * 60                # hand over to the next queued run after this long
FEED = os.environ.get("DATA_FEED", "iex")   # "sip" with Alpaca's paid data plan
LOG_DIR = os.environ.get("LOG_DIR", "logs/nasdaq")


# ---------------------------------------------------------------- strategy (no broker calls)

def ema(values, alpha):
    out = [values[0]]
    for v in values[1:]:
        out.append(out[-1] + alpha * (v - out[-1]))
    return out


def average_range(candles):
    ranges = [candles[0]["h"] - candles[0]["l"]]
    for a, b in zip(candles, candles[1:]):
        ranges.append(max(b["h"], a["c"]) - min(b["l"], a["c"]))
    return ema(ranges, 1 / ATR_CANDLES)[-1]


def efficiency(closes):
    """Distance covered over the last ER_CANDLES candles, divided by the path walked."""
    last = closes[-ER_CANDLES - 1:]
    path = sum(abs(b - a) for a, b in zip(last, last[1:]))
    return abs(last[-1] - last[0]) / path if path else 0.0


def signal(candles, day_open, prev_close, move):
    """1 buy, -1 short, 0 nothing. candles: oldest first, the last one has just closed."""
    closes = [b["c"] for b in candles]
    price, before = closes[-1], candles[-BREAKOUT - 1:-1]
    avg = ema(closes, 2 / (AVERAGE + 1))
    if efficiency(closes) <= ER_MIN:
        return 0
    if (price > max(b["h"] for b in before) and price > avg[-1] > avg[-2]
            and price > max(day_open, prev_close) * (1 + move)):
        return 1
    if (price < min(b["l"] for b in before) and price < avg[-1] < avg[-2]
            and price < min(day_open, prev_close) * (1 - move)):
        return -1
    return 0


def shares(balance, price, risk):
    return int(min(balance * RISK / (risk + 2 * COST), balance * MAX_SIZE / price))


# ---------------------------------------------------------------- Alpaca

class Alpaca(nd.Alpaca):
    def submit_stop(self, symbol, side, qty, client_id, stop):
        return self.call("POST", nd.TRADE_URL + "/v2/orders", json={
            "symbol": symbol, "side": side, "qty": str(qty), "type": "stop", "stop_price": f"{stop:.2f}",
            "time_in_force": "day", "client_order_id": client_id})


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      json={"chat_id": chat, "text": "Nasdaq breakout (paper)\n" + text}, timeout=10)
    except requests.RequestException:
        print("Telegram alert failed")  # never print the error itself: it holds the token


def minute(b):
    t = parse(b["t"])
    return t.hour * 60 + t.minute


def in_hours(rows):
    """Candles from 4:00 AM to 8:00 PM ET, as in the backtest."""
    return [b for b in rows if 240 <= minute(b) < 1200]


# An order id is nq-DATE-CANDLE-RISK-open, where RISK is the stop distance in hundredths of a cent.
# The orders that end that trade have the same start and finish in -stopN or -closeN.

class Bot:
    def __init__(self, api, day, sessions):
        self.api, self.day, self.sessions = api, day, sessions
        self.ds = day.strftime("%Y%m%d")
        self.before = sorted(d for d in sessions if d < day)
        self.history = self.older = None

    def log(self, msg):
        line = f"{self.api.now().astimezone(PT):%H:%M:%S} PT  {msg}"
        print(line, flush=True)
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(f"{LOG_DIR}/bot-{self.day}.log", "a") as f:
            f.write(line + "\n")

    # ---- what already happened, read from Alpaca

    def mine(self):
        since = at(self.before[-1], 0, 0) - dt.timedelta(days=5)
        return {o["client_order_id"]: o for o in self.api.orders(since)
                if (o.get("client_order_id") or "").startswith(TAG + "-")}

    @staticmethod
    def filled(o):
        return int(float(o.get("filled_qty") or 0)) if o else 0

    @staticmethod
    def exits(orders, base):
        return {k: o for k, o in orders.items() if k.startswith((base + "-stop", base + "-close"))}

    def left(self, orders, base):
        """Shares of the trade `base` still held."""
        return self.filled(orders.get(base + "-open")) - sum(map(self.filled, self.exits(orders, base).values()))

    def open_trades(self, orders):
        return [k[:-5] for k in orders if k.endswith("-open") and self.left(orders, k[:-5]) > 0]

    # ---- prices

    def load_history(self):
        """The usual moves of the last 14 full days, and the candles before today."""
        if self.history is None:
            self.history = nd.full_days(self.api, SYMBOL, self.day, self.sessions)
            first = self.before[-WARMUP_DAYS]
            rows = self.api.bars(SYMBOL, "5Min", at(first, 4, 0), at(self.before[-1], 20, 0), "sip")
            self.older = in_hours(rows)

    def prev_close(self):
        """The last regular candle of the day before (which may be a half day)."""
        d = self.before[-1]
        op, cl = self.sessions[d]
        return [b for b in self.older if op <= parse(b["t"]) < cl][-1]["c"]

    def today(self, j):
        """Today's candles, from 4:00 AM ET up to and including candle j.

        The free data plan holds back full-market prices for 15 minutes, so the newest candles come
        from the IEX exchange alone.
        """
        start, end = at(self.day, 4, 0), bar_end(self.day, j)
        cut = end
        if FEED != "sip":
            cut = self.api.now() - dt.timedelta(minutes=16)
            cut = min(end, start + dt.timedelta(minutes=5 * int((cut - start).total_seconds() // 300)))
        rows = self.api.bars(SYMBOL, "5Min", start, cut - dt.timedelta(seconds=1), "sip") if cut > start else []
        rows = [b for b in rows if parse(b["t"]) < cut]
        if cut < end:
            new = self.api.bars(SYMBOL, "5Min", cut, end - dt.timedelta(seconds=1), FEED)
            rows += [b for b in new if cut <= parse(b["t"]) < end]
        rows = in_hours(rows)
        if not rows or parse(rows[-1]["t"]) != end - dt.timedelta(minutes=5):
            raise RuntimeError("the newest candle is not there yet")
        return rows

    # ---- orders

    def send(self, cid, submit, wait=60):
        """Sends an order once: a repeat of the same id finds the first one instead."""
        o = self.api.order(cid)
        if o is None:
            try:
                o = submit()
            except ApiError as e:
                self.log(f"ORDER REFUSED {cid}: {e}")
                return None
        waited = 0
        while o["status"] not in DONE and waited < wait:
            self.api.sleep(1)
            waited += 1
            o = self.api.order(cid) or o
        return o

    def cancel(self, cid):
        """Cancels an order and waits until Alpaca says it is over, so its shares are free again."""
        for _ in range(20):
            o = self.api.order(cid)
            if o is None or o["status"] in DONE:
                return
            self.api.cancel(o["id"])
            self.api.sleep(1)
        self.log(f"WARNING: {cid} did not cancel")

    def enter(self, side, j, risk, price):
        qty = shares(self.api.equity(), price, risk)
        base = f"{TAG}-{self.ds}-{j:02d}-{round(risk * 10000)}"
        if qty < 1:
            self.log("signal, but the balance does not cover one share")
            return
        o = None
        for part in (1, 0.9, 0.75):   # Alpaca can refuse a size close to the margin limit
            n = int(qty * part)
            if n < 1:
                break
            o = self.send(base + "-open", lambda n=n: self.api.submit(
                SYMBOL, "buy" if side == 1 else "sell", n, base + "-open", "day"))
            if o:
                break
        if o is None:
            telegram("Alpaca refused the order. No trade.")
            return
        if o["status"] != "filled":
            self.cancel(base + "-open")
            o = self.api.order(base + "-open") or o
        n = self.filled(o)
        if not n:
            self.log("NOT FILLED: no trade")
            return
        paid = float(o["filled_avg_price"])
        verb = "Bought" if side == 1 else "Shorted"
        self.log(f"{verb.upper()} {n} {SYMBOL} at {paid:.3f}, stop {paid - side * risk:.2f} [{base}]")
        telegram(f"{verb} {n} {SYMBOL} at ${paid:.2f}, stop ${paid - side * risk:.2f}")
        self.protect(base)

    def protect(self, base):
        """Makes sure a held trade has its stop at Alpaca. Sells at market if a stop cannot be placed."""
        orders = self.mine()
        qty = self.left(orders, base)
        stops = {k: o for k, o in orders.items() if k.startswith(base + "-stop")}
        if qty < 1 or any(o["status"] not in DONE for o in stops.values()):
            return
        o = orders[base + "-open"]
        side = 1 if o["side"] == "buy" else -1
        stop = float(o["filled_avg_price"]) - side * int(base.split("-")[3]) / 10000
        cid = f"{base}-stop{len(stops) + 1}"
        try:
            self.api.submit_stop(SYMBOL, "sell" if side == 1 else "buy", qty, cid, stop)
        except ApiError as e:   # for example, the price is already past the stop
            self.log(f"stop refused ({e}): closing now")
            self.close(base)

    def close(self, base):
        """Closes what is left of a trade at the market price, and does not give up."""
        for n in range(1, 6):
            for k, o in self.exits(self.mine(), base).items():
                if o["status"] not in DONE:
                    self.cancel(k)
            orders = self.mine()
            opened = orders[base + "-open"]
            side = 1 if opened["side"] == "buy" else -1
            qty = min(self.left(orders, base), max(self.api.positions().get(SYMBOL, 0) * side, 0))
            if qty < 1:
                break
            cid = f"{base}-close{n}"
            if cid not in orders:
                self.send(cid, lambda: self.api.submit(SYMBOL, "sell" if side == 1 else "buy", qty, cid, "day"))
        row = self.trade_row(self.mine(), base)
        if row is None:
            self.log(f"WARNING: {base} is still open")
            telegram(f"Warning: could not close {SYMBOL}. Check the account.")
            return
        self.log(f"CLOSED {row['qty']} {SYMBOL} at {row['exit_price']:.3f}, P/L ${row['pnl']:.2f}")
        telegram(f"Closed {row['qty']} {SYMBOL} at ${row['exit_price']:.2f}: "
                 f"{'+' if row['pnl'] >= 0 else '-'}${abs(row['pnl']):.2f}")

    # ---- the plan

    def guard(self):
        """Stops if this account is used by anything else, such as KARP."""
        foreign = [o for o in self.api.orders(self.api.now() - dt.timedelta(days=30))
                   if not (o.get("client_order_id") or "").startswith(TAG + "-")]
        # An unexplained QQQ position counts too: this bot must know every share it holds.
        orders = self.mine()
        held = sum((1 if orders[b + "-open"]["side"] == "buy" else -1) * self.left(orders, b)
                   for b in self.open_trades(orders))
        positions = self.api.positions()
        if foreign or set(positions) - {SYMBOL} or positions.get(SYMBOL, 0) != held:
            raise SystemExit("STOPPED: this account holds or has traded something this bot did not open. "
                             "Give the Nasdaq breakout bot a paper account of its own.")

    def check(self, j):
        """The close of candle j."""
        orders = self.mine()
        held = self.open_trades(orders)
        if held:
            for base in held:
                self.protect(base)
            return
        if any(k.startswith(f"{TAG}-{self.ds}-{j:02d}-") for k in orders):
            return   # this candle was already traded, before a restart
        try:
            self.load_history()
            for n in range(10):   # the newest candle can take a few seconds to appear
                try:
                    rows = self.today(j)
                    break
                except RuntimeError:
                    if n == 9:
                        raise
                    self.api.sleep(2)
            day_open = next(b["o"] for b in rows if minute(b) >= 570)
            prev = self.prev_close()
        except (RuntimeError, ApiError, StopIteration, IndexError) as e:
            self.log(f"check skipped: {type(e).__name__} {e}")
            return
        if abs(day_open / prev - 1) > 0.4:
            self.log("the open is over 40% from the last close, likely a split. No trade.")
            return
        candles = self.older + rows
        side = signal(candles, day_open, prev, nd.usual_move(self.history, j))
        if not side:
            return
        price, risk = candles[-1]["c"], STOP_ATR * average_range(candles)
        late = (self.api.now() - bar_end(self.day, j)).total_seconds()
        self.log(f"SIGNAL {'up' if side == 1 else 'down'} at {price:.2f}, average range {risk / STOP_ATR:.3f}")
        if late > MAX_ENTRY_DELAY:
            self.log(f"{late:.0f} seconds late: skipped")
            return
        self.enter(side, j, risk, price)

    # ---- records

    @staticmethod
    def trade_row(orders, base):
        """One finished trade, or None if it is still open."""
        b, q = orders.get(base + "-open"), Bot.filled(orders.get(base + "-open"))
        outs = {k: o for k, o in Bot.exits(orders, base).items() if Bot.filled(o)}
        if not q or sum(map(Bot.filled, outs.values())) < q:
            return None
        side = 1 if b["side"] == "buy" else -1
        entry = float(b["filled_avg_price"])
        out = sum(Bot.filled(o) * float(o["filled_avg_price"]) for o in outs.values()) / q
        why = "Held to the close" if any("-close" in k for k in outs) else "Stopped out"
        return {"date": str(max(parse(o["filled_at"]) for o in outs.values()).date()),
                "symbol": f"{SYMBOL} shares ({why})", "side": "long" if side == 1 else "short", "qty": q,
                "entry_price": round(entry, 4), "exit_price": round(out, 4),
                "pnl": round(q * (out - entry) * side, 2)}

    def save_trades(self):
        """Rewrites the rows of the days Alpaca was asked about, and keeps older rows."""
        orders, first = self.mine(), str(self.before[-1])
        rows = [self.trade_row(orders, k[:-5]) for k in orders if k.endswith("-open")]
        rows = [r for r in rows if r and r["date"] >= first]
        path, old = f"{LOG_DIR}/trades.csv", []
        if os.path.exists(path):
            with open(path) as f:
                old = [r for r in csv.DictReader(f) if r["date"] < first]
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, ["date", "symbol", "side", "qty", "entry_price", "exit_price", "pnl"])
            w.writeheader()
            w.writerows(old + sorted(rows, key=lambda r: r["date"]))

    def wait_until(self, when):
        while (left := (when - self.api.now()).total_seconds()) > 0:
            self.api.sleep(min(left, 30))

    def close_all(self, old_only=False):
        for base in self.open_trades(self.mine()):
            if not old_only or base.split("-")[1] < self.ds:
                self.close(base)

    def run(self):
        """Works through what is left of today. Returns when the day or this run's time is over."""
        started = self.api.now()
        op, cl = self.sessions[self.day]
        self.guard()
        if started >= cl:
            self.log(f"the market has closed for today. Keys work, balance ${self.api.equity():,.2f}")
            self.save_trades()
            return
        self.log(f"start. Balance ${self.api.equity():,.2f}")
        self.wait_until(op + dt.timedelta(seconds=20))
        self.close_all(old_only=True)   # only if yesterday's close failed
        if cl.time() != dt.time(16):
            self.log("early close today: no trades")
            return
        out = at(self.day, *OUT)
        for j in range(FIRST_CHECK, 76):   # after the last entry candle it only looks after the stop
            due = bar_end(self.day, j) + dt.timedelta(seconds=5)
            if self.api.now() >= bar_end(self.day, j + 1):
                continue
            if (due - started).total_seconds() > MAX_RUN:
                self.save_trades()
                self.log("handing over to the next run")
                return
            self.wait_until(due)
            if j <= LAST_CHECK:
                self.check(j)
            else:
                for base in self.open_trades(self.mine()):
                    self.protect(base)
        self.wait_until(out)
        self.close_all()
        self.save_trades()
        self.log(f"done for today. Balance ${self.api.equity():,.2f}")


def main():
    if not os.environ.get("APCA_API_KEY_ID") or not os.environ.get("APCA_API_SECRET_KEY"):
        print("No keys yet. Add NQ_APCA_API_KEY_ID and NQ_APCA_API_SECRET_KEY as repository secrets (see README).")
        return
    api = Alpaca()
    today = api.now().astimezone(ET).date()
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
