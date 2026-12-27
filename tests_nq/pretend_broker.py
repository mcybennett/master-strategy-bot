"""A pretend Alpaca: minute prices from a table, its own clock, orders and account."""
import datetime as dt
import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import nasdaq_breakout_bot as nq  # noqa: E402

UTC = dt.timezone.utc


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class PretendBroker(nq.Alpaca):
    """prices: {feed: {date: rows}}, rows[m] = (open, high, low, close) of minute m after 4 AM ET (NaN = none)."""

    def __init__(self, prices, sessions, cash=10000.0):
        self.prices, self.sessions, self.cash = prices, sessions, cash
        self.shares, self.book, self.clock, self.seen = {}, [], None, None
        self.refuse_above = None    # refuses market orders with more shares than this
        self.refuse_stops = False
        self.half_fill = False      # the next market order fills by half and then hangs
        self.cache = {}

    def now(self):
        return self.clock

    def spot(self, when=None):
        when = when or self.clock
        rows = self.prices["sip"][when.date()]
        m = when.hour * 60 + when.minute - 240
        while m < len(rows) and math.isnan(rows[m][0]):
            m += 1
        return float(rows[min(m, len(rows) - 1)][0])

    def sleep(self, seconds):
        """Moves the clock and triggers resting stops minute by minute."""
        end = self.clock + dt.timedelta(seconds=seconds)
        live = [o for o in self.book if o["type"] == "stop" and o["status"] == "new"]
        if live:
            t = self.clock.replace(second=0, microsecond=0)
            while t <= end:
                if self.seen is None or t > self.seen:
                    self._stops(t)
                    self.seen = t
                t += dt.timedelta(minutes=1)
        self.clock = end

    def _stops(self, t):
        rows, m = self.prices["sip"][t.date()], t.hour * 60 + t.minute - 240
        if not 330 <= m < 720 or math.isnan(rows[m][0]):
            return
        op, hi, lo = (float(x) for x in rows[m][:3])
        for o in self.book:
            if o["type"] != "stop" or o["status"] != "new":
                continue
            stop, sell = float(o["exact"]), o["side"] == "sell"
            if (lo <= stop) if sell else (hi >= stop):
                fresh = o["minute"] == t   # placed during this minute: it cannot fill at its open
                past = (op <= stop) if sell else (op >= stop)
                self._fill(o, op if past and not fresh else stop, int(o["qty"]), t)

    def _fill(self, o, price, qty, when):
        sign = 1 if o["side"] == "buy" else -1
        self.cash -= sign * qty * price
        self.shares["QQQ"] = self.shares.get("QQQ", 0) + sign * qty
        if not self.shares["QQQ"]:
            del self.shares["QQQ"]
        o.update(filled_qty=str(qty), filled_avg_price=str(price), filled_at=iso(when),
                 status="filled" if qty == int(o["qty"]) else "partially_filled")

    def equity(self):
        return self.cash + self.shares.get("QQQ", 0) * self.spot()

    def positions(self):
        return dict(self.shares)

    def orders(self, after):
        return [dict(o) for o in self.book if nq.parse(o["submitted_at"]) > after]

    def order(self, client_id):
        return next((dict(o) for o in self.book if o["client_order_id"] == client_id), None)

    def _add(self, **k):
        assert self.order(k["client_order_id"]) is None, "order id used twice"
        o = dict(id=str(len(self.book)), submitted_at=iso(self.clock), filled_qty="0", filled_avg_price=None,
                 filled_at=None, status="new", minute=self.clock.replace(second=0, microsecond=0), **k)
        self.book.append(o)
        return o

    def submit(self, symbol, side, qty, client_id, tif):
        if self.refuse_above and qty > self.refuse_above:
            raise nq.ApiError(403, "insufficient buying power")
        self.sleep(0)
        held, sign = self.shares.get("QQQ", 0), 1 if side == "buy" else -1
        resting = [o for o in self.book if o["type"] == "stop" and o["status"] == "new"]
        if held and held * sign < 0 and resting:
            raise nq.ApiError(403, "shares are held for another order")
        o = self._add(symbol=symbol, side=side, qty=str(qty), client_order_id=client_id, type="market")
        part, self.half_fill = self.half_fill, False
        self._fill(o, self.spot(), qty // 2 if part else qty, self.clock)
        return dict(o)

    def submit_stop(self, symbol, side, qty, client_id, stop):
        if self.refuse_stops:
            raise nq.ApiError(422, "stop price is past the market")
        self.sleep(0)
        o = self._add(symbol=symbol, side=side, qty=str(qty), client_order_id=client_id, type="stop", exact=stop)
        # The rest of the minute in which it was placed.
        self.seen = o["minute"] - dt.timedelta(minutes=1)
        self.sleep(0)
        return dict(o)

    def cancel(self, order_id):
        o = self.book[int(order_id)]
        if o["status"] not in nq.DONE:
            o["status"] = "canceled"

    def day_candles(self, feed, day):
        """5-minute candles of one day, built from the minutes."""
        if (feed, day) not in self.cache:
            out = []
            rows = self.prices[feed].get(day, [])
            for m in range(0, len(rows), 5):
                r = [x for x in rows[m:m + 5] if not math.isnan(x[0])]
                if r:
                    out.append(dict(t=iso(nq.at(day, 4, 0) + dt.timedelta(minutes=m)), o=float(r[0][0]),
                                    h=float(max(x[1] for x in r)), l=float(min(x[2] for x in r)), c=float(r[-1][3])))
            self.cache[feed, day] = out
        return self.cache[feed, day]

    def bars(self, symbol, timeframe, start, end, feed):
        if feed == "sip" and end.date() == self.clock.date() and nq.FEED != "sip":
            assert end <= self.clock - dt.timedelta(minutes=15), "the free plan refuses this"
        assert end <= self.clock, "asked for the future"
        out, d = [], start.date()
        while d <= end.date():
            out += [b for b in self.day_candles(feed, d) if start <= nq.parse(b["t"]) <= end]
            d += dt.timedelta(days=1)
        return out
