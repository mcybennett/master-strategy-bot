import datetime as dt

import pytest
from fake_blend import Fake, bl, nd

core = bl.core
DAYS = [d for d in (dt.date(2025, 1, 1) + dt.timedelta(days=i) for i in range(560)) if d.weekday() < 5]
TODAY = dt.date(2026, 6, 10)          # not near a month end
SESSIONS = {d: (nd.at(d, 9, 30), nd.at(d, 16, 0)) for d in DAYS if d >= dt.date(2026, 5, 15)}


def path(f):
    return {j: dict(o=f(j), h=max(f(j), f(j + 1)), l=min(f(j), f(j + 1)), c=f(j + 1), v=1000.0) for j in range(78)}


def mid(j):       # small wiggle, ends mid-range
    return 100 + (0.2 if j % 4 == 1 else -0.2 if j % 4 == 3 else 0)


def rally(j):
    return 100 + 0.04 * j


def drop(j):
    return 100 - 0.04 * j


def back(j):      # breaks out, then falls back inside
    return 100 + 0.1 * j if j < 20 else 100


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(bl, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(bl, "telegram", lambda t: None)
    monkeypatch.setattr(bl.standby, "running", lambda part: True)

    def _make(today=mid, trend=True, day=TODAY):
        near = [d for d in DAYS if day - dt.timedelta(days=40) <= d <= day]
        five = {s: {d: path(mid) for d in near} for s in ("QQQ", "SPY", "TQQQ", "SQQQ")}
        five["QQQ"][day] = path(today)
        five["TQQQ"][day] = path(lambda j: 50 * (1 + 3 * (today(j) / 100 - 1)))
        five["SQQQ"][day] = path(lambda j: 30 * (1 - 3 * (today(j) / 100 - 1)))
        base = [(d, (90 if trend else 110) + (10 if trend else -10) * min(1, i / 300) + 0.4 * (i % 2)) for i, d in enumerate(DAYS)]
        base = [(d, 100.0 if trend and d == max(x for x in DAYS if x < day) else c) for d, c in base]
        api = Fake(five, {"QQQ": base, "SPY": base}, SESSIONS)
        api.clock = nd.at(day, 9, 35)
        return api
    return _make


def run(api, day=TODAY, times=3):
    for _ in range(times):            # morning run, afternoon run, spare run
        if api.clock < nd.at(day, 15, 58):
            bl.Bot(api, day, SESSIONS).run()


def names(api, part):
    return [c for c in api.book if part in c]


def test_quiet_uptrend_holds_only_tqqq(make):
    api = make()
    run(api)
    assert set(api.pos) == {"TQQQ"} and not names(api, "-nb-")
    assert api.holdings()["TQQQ"][1] / api.equity() == pytest.approx(core.WEIGHTS["LRS QQQ 3x"], abs=0.01)


def test_quiet_downtrend_stays_in_cash(make):
    api = make(trend=False)
    run(api)
    assert not api.book


def test_rally_day_trade_is_sold_and_trend_bought(make):
    api = make(rally)
    run(api)
    assert len(names(api, "-open")) == 1 and len(names(api, "-close")) == 1
    o = api.book[names(api, "-close")[0]]
    assert o["symbol"] == "TQQQ" and o["at"] >= nd.at(TODAY, 15, 50) and set(api.pos) == {"TQQQ"}


def test_drop_buys_sqqq_and_never_keeps_it(make):
    api = make(drop, trend=False)
    run(api)
    assert api.book[names(api, "-open")[0]]["symbol"] == "SQQQ" and "SQQQ" not in api.pos
    assert set(api.pos) == {"QQQ", "SPY"} or set(api.pos) == {"QQQ"}   # the weak close is an IBS buy


def test_day_trade_leaves_when_back_inside(make):
    api = make(back)
    run(api)
    assert all(api.book[c]["at"] < nd.at(TODAY, 12, 0) for c in names(api, "-close")) and names(api, "-close")


def test_day_trade_keeps_the_overnight_tqqq(make):
    api = make(back)
    api.pos, api.cash = {"TQQQ": 92.0}, 5400.0
    run(api)
    assert names(api, "-open") and 85 < api.pos["TQQQ"] < 99


def test_second_run_changes_nothing(make):
    api = make(rally)
    run(api)
    api.sleep(120)
    n, pos = len(api.book), dict(api.pos)
    bl.Bot(api, TODAY, SESSIONS).run()
    assert len(api.book) == n and api.pos == pos


def test_killed_run_is_picked_up(make):
    api = make(rally)
    real = api.sleep

    def sleep(s):
        real(s)
        if api.clock > nd.at(TODAY, 13, 10):
            raise KeyboardInterrupt
    api.sleep = sleep
    with pytest.raises(KeyboardInterrupt):
        run(api)
    assert api.pos
    api.sleep = real
    run(api)
    assert len(names(api, "-open")) == 1 and len(names(api, "-close")) == 1


def test_refused_buy_is_tried_smaller(make):
    api = make()
    api.refuse = [True]
    run(api, times=2)
    assert names(api, "TQQQ-buy-1") and api.holdings()["TQQQ"][1] / api.equity() == pytest.approx(0.46 * 0.9, abs=0.01)


def test_unfilled_day_sale_is_tried_again(make):
    api = make(drop, trend=False)
    api.unfilled = [False, True]
    run(api)
    assert "SQQQ" not in api.pos and len(names(api, "-close")) == 2


def test_missing_prices_leave_holdings_alone(make):
    api = make()
    api.pos, api.cash = {"TQQQ": 20.0, "QQQ": 5.0}, 8000.0
    api.down = {"QQQ"}
    run(api)
    assert api.pos["TQQQ"] == 20 and api.pos["QQQ"] == 5


def test_early_close_and_too_late(make, monkeypatch):
    api = make()
    s = dict(SESSIONS)
    s[TODAY] = (nd.at(TODAY, 9, 30), nd.at(TODAY, 13, 0))
    bl.Bot(api, TODAY, s).run()
    assert not api.book
    api.clock = nd.at(TODAY, 15, 59)
    bl.Bot(api, TODAY, SESSIONS).run()
    assert not api.book


def test_left_over_sqqq_is_sold(make):
    api = make()
    api.pos, api.clock = {"SQQQ": 10.0}, nd.at(TODAY, 9, 0)
    run(api)
    assert "SQQQ" not in api.pos


def test_limits():
    everything = core.targets(dict.fromkeys(core.WEIGHTS, 1.0))
    assert sum(everything[f] * core.MARGIN[f] for f in core.FUNDS) <= core.MARGIN_MAX + 1e-9
    assert sum(everything[f] * core.SHOCK[f] for f in core.FUNDS) <= core.SHOCK_MAX + 1e-9 < 0.20
    assert core.nb_room(0.5, everything) * 0.75 + sum(everything[f] * core.MARGIN[f] for f in core.FUNDS) <= 0.971


def test_month_turn():
    month = [d for d in DAYS if (d.year, d.month) == (2026, 6)]
    held = [core.month_turn(d, SESSIONS) for d in month]
    assert held == [True, True] + [False] * (len(month) - 7) + [True] * 5
