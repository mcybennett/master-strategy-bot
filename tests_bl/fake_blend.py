"""A pretend Alpaca for the Blend bot: prices from tables, its own clock and account."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import blend_bot as bl  # noqa: E402
import night_day_bot as nd  # noqa: E402

UTC = dt.timezone.utc


class Fake(bl.Broker):
    """five: {symbol: {date: {bar: dict(o, h, l, c, v)}}} (5-minute), daily: {symbol: [(date, close)]}."""

    def __init__(self, five, daily, sessions, cash=10000.0):
        self.five, self.daily, self.sessions = five, daily, sessions
        self.cash, self.pos, self.book, self.clock = cash, {}, {}, None
        self.refuse, self.unfilled, self.down, self.margin = [], [], set(), 0.0

    def now(self):
        return self.clock

    def sleep(self, s):
        self.clock += dt.timedelta(seconds=s)

    def _bar(self):
        return (self.clock.hour * 60 + self.clock.minute - 570) // 5

    def last(self, s):
        """The close of the last finished bar."""
        day, j = self.five[s][self.clock.date()], self._bar() - 1
        while j >= 0 and j not in day:
            j -= 1
        return day[j]["c"] if j >= 0 else day[0]["o"]

    def snapshot(self, s):
        return {"latestTrade": {"p": self.last(s), "t": self.clock.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}}

    def equity(self):
        return self.cash + sum(q * self.last(s) for s, q in self.pos.items())

    def account(self):
        return {"equity": str(self.equity())}

    def holdings(self):
        return {s: (q, q * self.last(s)) for s, q in self.pos.items()}

    def closes(self, s, day):
        if s in self.down:
            raise nd.ApiError(500, "down")
        return [x for x in self.daily[s] if x[0] < day]

    def bars(self, s, timeframe, start, end, feed):
        limit = self.clock - dt.timedelta(minutes=15) if feed == "sip" else self.clock
        assert end <= limit, "asked for prices the free plan does not give yet"
        out = []
        for d, day in self.five[s].items():
            if start.date() <= d <= end.date():
                for j, b in sorted(day.items()):
                    t = nd.at(d, 9, 30) + dt.timedelta(minutes=5 * j)
                    if start <= t <= end and t + dt.timedelta(minutes=5) <= self.clock:
                        out.append({**b, "vw": b.get("vw", (b["h"] + b["l"] + b["c"]) / 3),
                                    "t": t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return out * (5 if timeframe == "1Min" else 1)

    def order(self, cid):
        return dict(self.book[cid]) if cid in self.book else None

    def submit_part(self, s, side, qty, cid):
        assert cid not in self.book, "same order sent twice"
        assert nd.at(self.clock.date(), 9, 30) <= self.clock < nd.at(self.clock.date(), 16, 0)
        if self.refuse and self.refuse.pop(0):
            raise nd.ApiError(403, "insufficient buying power")
        qty = int(qty * 10000 + 1e-6) / 10000
        fill = 0 if self.unfilled and self.unfilled.pop(0) else qty
        p = self.five[s][self.clock.date()].get(self._bar(), {"o": self.last(s)})["o"]
        sign = 1 if side == "buy" else -1
        self.cash -= sign * fill * p
        self.pos[s] = self.pos.get(s, 0) + sign * fill
        assert self.pos[s] > -1e-6, "sold shares it did not have"
        if self.pos[s] < 1e-6:
            del self.pos[s]
        self.margin = max(self.margin, sum(q * self.last(x) * (.75 if x in ("TQQQ", "SQQQ") else .5)
                                           for x, q in self.pos.items()) / self.equity())
        self.book[cid] = {"client_order_id": cid, "symbol": s, "side": side, "qty": qty, "filled_qty": str(fill),
                          "filled_avg_price": str(p), "status": "filled" if fill else "canceled", "at": self.clock}
        return dict(self.book[cid])
