"""Runs the bot through made-up days with a pretend broker. Usage: python -m pytest tests"""
import datetime as dt

import pytest
from fake_alpaca import FakeAlpaca, nd

DAYS = [d for d in (dt.date(2026, 3, 2) + dt.timedelta(days=i) for i in range(60)) if d.weekday() < 5]
TODAY, TOMORROW = DAYS[30], DAYS[31]
SESSIONS = {d: (nd.at(d, 9, 30), nd.at(d, 16, 0)) for d in DAYS}


def bars(path):
    return {j: dict(o=path(j), c=path(j + 1), v=1000.0, vw=(path(j) + path(j + 1)) / 2) for j in range(78)}


def quiet(j):
    return 50 + 0.1 * (j % 2)


def rally(j):
    return 50 + 0.05 * j


def crash_later(j):
    return 50 + 0.05 * j if j < 40 else 52 - 0.3 * (j - 40)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(nd, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(nd, "telegram", lambda t: None)

    def _make(today=quiet, uptrend=True):
        prices = {s: {d: bars(quiet) for d in DAYS} for s in nd.FUNDS}
        for i, d in enumerate(DAYS):  # overnight gaps of about 1% up and down
            prices["SMH"][d] = bars(lambda j, k=1 + 0.005 * (-1) ** i: quiet(j) * k)
        prices["QQQ"][TODAY] = bars(today)
        daily = {"SMH": {dt.date(2025, 1, 1) + dt.timedelta(days=i): 40.0 if uptrend else 60.0 for i in range(500)}}
        api = FakeAlpaca(prices, daily, SESSIONS)
        api.clock = nd.at(TODAY, 7, 40)
        return api
    return _make


def run(api, day=TODAY, until=None):
    """`until` stops the run by raising at that time, like a killed job."""
    if until:
        real = api.sleep

        def sleep(s):
            real(s)
            if api.clock >= until:
                raise KeyboardInterrupt
        api.sleep = sleep
        with pytest.raises(KeyboardInterrupt):
            while api.clock < until:  # a run may hand over to the next one before then
                nd.Bot(api, day, SESSIONS).run()
        api.sleep = real
        return
    start = api.clock
    while api.clock < nd.at(day, 15, 55):
        nd.Bot(api, day, SESSIONS).run()
        assert api.clock > start or api.clock >= nd.at(day, 15, 55)


def ids(api, end):
    return [o["client_order_id"] for o in api.book if end in o["client_order_id"] and int(o["filled_qty"])]


def test_quiet_day_only_buys_the_night(make):
    api = make()
    run(api)
    assert ids(api, "-open") == [f"nd-{TODAY:%Y%m%d}-night-SMH-open", f"nd-{TODAY:%Y%m%d}-night-SOXL-open"]


def test_downtrend_stays_in_cash(make):
    api = make(uptrend=False)
    run(api)
    assert not api.book


def test_rally_opens_both_units_and_closes_them(make):
    api = make(rally, uptrend=False)
    run(api)
    assert len(ids(api, "-open")) == 2 and len(ids(api, "-close")) == 2 and not api.pos
    assert 0.78 < int(api.book[0]["qty"]) * 50 / 10000 < 0.84   # 0.83x per unit (shared account)
    assert api.cash > 10000


def test_reversal_flips_to_a_short_that_makes_money(make, monkeypatch):
    monkeypatch.setattr(nd, "VWAP_EXIT", True)   # the old VWAP exit, still available
    api = make(crash_later, uptrend=False)
    run(api)
    last = [o for o in api.book if o["client_order_id"].endswith("-open")][-1]
    row = nd.Bot.trade_row({o["client_order_id"]: o for o in api.book}, last["client_order_id"][:-5])
    assert row["side"] == "short" and row["pnl"] > 0 and not api.pos


def test_night_is_sold_at_the_open(make, monkeypatch):
    api = make()
    run(api)
    assert api.pos.get("SOXL") and api.pos.get("SMH")
    for s in nd.FUNDS:  # a green morning: everything opens above the buy price
        api.prices[s][TOMORROW] = bars(lambda j: quiet(j) * 1.05)
    api.clock = nd.at(TOMORROW, 7, 40)
    run(api, TOMORROW)
    sells = [o for o in api.book if "-close" in o["client_order_id"]]
    assert len(sells) == 2
    assert all(o["time_in_force"] == "opg" and nd.parse(o["filled_at"]).hour == 9 for o in sells)


def test_red_morning_waits_five_minutes(make):
    api = make()
    run(api)
    held = dict(api.pos)
    api.prices["SMH"][TOMORROW] = bars(lambda j: quiet(j) * 1.05)   # SMH green, SOXL red
    api.prices["SOXL"][TOMORROW] = bars(lambda j: quiet(j) * 0.97)
    api.clock = nd.at(TOMORROW, 7, 40)
    run(api, TOMORROW)
    sells = {o["symbol"]: o for o in api.book if "-close" in o["client_order_id"] and int(o["filled_qty"])}
    assert sells["SMH"]["time_in_force"] == "opg"
    soxl = sells["SOXL"]
    assert soxl["time_in_force"] == "day" and nd.parse(soxl["filled_at"]).strftime("%H:%M") == "09:35"
    assert int(soxl["filled_qty"]) == held["SOXL"]
    first_qqq = [o for o in api.book if "-day-" in o["client_order_id"]]
    assert all(nd.parse(o["submitted_at"]) > nd.parse(soxl["filled_at"]) for o in first_qqq)


@pytest.mark.parametrize("fault", ["unfilled", "killed run"])
def test_red_morning_sale_is_not_lost(make, fault):
    api = make()
    run(api)
    held = sum(api.pos.values())
    for s in nd.FUNDS:
        api.prices[s][TOMORROW] = bars(lambda j: quiet(j) * 0.97)
    api.clock = nd.at(TOMORROW, 7, 40)
    if fault == "unfilled":
        api.fail_fills = 2
        run(api, TOMORROW)
    else:
        run(api, TOMORROW, until=nd.at(TOMORROW, 9, 33))
        run(api, TOMORROW)
    sold = [o for o in api.book if "-close" in o["client_order_id"] and int(o["filled_qty"])]
    assert sum(int(o["filled_qty"]) for o in sold) == held
    assert all(nd.parse(o["filled_at"]) < nd.at(TOMORROW, 9, 40) for o in sold)


@pytest.mark.parametrize("fault", ["refused", "late start"])
def test_night_is_sold_at_market_if_the_auction_is_missed(make, fault):
    api = make()
    run(api)
    held = sum(api.pos.values())
    api.refuse_opg = fault == "refused"
    api.clock = nd.at(TOMORROW, 7, 40) if fault == "refused" else nd.at(TOMORROW, 9, 50)
    run(api, TOMORROW)
    assert sum(int(o["filled_qty"]) for o in api.book if "-close" in o["client_order_id"]) == held


def test_day_trade_is_held_to_355_and_sold_before_the_night_buy(make):
    api = make(crash_later)   # rally then crash: the old VWAP exit would have sold mid-day
    run(api)
    opens = [o for o in api.book if "-day-" in o["client_order_id"] and o["client_order_id"].endswith("-open")]
    closes = [o for o in api.book if "-day-" in o["client_order_id"] and "-close" in o["client_order_id"]
              and int(o["filled_qty"])]
    night = [o for o in api.book if "-night-" in o["client_order_id"] and o["client_order_id"].endswith("-open")]
    assert opens and all(o["side"] == "buy" for o in opens)        # no flip to a short
    assert closes and all(nd.parse(o["filled_at"]).strftime("%H:%M") == "15:55" for o in closes)
    assert night and all(nd.parse(n["submitted_at"]) >= max(nd.parse(c["filled_at"]) for c in closes) for n in night)
    assert "QQQ" not in api.pos


def test_no_night_buy_if_the_day_trade_cannot_be_sold(make):
    api = make(rally)
    run(api, until=nd.at(TODAY, 15, 50))
    assert api.pos.get("QQQ")
    api.fail_fills = 99
    run(api)
    assert not [o for o in api.book if "-night-" in o["client_order_id"]]


def test_unfilled_and_partial_closes_are_retried(make):
    for path in (rally, lambda j: 100 - rally(j)):  # a long day and a short day
        for fault in ("fail_fills", "partial_next"):
            api = make(path, uptrend=False)
            run(api, until=nd.at(TODAY, 15, 40))
            assert api.pos
            setattr(api, fault, True)
            run(api)
            assert not api.pos


def test_a_refused_size_is_tried_smaller(make):
    api = make(rally, uptrend=False)
    api.refuse_above = 180
    run(api)
    assert len(ids(api, "-open")) == 2 and all(int(o["qty"]) <= 180 for o in api.book)


def test_night_size_is_capped_for_the_15_percent_limit():
    single, triple = nd.night_size([0.001, -0.001] * 10)
    assert abs(single + 3 * triple - 2.55) < 0.01 and single * 0.5 + triple * 0.75 <= 0.971


def test_karl_night_is_flat():
    assert nd.night_size([0.05, -0.05] * 10) == nd.night_size([0.001, -0.001] * 10)


def test_night_size(monkeypatch):
    monkeypatch.setattr(nd, "NIGHT_FLAT", False)
    swing = lambda x: [x, -x] * 10
    assert nd.night_size(swing(0.05))[1] == 0 and nd.night_size(swing(0.05))[0] < 0.7
    for x in (0.001, 0.012, 0.015, 0.018, 0.03):
        single, triple = nd.night_size(swing(x))
        assert single * 0.5 + triple * 0.75 <= 0.971


def test_restarts_never_repeat_an_order(make):
    whole = make(crash_later)
    run(whole)
    cut = make(crash_later)
    for hour, minute in ((9, 35), (10, 1), (11, 45), (13, 31), (15, 31)):
        run(cut, until=nd.at(TODAY, hour, minute))
    run(cut)
    assert ids(cut, "-open") == ids(whole, "-open") and ids(cut, "-close") == ids(whole, "-close")


def test_late_start_does_not_open_old_signals(make):
    api = make(rally, uptrend=False)
    api.clock = nd.at(TODAY, 10, 20)
    run(api, until=nd.at(TODAY, 10, 29))
    assert not api.book


def test_early_close_day_does_nothing(make, monkeypatch):
    api = make(rally)
    monkeypatch.setitem(SESSIONS, TODAY, (nd.at(TODAY, 9, 30), nd.at(TODAY, 13, 0)))
    nd.Bot(api, TODAY, SESSIONS).run()
    assert not api.book


def test_wrong_account_is_refused(make):
    api = make()
    api.pos["AAPL"] = 3
    with pytest.raises(SystemExit):
        nd.Bot(api, TODAY, SESSIONS).run()


def test_shared_trio_options_are_allowed(make):
    api = make()
    api.pos["SPY261223C00690000"] = 1   # the SPY Trio bot's option in the same account
    nd.Bot(api, TODAY, SESSIONS).guard()  # must not stop


def test_margin_stays_inside_alpacas_limit(make):
    api = make(rally)
    run(api)
    assert 0.8 < api.max_margin <= 1
