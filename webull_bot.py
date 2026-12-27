"""Runs the KARP bots on Webull PAPER trading.

    python webull_bot.py check                 # tests the keys and marks the account's start at $10,000
    python webull_bot.py check --test-orders   # also buys and sells one of each thing the bots trade (market hours)
    python webull_bot.py karp [--phase auto]   # SPY options (the rules in master_bot.py)
    python webull_bot.py nightday              # QQQ days, chip nights, 3:50 candle rules (night_day_bot.py)

Needs WEBULL_APP_KEY and WEBULL_APP_SECRET (paper keys), and the Alpaca keys for prices. Never uses real money.
"""
import datetime as dt
import logging
import os
import sys
import time

import webull_broker as wb

LOGS = "logs/webull"


def karp_broker(mb, **kw):
    """The SPY option bot's broker class. Separate from karp() so the tests can use it."""

    class Broker(mb.Alpaca):
        """Alpaca for prices, Webull paper for everything that touches the account."""

        def __init__(self, dry=False):
            super().__init__(dry)
            self.calendar_base = self.base
            self.base = "Webull paper"           # only used as a label from here on
            self.wb = wb.Webull(mb.LOGDIR, **kw)

        def get(self, path, base=None, **params):
            if base is None:                     # account calls must not reach Alpaca by accident
                if not path.startswith("/v2/calendar"):
                    raise RuntimeError(f"{path} is not available on Webull")
                base = self.calendar_base
            return super().get(path, base=base, **params)

        def account(self):
            e = self.wb.day_start()
            return {"equity": e, "last_equity": e}

        def submit(self, body):
            if self.dry:
                return super().submit(body)
            sym, side = body["symbol"], body["side"]
            px = float(body["limit_price"]) if body.get("limit_price") else None
            if px is None and wb.occ_parts(sym):
                # Webull takes no market orders for options, so sell a little under the bid instead.
                q = self.quotes([sym]).get(sym)
                if side == "sell":
                    px = max(mb.tick(q["bid"] * 0.9, False), 0.01) if q else 0.01
                elif q:
                    px = mb.tick(q["ask"] * 1.1, True)
            try:
                return self.wb.submit(sym, side, body["qty"], body["client_order_id"], px)
            except wb.Rejected as e:
                mb.log.error("order refused: %s", e)
                return None

        def order(self, oid): return self.wb.order(oid)
        def cancel(self, oid): return True if self.dry else self.wb.cancel(oid)
        def orders_today(self, d): return self.wb.orders(mb.at(d, 0, 0))

        def positions(self):
            return {s: {"symbol": s, "qty": str(q), "avg_entry_price": str(px)} for s, (q, px) in self.wb.positions().items()}

        def work_order(self, make_body, prices, wait=20):
            """Like Alpaca's, but never sends the next order while the last one could still fill."""
            filled, cost, target = 0, 0.0, None
            for i, px in enumerate(prices):
                body = make_body(px, None if target is None else target - filled)
                body["client_order_id"] += f"-{i}"
                target = target or int(body["qty"])
                if self.dry:
                    self.submit(body)
                    return target, (px if px is not None else 0.0)
                o = self.submit(body)
                if not o:
                    continue                     # refused at this price: try the next one
                end = time.time() + wait
                while o["status"] not in wb.FINAL and time.time() < end:
                    time.sleep(2)
                    o = self.order(o["id"])
                done = o["status"] in wb.FINAL or self.cancel(o["id"])
                o = self.order(o["id"])
                q = int(float(o["filled_qty"]))
                if q:
                    filled += q
                    cost += q * float(o["filled_avg_price"] or px)
                if filled >= target or not done:
                    break
            return filled, (cost / filled if filled else None)

    return Broker


def karp(args):
    os.environ.setdefault("BOT_LOG_DIR", f"{LOGS}/karp")
    import master_bot as mb

    mb.Alpaca = karp_broker(mb)
    label_alerts(mb.Alerts)
    sys.argv = ["master_bot.py"] + args
    mb.main()


def label_alerts(cls):
    send = cls.send
    cls.send = lambda self, text: send(self, "[Webull] " + text)


def night_day_broker(nd, book_dir=None, **kw):
    """The Night & Day broker class. Separate from nightday() so the tests can use it."""

    class Broker(nd.Alpaca):
        def __init__(self):
            super().__init__()
            self.wb = wb.Webull(book_dir or nd.LOG_DIR, **kw)

        def call(self, method, url, tries=5, **k):
            if url.startswith(nd.TRADE_URL) and not url.endswith("/v2/calendar"):
                raise RuntimeError("this account call is not available on Webull")
            return super().call(method, url, tries, **k)

        def guarded(self, fn, *a, **k):
            try:
                return fn(*a, **k)
            except wb.BrokerError as e:
                err = nd.ApiError(e.status, "")
                err.args = (str(e),)
                raise err from None

        def equity(self):
            self.guarded(self.wb.day_start)      # the first look of the day is the start-of-day balance
            return self.guarded(self.wb.equity)

        def start_equity(self): return self.guarded(self.wb.day_start)
        def positions(self): return {s: int(q) for s, (q, _) in self.guarded(self.wb.positions).items()}
        def orders(self, after): return self.guarded(self.wb.orders, after)
        def order(self, client_id): return self.guarded(self.wb.order, client_id)
        def cancel(self, order_id): self.guarded(self.wb.cancel, order_id)

        def submit(self, symbol, side, qty, client_id, tif):
            if tif != "day":   # the bot then sells at the market price seconds after the open
                raise nd.ApiError(422, "opening-auction orders are not used on Webull")
            return self.guarded(self.wb.submit, symbol, side, qty, client_id, None, "-close" not in client_id)

        def submit_limit(self, symbol, side, qty, client_id, price):
            return self.guarded(self.wb.submit, symbol, side, qty, client_id, float(price), "-close" not in client_id)

    return Broker


def nightday():
    os.environ.setdefault("LOG_DIR", f"{LOGS}/nightday")
    import night_day_bot as nd

    nd.Alpaca = night_day_broker(nd)
    send = nd.telegram
    nd.telegram = lambda text: send("[Webull] " + text)
    return nd.main()


# ---------------------------------------------------------------- check

def shape(x, depth=0):
    """Field names and kinds only, no values: the output of a public workflow is public."""
    if isinstance(x, dict):
        return {k: shape(v, depth + 1) for k, v in x.items()} if depth < 5 else "..."
    if isinstance(x, list):
        return [shape(x[0], depth + 1)] if x else []
    return type(x).__name__


def check(test_orders):
    os.environ.setdefault("LOG_DIR", f"{LOGS}/check")
    import night_day_bot as nd

    os.makedirs(LOGS, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(message)s",
                        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(f"{LOGS}/check.log")])
    say = logging.getLogger("bot").info
    w = wb.Webull(f"{LOGS}/check")
    now = dt.datetime.now(wb.ET)
    say("---- Webull check %s", f"{now:%Y-%m-%d %H:%M} ET")
    mark = w.set_start()
    say("keys work. Paper margin account found. Started %s, counts as $%.2f now", mark["started"], w.equity())
    say("balance fields: %s", shape(w.balance()))
    say("open positions: %d", len(w.positions()))
    if not test_orders:
        return

    data = nd.Alpaca()
    spy = nd.price_now(data, "SPY")
    today = f"{now:%y%m%d}"
    option = f"SPY{today}C{round(spy - 3) * 1000:08d}"
    # SPX is about 10 times SPY. This one is only a yes/no test of whether Webull takes the order, so it is a cheap
    # far option at the lowest price, canceled right away.
    index = f"SPXW{today}C{round(spy * 10.03 / 25 + 8) * 25 * 1000:08d}"
    tests = [("SPY option, $3 in the money", option, "buy", None), ("QQQ bought", "QQQ", "buy", None),
             ("QQQ shorted", "QQQ", "sell", None), ("SMH bought", "SMH", "buy", None), ("SOXL bought", "SOXL", "buy", None),
             ("SPX option expiring today, ordered as SPXW", index, "buy", 0.05),
             ("SPX option expiring today, ordered as SPX", index, "buy", 0.05)]
    for n, (name, sym, side, px) in enumerate(tests):
        wb.SPXW_AS = "SPX" if name.endswith("as SPX") else "SPXW"
        cid = f"test-{now:%m%d%H%M}-{n}"
        try:
            if wb.occ_parts(sym) and px is None:   # a limit well above the price fills at the market
                px = round((spy - round(spy - 3)) * 2 + 3, 1)
            o = w.submit(sym, side, 1, cid, px, True)
            for _ in range(8):
                if o["status"] in wb.FINAL:
                    break
                time.sleep(3)
                o = w.order(cid)
            say("%s: accepted, status %s, fill %s", name, o["status"], o["filled_avg_price"])
            w.cancel(cid)
            o = w.order(cid)
            if float(o["filled_qty"]):
                say("   position fields: %s", shape(wb.rows(w.call("positions", w.trade.account_v2.get_account_position, w.account()))))
                say("   seen as %s", {s: q for s, (q, _) in w.positions().items()})
                back = w.submit(sym, "sell" if side == "buy" else "buy", 1, cid + "-x", 0.05 if wb.occ_parts(sym) else None, False)
                for _ in range(8):
                    if back["status"] in wb.FINAL:
                        break
                    time.sleep(3)
                    back = w.order(cid + "-x")
                say("   closed: %s at %s", back["status"], back["filled_avg_price"])
        except wb.BrokerError as e:
            say("%s: REFUSED (%s)", name, e)
    left = w.positions()
    say("left open after the test: %s", {s: q for s, (q, _) in left.items()} or "nothing")


def main():
    what, args = (sys.argv[1] if len(sys.argv) > 1 else ""), sys.argv[2:]
    if what not in ("karp", "nightday", "check"):
        raise SystemExit(__doc__)
    if not os.environ.get("WEBULL_APP_KEY") or not os.environ.get("WEBULL_APP_SECRET"):
        print("No Webull paper keys yet. Add WEBULL_APP_KEY and WEBULL_APP_SECRET as repository secrets (see README).")
        return 1 if what == "check" else 0
    if what == "karp":
        return karp(args)
    if what == "nightday":
        return nightday()
    return check("--test-orders" in args)


if __name__ == "__main__":
    sys.exit(main())
