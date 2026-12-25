"""A pretend Alpaca for the swing bot: its own clock, account and option prices."""
import datetime as dt
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import swing_bot as sb  # noqa: E402

iso = lambda t: t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeBroker(sb.SwingAlpaca):
    """price(fund, now), chain(fund, expiry, up, price) -> {strike: symbol}, mark(symbol, now) -> middle price."""

    def __init__(self, daily, price, chain, mark, cash=10000.0, half=0.0):
        self._daily, self.price, self._chain, self.mark = daily, price, chain, mark
        self.cash, self.half, self.book, self.pos, self.clock, self.level = cash, half, [], {}, None, 3
        self.fill = "natural"   # or "never", "half" (half the quantity, once)
        self.live_cancel = True

    def now(self):
        return self.clock

    def sleep(self, s):
        self.clock += dt.timedelta(seconds=s)

    def width(self, symbol):
        return self.half(symbol, self.clock) if callable(self.half) else self.half

    def account(self):
        eq = self.cash + sum(100 * q * self.mark(s, self.clock) for s, q in self.pos.items() if len(s) > 10)
        return {"cash": str(self.cash), "equity": str(eq), "options_trading_level": self.level}

    def positions(self):
        return dict(self.pos)

    def daily(self, fund, day):
        return self._daily(fund, day)

    def snapshot(self, fund):
        return {"latestTrade": {"p": self.price(fund, self.clock), "t": iso(self.clock)}}

    def strikes(self, fund, expiry, up, price):
        return self._chain(fund, expiry, up, price)

    def quotes(self, symbols):
        out = {}
        for s in symbols:
            m = self.mark(s, self.clock)
            if m is not None:
                h = self.width(s)
                out[s] = (max(m - h, 0), m + h)
        return out

    def spread_orders(self, after):
        return [o for o in self.book if sb.parse(o["submitted_at"]) > after]

    def order(self, cid):
        return next((o for o in self.book if o["client_order_id"] == cid), None)

    def _add(self, cid, **kw):
        assert self.order(cid) is None, "same order id twice"
        o = {"id": str(len(self.book)), "client_order_id": cid, "submitted_at": iso(self.clock + dt.timedelta(seconds=1)),
             "status": "new", "filled_qty": "0", "filled_at": None, "updated_at": iso(self.clock), **kw}
        self.book.append(o)
        return o

    def submit(self, symbol, side, qty, cid, tif):
        n = qty if side == "buy" else -qty
        self.pos[symbol] = self.pos.get(symbol, 0) + n
        if not self.pos[symbol]:
            del self.pos[symbol]
        m = self.mark(symbol, self.clock) if len(symbol) > 10 else self.price(symbol, self.clock)
        self.cash -= n * m * (100 if len(symbol) > 10 else 1)
        return self._add(cid, symbol=symbol, side=side, status="filled", filled_qty=str(qty), filled_avg_price=str(m))

    def call(self, method, url, tries=5, **kw):
        assert (method, url) == ("POST", sb.TRADE_URL + "/v2/orders"), (method, url)
        j = kw["json"]
        assert not any(o["status"] == "new" for o in self.book), "two live orders at once"
        by = {l["position_intent"]: l["symbol"] for l in j["legs"]}
        opening = "buy_to_open" in by
        long, short = (by["buy_to_open"], by["sell_to_open"]) if opening else (by["sell_to_close"], by["buy_to_close"])
        limit, qty = float(j["limit_price"]), int(j["qty"])
        assert (limit > 0) == opening, "Alpaca reads a debit as positive and a credit as negative"
        o = self._add(j["client_order_id"], order_class="mleg", legs=[dict(l, filled_avg_price=None) for l in j["legs"]])
        ml, ms = self.mark(long, self.clock), self.mark(short, self.clock)
        natural = ml - ms + (1 if opening else -1) * (self.width(long) + self.width(short))
        ok = limit >= natural - 0.006 if opening else -limit <= max(natural, 0.01) + 0.006
        n = {"never": 0, "half": qty // 2, "natural": qty}[self.fill] if ok else 0
        if n:
            if self.fill == "half":
                self.fill = "natural"
            px = abs(limit)
            for l in o["legs"]:
                l["filled_avg_price"] = str(ms + px if l["symbol"] == long else ms)
            sg = 1 if opening else -1
            for s, q in ((long, sg * n), (short, -sg * n)):
                self.pos[s] = self.pos.get(s, 0) + q
                if not self.pos[s]:
                    del self.pos[s]
            assert self.pos.get(long, 0) >= 0 >= self.pos.get(short, 0), "sold more than it had"
            self.cash -= sg * n * 100 * px
            assert self.cash >= 0, "spent more cash than it had"
            o.update(filled_qty=str(n), filled_at=iso(self.clock), status="filled" if n == qty else "partially_filled")
        return o

    def cancel(self, oid):
        o = self.book[int(oid)]
        if self.live_cancel and o["status"] in ("new", "partially_filled"):
            o["status"] = "canceled"
