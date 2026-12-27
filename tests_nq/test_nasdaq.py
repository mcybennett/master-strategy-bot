"""Runs the bot through made-up days with a pretend broker. Usage: python -m pytest tests_nq"""
import csv
import datetime as dt

import pytest
from pretend_broker import PretendBroker, nq

DAYS = [d for d in (dt.date(2026, 3, 2) + dt.timedelta(days=i) for i in range(50)) if d.weekday() < 5]
TODAY = DAYS[25]


def minutes(path):
    """Minute rows from 4 AM to 8 PM; path(m) is the price m minutes after 4 AM."""
    return [(path(m), max(path(m), path(m + 1)) + .02, min(path(m), path(m + 1)) - .02, path(m + 1)) for m in range(960)]


def quiet(m):
    return 500 + 0.2 * ((m // 5) % 2)


def rally(m):          # quiet until 10:30 ET, then a clean climb
    return quiet(m) if m < 390 else 500 + 0.05 * (m - 390)


def fall(m):
    return 1000 - rally(m)


def fake_out(m):       # climbs until 11:20, then drops back to where it began and stays there
    return rally(m) if m < 440 else 502.5 - 0.25 * min(m - 440, 10)


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(nq, "LOG_DIR", str(tmp_path))
    monkeypatch.setattr(nq, "telegram", lambda t: None)

    def _make(path=quiet, half=(), day=TODAY):
        sessions = {d: (nq.at(d, 9, 30), nq.at(d, 13 if d in half else 16, 0)) for d in DAYS if d <= day}
        rows = {d: minutes(quiet) for d in DAYS}
        rows[TODAY] = minutes(path)
        api = PretendBroker({"sip": rows, "iex": rows}, sessions)
        api.clock = nq.at(day, 8, 40)
        api.log_dir = tmp_path
        return api
    return _make


def run(api, day=TODAY, stop_at=None):
    """Runs the day, handing over between runs. stop_at kills the job at that time."""
    if stop_at:
        real = api.sleep

        def sleep(s):
            real(s)
            if api.clock >= stop_at:
                raise KeyboardInterrupt
        api.sleep = sleep
        with pytest.raises(KeyboardInterrupt):
            while api.clock < stop_at:   # a run may hand over to the next one before then
                nq.Bot(api, day, api.sessions).run()
        api.sleep = real
        return
    for _ in range(4):
        if api.clock < nq.at(day, 15, 55):
            nq.Bot(api, day, api.sessions).run()


def trades(api):
    with open(api.log_dir / "trades.csv") as f:
        return list(csv.DictReader(f))


def test_quiet_day_does_nothing(make):
    api = make()
    run(api)
    assert not api.book


@pytest.mark.parametrize("path,side", [(rally, "long"), (fall, "short")])
def test_trend_is_held_to_the_close(make, path, side):
    api = make(path)
    run(api)
    t = trades(api)
    assert len(t) == 1 and t[0]["side"] == side and "Held to the close" in t[0]["symbol"] and float(t[0]["pnl"]) > 0
    assert not api.shares
    assert [o["status"] for o in api.book] == ["filled", "canceled", "filled"]
    assert nq.parse(api.book[-1]["submitted_at"]).strftime("%H:%M") == "15:55"


def test_stop_caps_the_loss(make):
    api = make(fake_out)
    run(api)
    t = trades(api)
    assert len(t) == 1 and "Stopped out" in t[0]["symbol"]
    assert -101 <= float(t[0]["pnl"]) < 0 and t[0]["side"] == "long"
    assert not api.shares


def test_size_never_over_the_limits(make):
    assert nq.shares(10000, 500, 0.5) == 38          # 2x balance x 0.97
    assert nq.shares(10000, 500, 4.96) == 20         # 1% risk
    api = make(rally)
    run(api)
    assert int(api.book[0]["qty"]) * 501 < 20000


def test_restart_keeps_the_trade_and_its_stop(make):
    api = make(rally)
    run(api, stop_at=nq.at(TODAY, 12, 0))
    held = dict(api.shares)
    assert held
    run(api)
    assert len(trades(api)) == 1 and sum(o["type"] == "stop" for o in api.book) == 1 and not api.shares


def test_missing_stop_is_put_back(make):
    api = make(rally)
    run(api, stop_at=nq.at(TODAY, 12, 0))
    api.book[1]["status"] = "canceled"
    run(api, stop_at=nq.at(TODAY, 12, 30))
    assert [o["status"] for o in api.book if o["type"] == "stop"] == ["canceled", "new"]
    assert api.book[1]["exact"] == api.book[2]["exact"]


def test_refused_stop_closes_at_once(make):
    api = make(rally)
    api.refuse_stops = True
    run(api)
    assert not api.shares and all(o["type"] == "market" for o in api.book)


def test_half_filled_entry(make):
    api = make(rally)
    api.half_fill = True
    run(api)
    assert int(trades(api)[0]["qty"]) == int(api.book[0]["qty"]) // 2 and not api.shares


def test_refused_size_tries_smaller(make):
    api = make(rally)
    api.refuse_above = 36
    run(api)
    assert len(trades(api)) == 1 and int(api.book[0]["qty"]) <= 36


def test_left_over_from_yesterday_is_closed_in_the_morning(make):
    api = make(rally)
    run(api, stop_at=nq.at(TODAY, 15, 0))
    api.book[1]["status"] = "expired"
    nxt = DAYS[26]
    api.sessions[nxt] = (nq.at(nxt, 9, 30), nq.at(nxt, 16, 0))
    api.clock = nq.at(nxt, 8, 40)
    run(api, nxt)
    assert not api.shares and nq.parse(api.book[2]["submitted_at"]).strftime("%H:%M") == "09:30"


def test_half_day_is_skipped(make):
    api = make(rally, half=(TODAY,))
    run(api)
    assert not api.book


def test_previous_close_after_a_half_day(make):
    api = make(half=(DAYS[24],))
    b = nq.Bot(api, TODAY, api.sessions)
    b.load_history()
    assert b.prev_close() == pytest.approx(quiet(540))   # the 1 PM close, not the 4 PM one


@pytest.mark.parametrize("symbol,cid", [("SPY", "ms-20260406-x"), ("QQQ", "nd-20260406-day-a-05-open")])
def test_stops_in_an_account_used_by_karp(make, symbol, cid):
    api = make(rally)
    api._add(symbol=symbol, side="buy", qty="1", client_order_id=cid, type="market")
    with pytest.raises(SystemExit):
        nq.Bot(api, TODAY, api.sessions).run()
    assert len(api.book) == 1


def test_late_signal_is_skipped(make):
    api = make(rally)
    run(api, stop_at=nq.at(TODAY, 9, 40))
    first = make(rally)
    run(first)
    signal_time = nq.parse(first.book[0]["submitted_at"])
    api.clock = signal_time + dt.timedelta(seconds=90)
    api.seen = None
    run(api)
    assert not api.book or nq.parse(api.book[0]["submitted_at"]) > signal_time + dt.timedelta(minutes=2)
