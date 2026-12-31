"""Blend paper-trading bot (Alpaca PAPER account only). The rules are in blend_core.py.

Day trade:  every half hour from 7:00 AM to 12:30 PM PT it looks at QQQ. Above its usual range for that
            time and above VWAP: hold TQQQ. Below both: hold SQQQ. Sold when QQQ is back inside, or at 12:50 PM PT.
Overnight:  at 12:50 PM PT it works out how much QQQ, SPY and TQQQ it wants to hold, and trades the
            difference before the close, sales first. These holdings are kept until a later day's rules say sell.
On early-close days it does nothing. The bot keeps no state: holdings and orders are read from Alpaca,
and each order id can be used only once, so a second run on the same day cannot trade twice.
"""
import csv
import datetime as dt
import os
import sys

import requests

import blend_core as core
from night_day_bot import (CHECKS, DATA_URL, DONE, HARD_RUN, MAX_ENTRY_DELAY, MAX_RUN, PT, TRADE_URL, Alpaca,
                           ApiError, at, bar_end, full_days, parse, price_now, today_so_far, usual_move)
import standby

TAG = "bl"
LOG_DIR = os.environ.get("BLEND_LOG_DIR", "logs/blend")
DECIDE, LAST_ORDER = (15, 50, 2), (15, 58, 30)     # ET
MIN_ORDER = 5                                      # dollars
UP, DOWN = "TQQQ", "SQQQ"                          # the day trade's funds


def telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        try:
            requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": "Blend (paper)\n" + text}, timeout=10)
        except requests.RequestException:
            print("Telegram alert failed")       # never print the error itself: it holds the token


class Broker(Alpaca):
    """Adds what the Blend needs: part shares, dividend-adjusted closes."""

    def account(self):
        return self.call("GET", TRADE_URL + "/v2/account")

    def holdings(self):
        """{symbol: (shares, dollars)}"""
        return {p["symbol"]: (float(p["qty"]), float(p["market_value"]))
                for p in self.call("GET", TRADE_URL + "/v2/positions")}

    def pages(self, path, key, params):
        out, token = [], None
        while True:
            j = self.call("GET", DATA_URL + path, params={**params, **({"page_token": token} if token else {})})
            rows = j.get("bars") or []
            out += rows.get(key, []) if isinstance(rows, dict) else rows
            token = j.get("next_page_token")
            if not token:
                return out

    def closes(self, symbol, day):
        """[(date, close)] of the days before `day`, adjusted for splits and dividends."""
        rows = self.pages(f"/v2/stocks/{symbol}/bars", symbol, {
            "timeframe": "1Day", "start": str(day - dt.timedelta(days=480)), "adjustment": "all", "feed": "sip",
            "end": str(day - dt.timedelta(days=1)), "limit": 10000})
        return [(dt.date.fromisoformat(b["t"][:10]), b["c"]) for b in rows if b["t"][:10] < str(day)]

    def today_range(self, symbol, day):
        """(high, low) so far: full-market prices up to 16 minutes ago, IEX prices after that."""
        op, cut = at(day, 9, 30), self.now() - dt.timedelta(minutes=16)
        rows = self.bars(symbol, "1Min", op, cut, "sip") + self.bars(symbol, "1Min", cut, self.now(), "iex")
        rows = [b for b in rows if parse(b["t"]) >= op]
        if len(rows) < 100:
            raise RuntimeError(f"{symbol}: only {len(rows)} prices today")
        return max(b["h"] for b in rows), min(b["l"] for b in rows)

    def submit_part(self, symbol, side, qty, client_id):
        return self.call("POST", TRADE_URL + "/v2/orders", json={
            "symbol": symbol, "side": side, "qty": f"{int(qty * 10000 + 1e-6) / 10000:.4f}", "type": "market",
            "time_in_force": "day", "client_order_id": client_id})


class Bot:
    def __init__(self, api, day, sessions):
        self.api, self.day, self.sessions = api, day, sessions
        self.prev = max(d for d in sessions if d < day)
        self.history = self.closes = None

    def log(self, msg):
        line = f"{self.api.now().astimezone(PT):%H:%M:%S} PT  {msg}"
        print(line, flush=True)
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(f"{LOG_DIR}/bot-{self.day}.log", "a") as f:
            f.write(line + "\n")

    # ---- the day trade

    def day_order(self, j, end):
        return self.api.order(f"{TAG}-{self.day:%Y%m%d}-nb-{j:02d}-{end}")

    def day_trade(self):
        """(side, fund, shares, bar) of the open day trade, read from today's own orders."""
        for j in CHECKS:
            o = self.day_order(j, "open")
            n = float(o.get("filled_qty") or 0) if o else 0
            if n:
                for k in range(4):
                    c = self.day_order(j, f"close{k}")
                    n -= float(c.get("filled_qty") or 0) if c else 0
                if n > 1e-4:
                    return (1 if o["symbol"] == UP else -1), o["symbol"], n, j
        return 0, None, 0.0, None

    def close_day(self):
        """Sells the day trade. Returns True when nothing of it is left."""
        for k in range(4):
            side, fund, n, j = self.day_trade()
            if not side:
                return True
            n = min(n, self.api.holdings().get(fund, (0, 0))[0])
            if n <= 1e-4:
                self.log(f"WARNING: the {fund} day trade is no longer in the account")
                return True
            if self.day_order(j, f"close{k}") is None:
                self.trade(fund, "sell", n, f"nb-{j:02d}-close{k}")
        done = not self.day_trade()[0]
        if not done:
            self.log("WARNING: the day trade could not be sold")
            telegram("Warning: could not sell the day trade. Check the account.")
        return done

    def check(self, j):
        """One half-hour check of QQQ."""
        try:
            if self.history is None:
                self.history = full_days(self.api, "QQQ", self.day, self.sessions)
            if self.closes is None:
                rows = self.api.closes("QQQ", self.day)
                if not rows or rows[-1][0] != self.prev:
                    raise RuntimeError("yesterday's QQQ close is missing")
                self.closes = [c for _, c in rows]
            day_open, vwap = today_so_far(self.api, "QQQ", self.day, j)
            price = price_now(self.api, "QQQ")
        except (RuntimeError, ApiError) as e:
            self.log(f"check skipped, {e}")
            return
        prev_close, move = self.history[-1]["close"][-1], usual_move(self.history, j)
        if abs(day_open / prev_close - 1) > 0.4:
            self.log("QQQ opened over 40% from its last close, likely a split: no day trade")
            return
        side = self.day_trade()[0]
        want = core.nb_side(side, price, vwap, day_open, prev_close, move)
        self.log(f"QQQ {price:.2f} | VWAP {vwap:.2f} | usual range {min(day_open, prev_close) * (1 - move):.2f} to "
                 f"{max(day_open, prev_close) * (1 + move):.2f} | {({1: 'up', -1: 'down', 0: 'none'})[want]}")
        if want == side:
            return
        if side and not self.close_day():
            return
        late = (self.api.now() - bar_end(self.day, j)).total_seconds()
        if not want or late > MAX_ENTRY_DELAY or self.day_order(j, "open"):
            return
        equity, hold = float(self.api.account()["equity"]), self.api.holdings()
        size = core.nb_room(core.nb_size(self.closes), {f: hold.get(f, (0, 0))[1] / equity for f in core.FUNDS})
        fund = UP if want > 0 else DOWN
        if size * equity < MIN_ORDER:
            self.log("no room for the day trade next to the overnight holdings")
            return
        self.trade(fund, "buy", size * equity / price_now(self.api, fund), f"nb-{j:02d}-open")

    # ---- the overnight holdings

    def ideas(self):
        """{idea: 0 or 1} now. Ideas whose data is missing are left out, and their funds are not touched."""
        out, api, day = {}, self.api, self.day
        for s in ("QQQ", "SPY"):
            try:
                rows = api.closes(s, day)
                if not rows or rows[-1][0] != self.prev:
                    raise RuntimeError(f"closes end on {rows[-1][0] if rows else 'nothing'}")
                closes, price = [c for _, c in rows], price_now(api, s)
                if abs(price / closes[-1] - 1) > 0.2:
                    raise RuntimeError(f"price {price} does not fit the last close {closes[-1]}")
                k = core.ibs(*api.today_range(s, day), price)
                got = {f"IBS {s} 0.1": k < 0.1, f"IBS {s} 0.2": k < 0.2, f"RSI2 {s} 5": core.rsi2_on(closes + [price], 5),
                       f"RSI2 {s} 10": core.rsi2_on(closes + [price], 10)}
                avg = core.mean(closes[-200:])
                if s == "QQQ":
                    got["LRS QQQ 3x"] = closes[-1] > avg
                out.update({n: float(v) for n, v in got.items()})
                self.log(f"{s} {price:.2f}, {k:.0%} of the way up today's range; last close {closes[-1]:.2f}, "
                         f"200-day average {avg:.2f}")
            except (RuntimeError, ApiError, ValueError) as e:
                self.log(f"{s} ideas skipped: {e}")
        out["TOM QQQ"] = float(core.month_turn(day, self.sessions))
        return out

    @staticmethod
    def plan(ideas, held):
        """(targets, funds left alone). held: {fund: times the balance}."""
        frozen = {"TQQQ" if n.startswith("LRS") else n.split()[1] for n in core.WEIGHTS if n not in ideas}
        want = core.targets({n: ideas.get(n, 0.0) for n in core.WEIGHTS})
        want.update({f: held.get(f, 0.0) for f in frozen})
        fixed = sum(want[f] * core.MARGIN[f] for f in frozen)
        rest = sum(want[f] * core.MARGIN[f] for f in core.FUNDS) - fixed
        k = min(1.0, max(0.0, core.MARGIN_MAX - fixed) / rest) if rest > 0 else 1.0
        return {f: v if f in frozen else v * k for f, v in want.items()}, frozen

    def wait_until(self, when):
        while (left := (when - self.api.now()).total_seconds()) > 0:
            self.api.sleep(min(left, 30))

    def trade(self, fund, side, qty, name):
        """Sends one order, waits for it, and returns the shares filled (None if it was not sent)."""
        cid = f"{TAG}-{self.day:%Y%m%d}-{name}"
        o = self.api.order(cid)
        if o is None:
            if self.api.now() > at(self.day, *LAST_ORDER):
                self.log(f"too late to {side} {fund}")
                return None
            try:
                o = self.api.submit_part(fund, side, qty, cid)
            except ApiError as e:
                o = self.api.order(cid)          # the answer got lost, but the order may be there
                if o is None:
                    self.log(f"ORDER REFUSED {side} {qty:.4f} {fund}: {e}")
                    return None
        for _ in range(60):
            if o["status"] in DONE:
                break
            self.api.sleep(1)
            o = self.api.order(cid) or o
        got = float(o.get("filled_qty") or 0)
        if o["status"] not in DONE:
            self.log(f"WARNING: {cid} is not finished ({got} filled)")
        if got:
            p = float(o["filled_avg_price"])
            self.log(f"{'BOUGHT' if side == 'buy' else 'SOLD'} {got:g} {fund} at {p:.2f}")
            telegram(f"{'Bought' if side == 'buy' else 'Sold'} {got:g} {fund} at ${p:.2f}")
        return got

    def rebalance(self):
        equity = float(self.api.account()["equity"])
        hold = self.api.holdings()
        strange = {s for s in hold if s not in core.FUNDS}
        if strange:
            self.log(f"WARNING: not part of the Blend, left alone: {sorted(strange)}")
            telegram(f"Warning: the account also holds {', '.join(sorted(strange))}. The bot leaves it alone.")
        other = sum(abs(v) for s, (_, v) in hold.items() if s in strange) / equity
        held = {f: hold.get(f, (0, 0))[1] / equity for f in core.FUNDS}
        ideas = self.ideas()
        self.log("ideas: " + ", ".join(f"{k} {v:.2f}" for k, v in ideas.items() if v))
        want, frozen = self.plan(ideas, held)
        if other:                                # leave room for what is not ours
            k = max(0.0, 1 - other)
            want = {f: v if f in frozen else v * k for f, v in want.items()}
        self.log(f"balance ${equity:,.2f}. Wanted: " + (", ".join(f"{f} {v:.0%}" for f, v in want.items() if v) or "cash"))
        todo = [f for f in core.FUNDS if f not in frozen and core.worth_trading(want[f], held[f])]
        for f in sorted(todo, key=lambda f: want[f] - held[f]):      # sales first
            diff = (want[f] - held[f]) * equity
            if diff < 0:
                shares, value = hold[f]
                qty = shares if want[f] == 0 else shares * min(1, -diff / value)
                if want[f] == 0 or -diff >= MIN_ORDER:
                    got = self.trade(f, "sell", qty, f"{f}-sell-0")
                    if want[f] == 0 and (got is None or got < shares - 1e-4):   # one more try for a full sale
                        left = self.api.holdings().get(f, (0, 0))[0]
                        if left > 0 and (self.trade(f, "sell", left, f"{f}-sell-1") or 0) < left - 1e-4:
                            telegram(f"Warning: could not sell all of {f}. Check the account.")
            elif diff >= MIN_ORDER:
                price = price_now(self.api, f)
                for n, part in enumerate((1, 0.9, 0.75)):
                    if self.trade(f, "buy", diff * part / price, f"{f}-buy-{n}") is not None:
                        break
                else:
                    telegram(f"Could not buy {f}. See the log.")
        return want

    def save(self, want):
        """One line per day: the balance and what was held at the end."""
        path, cols = f"{LOG_DIR}/days.csv", ["date", "balance"] + [f"{f}_{k}" for f in core.FUNDS for k in ("want", "held")]
        rows = []
        if os.path.exists(path):
            with open(path) as f:
                rows = [r for r in csv.DictReader(f) if r["date"] != str(self.day)]
        equity, hold = float(self.api.account()["equity"]), self.api.holdings()
        row = {"date": str(self.day), "balance": round(equity, 2)}
        for f in core.FUNDS:
            row[f"{f}_want"], row[f"{f}_held"] = round(want[f], 4), round(hold.get(f, (0, 0))[1] / equity, 4)
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, cols)
            w.writeheader()
            w.writerows(rows + [row])

    def run(self):
        _, close = self.sessions[self.day]
        if close.time() != dt.time(16):
            self.log("early close today: no trades, holdings are kept")
            return
        if self.api.now() > at(self.day, *LAST_ORDER):
            self.log(f"too late for today's trades. Keys work, balance ${float(self.api.account()['equity']):,.2f}")
            return
        started = self.api.now()
        self.log(f"start. Balance ${float(self.api.account()['equity']):,.2f}")
        self.clean_up()
        for n, j in enumerate(CHECKS):
            due = bar_end(self.day, j) + dt.timedelta(seconds=5)
            following = bar_end(self.day, CHECKS[n + 1]) if n + 1 < len(CHECKS) else at(self.day, *DECIDE)
            if self.api.now() >= following:
                continue
            ran = (due - started).total_seconds()
            if ran > MAX_RUN and (ran > HARD_RUN or standby.running("afternoon") is not False):
                self.log("handing over to the next run")
                return
            self.wait_until(due)
            self.check(j)
        self.wait_until(at(self.day, *DECIDE))
        self.close_day()
        want = self.rebalance()
        self.save(want)
        self.log(f"done for today. Balance ${float(self.api.account()['equity']):,.2f}")

    def clean_up(self):
        """After the open, sells SQQQ left over from an earlier day (it is only ever a day trade)."""
        n = self.api.holdings().get(DOWN, (0, 0))[0]
        if n > 0 and not self.day_trade()[0]:
            self.wait_until(self.sessions[self.day][0] + dt.timedelta(minutes=2))
            self.log(f"{DOWN} was left over from an earlier day")
            self.trade(DOWN, "sell", n, "left-over")


def main():
    if not os.environ.get("APCA_API_SECRET_KEY"):
        print("No Alpaca keys yet. Add them as repository secrets (see README).")
        return
    api = Broker()
    today = api.now().date()
    month_end = (today.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)
    sessions = api.calendar(today.replace(day=1) - dt.timedelta(days=10), month_end)
    if today not in sessions:
        print("market closed today (the keys work)")
        return
    try:
        Bot(api, today, sessions).run()
    except Exception as e:
        telegram(f"The bot stopped with an error: {type(e).__name__}. Holdings stay as they are.")
        raise


if __name__ == "__main__":
    sys.exit(main())
