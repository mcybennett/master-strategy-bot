"""The Webull paper broker against a pretend Webull. Usage: python -m pytest tests_wb"""
import datetime as dt
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests_nd")]
import test_bot as nt  # noqa: E402  the Night & Day bot's own made-up days
from fake_alpaca import FakeAlpaca, nd  # noqa: E402
from fake_webull import FakeWebull  # noqa: E402

import webull_bot  # noqa: E402
import webull_broker as wb  # noqa: E402

make = nt.make
C = "SPY261228C00690000"


class Clock:
    def __init__(self):
        self.t = dt.datetime(2026, 12, 28, 15, 0, tzinfo=wb.UTC)

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += dt.timedelta(seconds=s)


@pytest.fixture
def rig(tmp_path):
    clock = Clock()
    fake = FakeWebull(lambda s: 5.0 if len(s) > 10 else 100.0, clock)

    def broker():
        return wb.Webull(str(tmp_path), str(tmp_path / "account.json"), fake, wb.Limiter(10**6), clock.sleep, clock)
    broker().set_start()
    return fake, clock, broker


def test_million_dollar_account_counts_as_ten_thousand(rig):
    fake, clock, broker = rig
    b = broker()
    assert b.equity() == 10000
    b.submit("QQQ", "buy", 10, "x-open")
    fake.market = lambda s: 103.0
    assert b.equity() == pytest.approx(10030)
    b.set_start()                                     # running the check again must not move the start
    assert b.equity() == pytest.approx(10030)


def test_another_account_stops_the_bot(rig):
    fake, clock, broker = rig
    b = broker()
    b.account_id = "SOMETHING-ELSE"
    with pytest.raises(SystemExit):
        b.equity()


def test_day_start_balance_survives_a_restart(rig):
    fake, clock, broker = rig
    b = broker()
    assert b.day_start() == 10000
    b.submit("QQQ", "buy", 10, "x-open")
    fake.market = lambda s: 90.0
    assert broker().day_start() == 10000
    clock.sleep(86400)
    assert broker().day_start() == 9900


def test_option_order_and_position(rig):
    fake, clock, broker = rig
    b = broker()
    o = b.submit(C, "buy", 2, "ms261228-nbin-1766900000-0", 5.05)
    assert (o["status"], o["filled_qty"], o["filled_avg_price"], o["symbol"]) == ("filled", "2", "5.05", C)
    assert b.positions() == {C: (2, 1.0)}
    b.submit(C, "sell", 2, "ms261228-nbout-1766900000-0", 5.0)
    assert b.positions() == {}


def test_spx_symbols_come_back_as_spxw(rig):
    fake, clock, broker = rig
    b = broker()
    b.submit("SPXW261228P06900000", "buy", 1, "nd-20261228-spx-0", 12.0)
    assert list(b.positions()) == ["SPXW261228P06900000"]


@pytest.mark.parametrize("wild", [False, True])
def test_short_is_below_zero_whatever_webull_says(rig, wild):
    fake, clock, broker = rig
    fake.wild_sign = wild
    b = broker()
    b.submit("QQQ", "sell", 7, "nd-20261228-day-a-05-open", opening=True)
    assert broker().positions()["QQQ"][0] == -7
    b.submit("QQQ", "buy", 7, "nd-20261228-day-a-05-close1", opening=False)
    assert broker().positions() == {}


def test_refused_order_leaves_nothing_and_can_be_retried(rig):
    fake, clock, broker = rig
    b = broker()
    fake.refuse = lambda body: "BUYING_POWER"
    with pytest.raises(wb.Rejected):
        b.submit("SMH", "buy", 9, "nd-a-open")
    fake.refuse = lambda body: None
    fake.fail_after_accept = 1
    with pytest.raises(wb.Rejected):
        b.submit("SMH", "buy", 8, "nd-a-open")
    assert broker().order("nd-a-open") is None
    assert b.submit("SMH", "buy", 7, "nd-a-open")["filled_qty"] == "7"
    got = [o for o in broker().orders(clock() - dt.timedelta(days=1))]
    assert [(o["client_order_id"], o["filled_qty"]) for o in got] == [("nd-a-open", "7")]


def test_lost_answer_is_looked_up_not_sent_twice(rig):
    fake, clock, broker = rig
    fake.lose_answers = 1
    assert broker().submit("SMH", "buy", 9, "nd-a-open")["status"] == "filled"
    assert fake.pos == {"SMH": 9}


def test_restart_knows_orders_webulls_list_does_not_show_yet(rig):
    fake, clock, broker = rig
    fake.history_empty = True
    broker().submit("SMH", "buy", 9, "nd-a-open")
    assert [o["filled_qty"] for o in broker().orders(clock() - dt.timedelta(hours=1))] == ["9"]


def test_restart_without_the_order_file_reads_webulls_list(rig):
    fake, clock, broker = rig
    b = broker()
    b.submit(C, "buy", 1, "ms261228-nbin-1766900000-0", 5.0)
    os.remove(b.book_file)
    (o,) = broker().orders(clock() - dt.timedelta(hours=1))
    assert (o["symbol"], o["side"], o["filled_qty"], o["client_order_id"]) == (C, "buy", "1", "ms261228-nbin-1766900000-0")


def test_cancel(rig):
    fake, clock, broker = rig
    fake.never_fill = True
    b = broker()
    b.submit("SMH", "buy", 9, "nd-a-open")
    assert b.cancel("nd-a-open") and b.order("nd-a-open")["status"] == "canceled"


def test_too_long_id_is_refused(rig):
    with pytest.raises(wb.Rejected):
        rig[2]().submit("SMH", "buy", 1, "x" * 33)


def test_limiter_waits():
    t = [0.0]
    lim = wb.Limiter(3, lambda: t[0], lambda s: t.__setitem__(0, t[0] + s))
    for _ in range(4):
        lim.wait("a")
    assert t[0] == 60
    lim.wait("b")
    assert t[0] == 60


def test_webulls_own_client_only_reaches_the_paper_host(monkeypatch, tmp_path):
    client = pytest.importorskip("webull.core.client")
    from webull.trade.request.v2.get_account_list_request import GetAccountListRequest
    seen = []

    def answer(self, endpoint, request, *a):
        seen.append(endpoint)
        return 200, {}, b"{}", None, type("R", (), {"status_code": 200, "json": lambda s: {}, "content": b"{}"})()
    monkeypatch.setattr(client.ApiClient, "_handle_single_request", answer)
    monkeypatch.setattr("webull.core.http.initializer.client_initializer.ClientInitializer.initializer", lambda c: None)
    monkeypatch.setenv("WEBULL_APP_KEY", "k")
    monkeypatch.setenv("WEBULL_APP_SECRET", "s")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    trade = wb.connect()
    trade.account_v2.get_account_list()
    api = trade.account_v2.client
    api.add_endpoint("us", "api.webull.com")
    req = GetAccountListRequest()
    req.set_endpoint("api.webull.com")
    api.get_response(req)
    assert seen == [wb.HOST, wb.HOST] == ["api.sandbox.webull.com"] * 2


# ---- the SPY option bot

@pytest.fixture
def karp(rig, tmp_path, monkeypatch):
    import master_bot as mb
    fake, clock, broker = rig
    monkeypatch.setattr(mb, "LOGDIR", str(tmp_path))
    monkeypatch.setattr(mb.time, "sleep", clock.sleep)
    monkeypatch.setattr(mb.time, "time", lambda: clock.t.timestamp())
    monkeypatch.setattr(webull_bot.time, "sleep", clock.sleep)
    api = webull_bot.karp_broker(mb, account_file=str(tmp_path / "account.json"), trade=fake, limiter=wb.Limiter(10**6),
                                 sleep=clock.sleep, now=clock)()
    monkeypatch.setattr(type(api), "quotes", lambda self, syms: {s: dict(bid=4.98, ask=5.02, mid=5.0) for s in syms})
    return mb, api, fake, clock


def test_karp_buys_sells_and_restarts(karp):
    mb, api, fake, clock = karp
    day = clock.t.astimezone(wb.ET).date()
    bot = mb.Bot(api, day)
    bot.restore()
    bot.equity, bot.zone = api.account()["last_equity"], None
    assert bot.equity == 10000
    bot.trio_entry("nb", (5, True, 693.4))
    assert fake.pos == {C: 1}                          # 6% of $10,000 buys one $502 contract, not a $1M account's worth
    again = mb.Bot(api, day)                           # the afternoon run starts from Webull's records
    again.restore()
    assert again.st["nb"]["open"] and again.st["nb"]["symbol"] == C and again.st["nb"]["qty"] == 1
    again.trio_exit("nb", "test")
    assert fake.pos == {} and not again.st["nb"]["open"]
    last = mb.Bot(api, day)
    last.restore()
    assert last.st["nb_done"] and not last.st["nb"]["open"] and last.st["closed"] == [-2.0]


def test_karp_sells_without_market_orders(karp):
    mb, api, fake, clock = karp
    api.submit(dict(symbol=C, qty="1", side="buy", limit_price="5.02", client_order_id="ms261228-nbin-1-0"))
    fake.refuse = lambda b: "NO_MARKET" if b["order_type"] == "MARKET" else None
    assert api.work_order(lambda px, rem: dict(symbol=C, qty="1", side="sell", type="market", client_order_id="ms261228-nbout-1"),
                          [None])[0] == 1
    assert fake.pos == {}


def test_karp_still_sells_when_there_is_no_quote(karp, monkeypatch):
    mb, api, fake, clock = karp
    api.submit(dict(symbol=C, qty="1", side="buy", limit_price="5.02", client_order_id="ms261228-nbin-1-0"))
    monkeypatch.setattr(type(api), "quotes", lambda self, syms: {})
    fake.refuse = lambda b: "NO_MARKET" if b["order_type"] == "MARKET" else None
    api.work_order(lambda px, rem: dict(symbol=C, qty="1", side="sell", type="market", client_order_id="ms261228-nbout-1"), [None])
    assert fake.pos == {}


def test_check_places_and_closes_one_of_each(rig, tmp_path, monkeypatch):
    fake, clock, broker = rig
    monkeypatch.chdir(tmp_path)
    one = broker()
    monkeypatch.setattr(wb, "Webull", lambda d: one)
    monkeypatch.setattr(wb, "SPXW_AS", "SPXW")          # put back after the test
    monkeypatch.setattr(webull_bot.time, "sleep", clock.sleep)
    monkeypatch.setattr(nd, "price_now", lambda api, s: 693.4)
    webull_bot.check(True)
    assert fake.pos == {} and len(fake.sent) == 14      # seven orders, each closed again
    assert "M1" not in open(tmp_path / "logs/webull/check.log").read()


def test_karp_stops_while_an_order_could_still_fill(karp, monkeypatch):
    mb, api, fake, clock = karp
    fake.never_fill = True
    monkeypatch.setattr(fake, "cancel_order", lambda *a: (_ for _ in ()).throw(ConnectionError()))
    body = lambda px, rem: dict(symbol=C, qty="1", side="buy", limit_price=str(px), client_order_id="ms261228-nbin-1")
    assert api.work_order(body, [5.0, 5.02, 5.05], wait=6) == (0, None)
    assert len(fake.sent) == 1


def test_no_account_call_reaches_alpaca(karp):
    mb, api, fake, clock = karp
    with pytest.raises(RuntimeError):
        api.get("/v2/account")


# ---- the whole Night & Day bot, same made-up days, on both brokers

def on_webull(alpaca, tmp_path):
    fake = FakeWebull(lambda s: alpaca._option(s) if nd.is_option(s) else alpaca._fill_price(s), lambda: alpaca.clock)
    base = webull_bot.night_day_broker(nd, str(tmp_path / "wb"), account_file=str(tmp_path / "account.json"), trade=fake,
                                       limiter=wb.Limiter(10**6), sleep=lambda s: None, now=lambda: alpaca.clock)

    class Broker(base):
        now = lambda self: alpaca.clock
        sleep = lambda self, s: alpaca.sleep(s)
        bars = lambda self, *a: alpaca.bars(*a)
        snapshot = lambda self, s: alpaca.snapshot(s)
        option_quotes = lambda self, s: alpaca.option_quotes(s)
        spx_close = lambda self, d: alpaca.spx_close(d)
    b = Broker()
    b.wb.set_start()
    return b, fake


CANDLES = {"none": None, "strong up": (731.0, 732.0, 731.0, 732.0), "strong down": (732.0, 732.0, 731.0, 731.0)}


@pytest.mark.parametrize("candle", CANDLES)
@pytest.mark.parametrize("path", [nt.quiet, nt.rally, nt.crash_later, lambda j: 50 - 0.05 * j])
def test_same_trades_as_on_alpaca(make, tmp_path, path, candle):
    def play(on_wb):
        a = make(path)
        a.candle, a.spx_official = CANDLES[candle], 7345.0
        a.refuse_opg = True          # Webull sells right after the open, so let Alpaca do the same
        api, fake = on_webull(a, tmp_path) if on_wb else (a, None)
        for day in (nt.TODAY, nt.TOMORROW):
            a.clock = nd.at(day, 7, 40)
            first = a.equity()
            a.start_equity = lambda: first   # the real one gives the last close's balance, not the live one
            for _ in range(3):       # a day takes more than one run
                nd.Bot(api, day, nt.SESSIONS).run()
            if fake:                 # settle options like the broker does overnight
                for s in [s for s in fake.pos if nd.is_option(s)]:
                    k, call = int(s[-8:]) / 1000, s[-9] == "C"
                    fake.cash += fake.pos.pop(s) * 100 * max(7345 - k if call else k - 7345, 0)
            else:
                for s in [s for s in a.pos if nd.is_option(s)]:
                    k, call = int(s[-8:]) / 1000, s[-9] == "C"
                    a.cash += a.pos.pop(s) * 100 * max(7345 - k if call else k - 7345, 0)
        orders = api.orders(nd.at(nt.TODAY, 0, 0))
        return [(o["client_order_id"], o["symbol"], o["side"], float(o["filled_qty"]), float(o["filled_avg_price"] or 0))
                for o in orders if o["status"] == "filled"]
    alpaca, webull = play(False), play(True)
    assert alpaca and webull == alpaca
