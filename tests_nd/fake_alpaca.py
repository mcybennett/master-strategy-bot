"""A pretend Alpaca: same calls as the real client, prices from a table, its own clock and account."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import night_day_bot as nd  # noqa: E402

UTC = dt.timezone.utc


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeAlpaca(nd.Alpaca):
    """prices: {symbol: {date: {bar: dict(o, c, v, vw)}}}, daily: {symbol: {date: close}}."""

    def __init__(self, prices, daily, sessions, cash=10000.0):
        self.prices, self.daily, self.sessions = prices, daily, sessions
        self.cash, self.pos, self.book, self.clock = cash, {}, [], None
        self.fail_fills = 0        # the next N market orders stay unfilled
        self.partial_next = False  # the next market order fills by half
        self.refuse_opg = False
        self.max_margin = 0.0
        self.refuse_above = None   # refuses day orders with more shares than this

    def now(self):
        return self.clock

    def sleep(self, seconds):
        self.clock += dt.timedelta(seconds=seconds)
        self._auction()

    def _bar(self, symbol, when=None):
        when = when or self.clock
        j = (when.hour * 60 + when.minute - 570) // 5
        return self.prices[symbol][when.date()], j

    def _fill_price(self, symbol):
        day, j = self._bar(symbol)
        return day[max(0, min(j, 77))]["o"]

    def last(self, symbol):
        """Last price seen by now: the close of the bar that just ended."""
        day, j = self._bar(symbol)
        return day[min(j, 78) - 1]["c"] if j > 0 else day[0]["o"]

    def _auction(self):
        for o in self.book:
            if o["time_in_force"] == "opg" and o["status"] == "new":
                op = self.sessions[self.clock.date()][0]
                if self.clock >= op:
                    self._fill(o, self.prices[o["symbol"]][self.clock.date()][0]["o"], int(o["qty"]))

    def _fill(self, o, price, qty):
        sign = 1 if o["side"] == "buy" else -1
        self.cash -= sign * qty * price
        self.pos[o["symbol"]] = self.pos.get(o["symbol"], 0) + sign * qty
        assert self.pos[o["symbol"]] >= 0 or o["symbol"] == "QQQ", "sold shares it did not have"
        if not self.pos[o["symbol"]]:
            del self.pos[o["symbol"]]
        o.update(filled_qty=str(qty), filled_avg_price=str(price), filled_at=iso(self.clock),
                 status="filled" if qty == int(o["qty"]) else "partially_filled")
        need = {"SOXL": 0.75}  # share of a position Alpaca wants as margin; 50% for the rest
        margin = sum(abs(q) * self.last(s) * need.get(s, 0.5) for s, q in self.pos.items())
        self.max_margin = max(self.max_margin, margin / max(self.equity(), 1))

    def equity(self):
        return self.cash + sum(q * self.last(s) for s, q in self.pos.items())

    def positions(self):
        return dict(self.pos)

    def orders(self, after):
        return [dict(o) for o in self.book if nd.parse(o["submitted_at"]) > after]

    def order(self, client_id):
        return next((dict(o) for o in self.book if o["client_order_id"] == client_id), None)

    def submit(self, symbol, side, qty, client_id, tif):
        assert self.order(client_id) is None, "same order sent twice"
        if tif == "opg" and self.refuse_opg:
            raise nd.ApiError(422, "opg refused")
        if self.refuse_above and qty > self.refuse_above:
            raise nd.ApiError(403, "insufficient buying power")
        o = {"id": str(len(self.book)), "client_order_id": client_id, "symbol": symbol, "side": side,
             "qty": str(qty), "time_in_force": tif, "status": "new", "filled_qty": "0",
             "filled_avg_price": None, "filled_at": None, "submitted_at": iso(self.clock)}
        self.book.append(o)
        if tif == "day":
            if self.fail_fills:
                self.fail_fills -= 1
            elif self.partial_next and qty > 1:
                self.partial_next = False
                self._fill(o, self._fill_price(symbol), qty // 2)
            else:
                self._fill(o, self._fill_price(symbol), qty)
        return dict(o)

    def cancel(self, order_id):
        o = self.book[int(order_id)]
        if o["status"] in ("new", "partially_filled"):
            o["status"] = "canceled"

    def bars(self, symbol, timeframe, start, end, feed):
        limit = self.clock - dt.timedelta(minutes=15) if feed == "sip" else self.clock
        assert end <= limit, "asked for prices the free plan does not give yet"
        if timeframe == "1Day":
            return [{"c": c} for d, c in sorted(self.daily[symbol].items()) if start.date() <= d <= end.date()]
        out = []
        for d, bars in sorted(self.prices[symbol].items()):
            if start.date() <= d <= end.date():
                for j, b in sorted(bars.items()):
                    t = nd.at(d, 9, 30) + dt.timedelta(minutes=5 * j)
                    if start <= t <= end:
                        k = 0.02 if feed == "iex" else 1
                        out.append({**b, "v": b["v"] * k, "t": iso(t)})
        return out

    def snapshot(self, symbol):
        return {"latestTrade": {"p": self.last(symbol), "t": iso(self.clock)}}
