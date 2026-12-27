"""Webull PAPER trading for the KARP bots.

The strategy code (master_bot.py, night_day_bot.py) is not changed for Webull. This file has the same
account and order calls as their Alpaca classes, and sends them to Webull's paper-trading (sandbox) API.
Prices, the trading calendar and option quotes still come from Alpaca, because Webull's paper prices are
15 minutes late without a separate data plan.

Safety: the address below is Webull's paper host and is the only one this code can reach. There is no
setting for it, on purpose. Paper keys do not work on Webull's real-money host either.

Balance: Webull's paper account can start with far more than $10,000. The bots size their trades on
START_BALANCE plus what the account has made or lost since "python webull_bot.py check" was first run.
"""
import datetime as dt
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import deque
from zoneinfo import ZoneInfo

HOST = "api.sandbox.webull.com"      # paper only: never make this a setting
START_BALANCE = 10000.0
CALLS_PER_MINUTE = 13                # Webull's paper limit is 30 a minute per kind of call, shared by two bots
SPXW_AS = "SPXW"                     # the name SPX weeklies are ordered under; "Webull check" tries both names
POLL = 2.5                           # seconds between two looks at the same order
KEEP_DAYS = 20                       # how long finished orders stay in the order book file
FINAL = ("filled", "canceled", "expired", "rejected")
STATUS = {"FILLED": "filled", "CANCELLED": "canceled", "CANCELED": "canceled", "FAILED": "rejected",
          "REJECTED": "rejected", "EXPIRED": "expired", "PARTIAL_FILLED": "partially_filled",
          "PARTIALLY_FILLED": "partially_filled"}
ET, UTC = ZoneInfo("America/New_York"), dt.timezone.utc
OCC = re.compile(r"^([A-Z]+)(\d{6})([CP])(\d{8})$")
log = logging.getLogger("bot")


class BrokerError(Exception):
    """status: the HTTP status Webull answered with, 0 for a network problem."""

    def __init__(self, status, text):
        super().__init__(f"Webull answered {status}: {text}")
        self.status = status


class Rejected(BrokerError):
    """Webull refused the order. Nothing was bought or sold."""


def occ_parts(symbol):
    """SPY261228C00690000 -> (SPY, 2026-12-28, CALL, 690.0), or None for a share symbol."""
    m = OCC.match(symbol)
    if not m:
        return None
    root, day, cp, strike = m.groups()
    return root, dt.datetime.strptime(day, "%y%m%d").date(), "CALL" if cp == "C" else "PUT", int(strike) / 1000


def occ_code(root, day, kind, strike):
    root = "SPXW" if root == "SPX" else root     # the bots only trade the PM-settled weeklies
    return f"{root}{dt.date.fromisoformat(str(day)[:10]):%y%m%d}{kind[0].upper()}{round(float(strike) * 1000):08d}"


def when(value, default):
    """Webull times come as text or as milliseconds. Returns UTC text like Alpaca's."""
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            t = dt.datetime.fromtimestamp(int(value) / 1000, UTC)
        else:
            t = dt.datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", str(value).replace("Z", "+00:00")))
            t = t if t.tzinfo else t.replace(tzinfo=UTC)
    except (ValueError, TypeError, OverflowError):
        return default
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def rows(js):
    """The list inside an answer, whichever wrapper Webull uses."""
    if isinstance(js, list):
        return js
    for k in ("data", "items", "orders", "positions", "list"):
        if isinstance((js or {}).get(k), list):
            return js[k]
    return []


def flat_orders(js):
    """Single orders out of an order answer. Webull wraps each one in a group: {client_order_id, orders: [..]}."""
    if isinstance(js, dict) and isinstance(js.get("data"), dict):
        js = js["data"]
    out = []
    for g in [js] if isinstance(js, dict) and ("client_order_id" in js or "status" in js) else rows(js):
        inner = g.get("orders")
        out += [{**{"client_order_id": g.get("client_order_id")}, **o} for o in inner] if inner else [g]
    return [o for o in out if o.get("client_order_id")]


def leg_symbol(o):
    """Our symbol for a Webull order or position: the contract code for an option, the ticker for shares."""
    leg = (o.get("legs") or [{}])[0]
    get = lambda *names: next((x[n] for x in (leg, o) for n in names if x.get(n) not in (None, "")), None)
    kind, day, strike = get("option_type"), get("option_expire_date"), get("strike_price", "option_exercise_price")
    if kind and day and strike:
        return occ_code(leg.get("symbol") or o.get("symbol"), day, kind, strike)
    return o.get("symbol")


class Limiter:
    """Keeps each kind of call under Webull's limit by waiting when needed."""

    def __init__(self, n=CALLS_PER_MINUTE, clock=time.monotonic, sleep=time.sleep):
        self.n, self.clock, self.sleep, self.calls, self.lock = n, clock, sleep, {}, threading.Lock()

    def wait(self, kind):
        with self.lock:
            q = self.calls.setdefault(kind, deque())
            now = self.clock()
            while q and now - q[0] >= 60:
                q.popleft()
            if len(q) >= self.n:
                self.sleep(60 - (now - q[0]))
                q.popleft()
            q.append(self.clock())


def connect():
    """Webull's own Python client, locked to the paper host. Returns its trade client."""
    from webull.core.client import ApiClient
    from webull.trade.trade_client import TradeClient

    class PaperClient(ApiClient):
        def _resolve_endpoint(self, request):
            return HOST

        def _implementation_of_do_action(self, request, signer=None):
            request.endpoint = None          # no request may bring its own address
            return super()._implementation_of_do_action(request, signer)

    key, secret = os.environ.get("WEBULL_APP_KEY", "").strip(), os.environ.get("WEBULL_APP_SECRET", "").strip()
    if not key or not secret:
        raise SystemExit("No Webull paper keys yet. Add WEBULL_APP_KEY and WEBULL_APP_SECRET as repository secrets.")
    client = PaperClient(key, secret, "us")
    client.set_token_dir(os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "webull-token"))
    # Webull's client logs whole requests, account number included, and this repository is public.
    client.set_stream_logger(log_level=logging.CRITICAL, logger_name="webull")
    logging.getLogger("webull").propagate = False
    return TradeClient(client)


class Webull:
    """Account and orders, in the same shape as Alpaca's answers."""

    def __init__(self, book_dir, account_file="logs/webull/account.json", trade=None, limiter=None, sleep=time.sleep,
                 now=lambda: dt.datetime.now(UTC)):
        self.trade = trade or connect()
        self.limiter, self.sleep, self.now = limiter or Limiter(), sleep, now
        self.account_file = account_file
        self.account_id = None
        self.history, self.history_at, self.asked = None, None, {}
        os.makedirs(book_dir, exist_ok=True)
        self.book_file = os.path.join(book_dir, "webull-orders.json")
        self.book = {"orders": {}, "refused": {}, "day_start": {}}
        if os.path.exists(self.book_file):
            with open(self.book_file) as f:
                self.book.update(json.load(f))

    # ---- calls

    def call(self, kind, fn, *args, repeat=True, **kw):
        """One API call. Reads are retried. An order is only sent again after "too many requests",
        because after any other problem it may already be at Webull."""
        for i in range(5):
            self.limiter.wait(kind)
            try:
                r = fn(*args, **kw)
                if r is None:
                    raise BrokerError(0, "no answer")
                if r.status_code >= 400:
                    raise BrokerError(r.status_code, r.text[:200])
                return r.json() if r.content else {}
            except Exception as e:
                if isinstance(e, BrokerError):
                    err = e
                else:   # the client's own errors. Never pass its text on whole: it can hold the request
                    status = getattr(e, "http_status", None) or 0
                    err = BrokerError(status, f"{getattr(e, 'error_code', type(e).__name__)} {getattr(e, 'error_msg', '')}"[:200])
            if self.account_id and self.account_id in str(err):
                err = BrokerError(err.status, str(err).replace(self.account_id, "(account)"))
            again = err.status == 429 or (repeat and (err.status == 0 or err.status >= 500))
            if not again or i == 4:
                raise err from None
            self.sleep(3 + 4 * i)

    def account(self):
        """The paper margin account's id."""
        if self.account_id is None:
            accts = rows(self.call("accounts", self.trade.account_v2.get_account_list))
            want = os.environ.get("WEBULL_ACCOUNT_ID", "").strip()
            label = lambda a: f"{a.get('account_label', '')} {a.get('account_type', '')} {a.get('account_class', '')}".lower()
            good = [a for a in accts if (str(a.get("account_id")) == want if want else "margin" in label(a) and "futures" not in label(a))]
            if len(good) != 1:
                raise SystemExit(f"STOPPED: expected one Webull paper margin account, found {len(good)} "
                                 f"of {[a.get('account_label') or a.get('account_type') for a in accts]}.")
            self.account_id = str(good[0]["account_id"])
        return self.account_id

    def fingerprint(self):
        return hashlib.sha256(self.account().encode()).hexdigest()[:16]

    def balance(self):
        return self.call("balance", self.trade.account_v2.get_account_balance, self.account())

    def net_value(self):
        b = self.balance()
        b = b["data"] if isinstance(b.get("data"), dict) else b
        v = b.get("total_net_liquidation_value")
        if v in (None, ""):
            raise BrokerError(0, "the balance answer has no total_net_liquidation_value")
        return float(v)

    def set_start(self):
        """Marks today's account value as $10,000. Keeps an existing mark for the same account."""
        if os.path.exists(self.account_file):
            with open(self.account_file) as f:
                old = json.load(f)
            if old["account"] == self.fingerprint():
                return old
        mark = {"account": self.fingerprint(), "value_at_start": self.net_value(), "counts_as": START_BALANCE,
                "started": f"{self.now().astimezone(ET):%Y-%m-%d %H:%M} ET"}
        os.makedirs(os.path.dirname(self.account_file), exist_ok=True)
        with open(self.account_file, "w") as f:
            json.dump(mark, f, indent=1)
        return mark

    def equity(self):
        """$10,000 plus everything made or lost since the start."""
        try:
            with open(self.account_file) as f:
                mark = json.load(f)
        except FileNotFoundError:
            raise SystemExit("STOPPED: run the 'Webull check' workflow once before trading.")
        if mark["account"] != self.fingerprint():
            raise SystemExit("STOPPED: this is not the Webull paper account the test started with (was it reset?). "
                             "Run the 'Webull check' workflow again to start over at $10,000.")
        return mark["counts_as"] + self.net_value() - mark["value_at_start"]

    def day_start(self):
        """The balance when this bot first looked today. The afternoon run reads the morning's number."""
        day = str(self.now().astimezone(ET).date())
        if day not in self.book["day_start"]:
            self.book["day_start"] = {day: self.equity()}
            self.save()
        return self.book["day_start"][day]

    # ---- positions

    def positions(self):
        """{symbol: (quantity, average price)}. Below zero for a short."""
        out = {}
        for p in rows(self.call("positions", self.trade.account_v2.get_account_position, self.account())):
            sym, q = leg_symbol(p), float(p.get("quantity") or 0)
            if not q or not sym:
                continue
            if q > 0 and self.is_short(p, sym):
                q = -q
            out[sym] = (q, float(p.get("cost_price") or 0))
        return out

    def is_short(self, p, sym):
        side = str(p.get("side") or p.get("position_side") or p.get("direction") or "").upper()
        if side:
            return side in ("SHORT", "SELL")
        # No side in the answer: go by our own fills in this symbol.
        net = sum(float(o["filled_qty"]) * (1 if o["side"] == "buy" else -1)
                  for o in self.book["orders"].values() if o["symbol"] == sym)
        return net < 0

    # ---- orders

    def save(self):
        old = f"{self.now() - dt.timedelta(days=KEEP_DAYS):%Y-%m-%d}"
        self.book["orders"] = {k: o for k, o in self.book["orders"].items() if o["submitted_at"] >= old}
        self.book["refused"] = {k: n for k, n in self.book["refused"].items() if k in self.book["orders"] or n["at"] >= old}
        tmp = self.book_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.book, f, indent=1)
        os.replace(tmp, self.book_file)

    def stamp(self):
        return self.now().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def update(o, w):
        """Copies status and fills from Webull's order `w` into ours."""
        raw = str(w.get("status") or w.get("order_status") or "").upper().replace(" ", "_")
        o["status"] = STATUS.get(raw, "new")
        q = float(w.get("filled_quantity") or 0)
        o["filled_qty"] = f"{q:g}"
        px = w.get("filled_price") or w.get("avg_filled_price")
        if q and px:
            o["filled_avg_price"] = str(px)
            o["filled_at"] = when(w.get("filled_time_at") or w.get("filled_time"), o.get("filled_at"))

    def detail(self, wire):
        """Webull's own record of an order, or None if it does not know it."""
        try:
            got = flat_orders(self.call("order detail", self.trade.order_v3.get_order_detail, self.account(), wire))
        except BrokerError as e:
            if e.status in (400, 404, 417):
                return None
            raise
        return next((w for w in got if w["client_order_id"] == wire), got[0] if got else None)

    def refresh(self, o, force=False):
        """Asks Webull about an unfinished order, at most every POLL seconds unless forced."""
        fresh = (self.now() - self.asked.get(o["wire"], dt.datetime.min.replace(tzinfo=UTC))).total_seconds() < POLL
        if o["status"] not in FINAL and (force or not fresh):
            self.asked[o["wire"]] = self.now()
            w = self.detail(o["wire"])
            if w:
                before = dict(o)
                self.update(o, w)
                if float(o["filled_qty"]) and not o.get("filled_at"):
                    o["filled_at"] = self.stamp()
                if o != before:
                    self.save()
        return o

    def order(self, cid):
        """An order by our id, or None if it was never accepted."""
        o = self.book["orders"].get(cid)
        if o is None:
            o = next((h for h in self.past_orders() if h["client_order_id"] == cid
                      and (h["status"] != "rejected" or float(h["filled_qty"]))), None)
            return dict(o) if o else None
        return dict(self.refresh(o))

    def past_orders(self):
        """Webull's own list of the last 7 days. It runs behind, so our order book comes first."""
        if self.history is not None and (self.now() - self.history_at).total_seconds() < 60:
            return self.history
        out, key, seen = [], None, set()
        try:
            for _ in range(20):
                js = self.call("order history", self.trade.order_v3.list_order_history, self.account(), pagination_key=key)
                for w in flat_orders(js):
                    sym = leg_symbol(w)
                    if w["client_order_id"] in seen or not sym:
                        continue
                    seen.add(w["client_order_id"])
                    at = when(w.get("place_time_at") or w.get("place_time"), self.stamp())
                    o = {"id": w["client_order_id"], "client_order_id": re.sub(r"-r\d+$", "", w["client_order_id"]),
                         "wire": w["client_order_id"], "symbol": sym, "qty": str(w.get("total_quantity") or w.get("quantity") or 0),
                         "side": "buy" if str(w.get("side")).upper() == "BUY" else "sell", "submitted_at": at,
                         "filled_avg_price": None, "filled_at": at}
                    self.update(o, w)
                    out.append(o)
                key = js.get("pagination_key") if isinstance(js, dict) else None
                if not key:
                    break
        except BrokerError as e:
            if self.history is None:
                raise
            log.warning("Webull's order list failed (%s), using the last one", e)
            return self.history
        self.history, self.history_at = out, self.now()
        return out

    def orders(self, after):
        """Every order since `after`, oldest first: ours, plus any that Webull or a person placed."""
        for o in self.book["orders"].values():
            self.refresh(o)
        ours = {o["wire"] for o in self.book["orders"].values()}
        got = [dict(o) for o in self.book["orders"].values()] + [dict(o) for o in self.past_orders() if o["wire"] not in ours]
        # A refused order never traded. Alpaca does not list those either.
        got = [o for o in got if not (o["status"] == "rejected" and not float(o["filled_qty"]))]
        start = after.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return sorted((o for o in got if o["submitted_at"] >= start), key=lambda o: o["submitted_at"])

    def submit(self, symbol, side, qty, cid, limit=None, opening=None):
        """Sends a day order (market if limit is None). opening=True marks a new trade, which makes a sale a short.
        Raises Rejected if Webull refuses it. If the answer is lost, looks the order up instead of sending it again."""
        qty, opening = int(float(qty)), side == "buy" if opening is None else opening
        n = self.book["refused"].get(cid, {}).get("n", 0)
        wire = cid + (f"-r{n}" if n else "")          # Webull wants a new id after a refusal
        if len(wire) > 32:
            raise Rejected(400, f"order id {wire} is longer than Webull's 32 characters")
        body = {"client_order_id": wire, "combo_type": "NORMAL", "quantity": str(qty), "entrust_type": "QTY",
                "time_in_force": "DAY", "order_type": "MARKET" if limit is None else "LIMIT"}
        if limit is not None:
            body["limit_price"] = f"{limit:.2f}"
        opt = occ_parts(symbol)
        if opt:
            root, day, kind, strike = opt
            root = SPXW_AS if root == "SPXW" else root
            s = side.upper()
            body.update(option_strategy="SINGLE", instrument_type="OPTION", market="US", symbol=root, side=s, position_intent=f"{s}_TO_{'OPEN' if opening else 'CLOSE'}",
                        legs=[{"side": s, "quantity": str(qty), "symbol": root, "strike_price": f"{strike:g}",
                               "option_expire_date": str(day), "instrument_type": "OPTION", "option_type": kind,
                               "market": "US"}])
        else:
            body.update(symbol=symbol, instrument_type="EQUITY", market="US", support_trading_session="CORE",
                        side="SHORT" if side == "sell" and opening else side.upper())
        o = {"id": cid, "client_order_id": cid, "wire": wire, "symbol": symbol, "side": side, "qty": str(qty),
             "status": "new", "filled_qty": "0", "filled_avg_price": None, "filled_at": None, "submitted_at": self.stamp()}
        self.book["orders"][cid] = o                 # written down first, so a crash cannot lose it
        self.save()
        try:
            self.call("place order", self.trade.order_v3.place_order, self.account(), [body], repeat=False)
        except BrokerError as e:
            if e.status in (0, 409) or e.status >= 500:
                log.warning("no clear answer for %s (%s): looking the order up", cid, e)
                for _ in range(4):
                    self.sleep(3)
                    try:
                        if self.detail(wire):
                            return dict(self.refresh(o))
                    except BrokerError:
                        continue
            self.refuse(cid)
            raise Rejected(e.status, str(e)) from None
        self.refresh(o)                              # Webull can accept an order and refuse it a moment later
        if o["status"] == "rejected" and not float(o["filled_qty"]):
            self.refuse(cid)
            raise Rejected(422, "accepted, then failed Webull's checks")
        return dict(o)

    def refuse(self, cid):
        del self.book["orders"][cid]
        self.book["refused"][cid] = {"n": self.book["refused"].get(cid, {}).get("n", 0) + 1, "at": self.stamp()}
        self.save()

    def cancel(self, cid):
        """Cancels and waits until Webull confirms. True once the order is finished, filled or not."""
        o = self.book["orders"].get(cid)
        if o is None or self.refresh(o, True)["status"] in FINAL:
            return True
        try:
            self.call("cancel order", self.trade.order_v3.cancel_order, self.account(), o["wire"])
        except BrokerError as e:
            log.info("cancel of %s: %s", cid, e)      # usually: it just filled
        for _ in range(6):
            if self.refresh(o, True)["status"] in FINAL:
                return True
            self.sleep(2)
        log.warning("Webull has not confirmed the cancel of %s", cid)
        return False
