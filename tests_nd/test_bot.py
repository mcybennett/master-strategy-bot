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


# ---- the 3:50 PM ET candle

UP, DOWN, WEAK = (734.00, 734.52, 733.98, 734.50), (734.50, 734.52, 733.98, 734.00), (734.00, 734.52, 733.98, 734.30)
SPX_ID = f"nd-{TODAY:%Y%m%d}-spx-"


def spx(api):
    return [o for o in api.book if o["client_order_id"].startswith(SPX_ID)]


def chips(api):
    return {o["symbol"]: int(o["filled_qty"]) for o in api.book if "-night-" in o["client_order_id"]}


def log_rows():
    with open(f"{nd.LOG_DIR}/trades.csv") as f:
        return list(nd.csv.DictReader(f))


def test_candle_and_strike_rules():
    bar = lambda *x: dict(zip("ohlc", x))
    assert nd.candle_body(bar(10, 11, 10, 10.7)) == pytest.approx(0.7) and nd.strong(nd.candle_body(bar(10, 11, 10, 10.7))) == 1
    assert nd.strong(nd.candle_body(bar(10.7, 11, 10, 10))) == -1 and nd.strong(0.69) == 0 == nd.strong(None)
    assert nd.candle_body(bar(10, 10, 10, 10)) == 0
    assert nd.spx_symbol(TODAY, 1, 7330) == f"SPXW{TODAY:%y%m%d}C07330000"
    for level, call, put in ((7340, 7330, 7350), (7342.4, 7330, 7350), (7342.6, 7335, 7355), (7337.4, 7325, 7345)):
        assert (nd.spx_strike(1, level), nd.spx_strike(-1, level)) == (call, put)
    assert nd.spx_contracts(10000, 12.5) == 1 and nd.spx_contracts(10000, 12.6) == 0
    assert nd.spx_contracts(100000, 12.5) == 4 and nd.spx_contracts(10 ** 7, 12.5) == 25
    assert nd.spx_tick(11.62) == 11.7 and nd.spx_tick(11.6) == 11.6 and nd.spx_tick(2.51) == 2.55


def test_strong_up_buys_a_call_and_skips_the_chips(make):
    api = make()
    api.candle, api.spx_official = UP, 7348.0
    run(api)
    (o,) = spx(api)
    assert o["symbol"] == f"SPXW{TODAY:%y%m%d}C07330000" and int(o["filled_qty"]) == 1
    assert nd.at(TODAY, 15, 51) <= nd.parse(o["submitted_at"]) < nd.at(TODAY, 15, 51, 30)
    assert not chips(api)
    (row,) = [r for r in log_rows() if r["symbol"].startswith("SPXW")]
    assert row["symbol"] == "SPXW 7330 call (3:50 candle)" and float(row["exit_price"]) == 18
    assert float(row["pnl"]) == pytest.approx((18 - float(o["filled_avg_price"])) * 100)


def test_strong_down_buys_a_put_and_shrinks_the_chips(make):
    plain, api = make(), make()
    run(plain)
    api.candle, api.spx_official = DOWN, 7360.0
    run(api)
    (o,) = spx(api)
    assert o["symbol"] == f"SPXW{TODAY:%y%m%d}P07350000"
    cost = float(o["filled_avg_price"]) * 100
    for s in ("SMH", "SOXL"):
        assert chips(api)[s] == pytest.approx(chips(plain)[s] * (1 - cost / 10000), abs=2)
    assert api.max_margin <= 1
    assert [float(r["pnl"]) for r in log_rows()] == [pytest.approx(-cost)]   # settled worthless


def test_the_option_fits_next_to_two_qqq_units(make):
    api = make(rally)
    api.candle = DOWN
    run(api)
    assert spx(api) and "QQQ" not in api.pos and chips(api) and api.max_margin <= 1


@pytest.mark.parametrize("candle", [WEAK, None])
def test_no_strong_candle_changes_nothing(make, candle):
    plain, api = make(rally), make(rally)
    run(plain)
    api.candle = candle
    run(api)
    assert not spx(api) and api.book == plain.book


def test_each_rule_has_its_own_switch(make, monkeypatch):
    monkeypatch.setattr(nd, "SPX_350", False)
    api = make()
    api.candle = UP
    run(api)
    assert not spx(api) and not chips(api)
    monkeypatch.setattr(nd, "SPX_350", True)
    monkeypatch.setattr(nd, "SKIP_350", False)
    api = make()
    api.candle = UP
    run(api)
    assert spx(api) and chips(api)


@pytest.mark.parametrize("fault", ["refused", "wide", "expensive", "no fill", "crash"])
def test_a_failed_spx_trade_never_stops_the_355_orders(make, monkeypatch, fault):
    api = make(rally)
    api.candle = DOWN
    if fault == "refused":
        api.refuse_options = True
    elif fault == "wide":
        api.spread = 5
    elif fault == "expensive":
        monkeypatch.setattr(nd, "SPX_ONE_LOT", 0.10)
    elif fault == "no fill":
        api.limit_fills = [0, 0, 0]
    else:
        api.option_quotes = lambda symbols: 1 / 0
    run(api)
    assert not any(int(o["filled_qty"]) for o in spx(api)) and "QQQ" not in api.pos and chips(api)
    assert all(o["status"] in nd.DONE for o in api.book)


def test_partial_fills_add_up(make):
    api = make()
    api.cash = 100000.0
    api.candle, api.spx_official, api.limit_fills = DOWN, 7340.0, [1, 0]
    run(api)
    a, b, c = spx(api)
    want = nd.spx_contracts(100000, 11.7)
    assert (int(a["filled_qty"]), int(b["filled_qty"]), int(c["filled_qty"])) == (1, 0, want - 1)
    assert [r["qty"] for r in log_rows()] == [str(want)]


def test_a_killed_run_does_not_buy_twice_and_the_trade_is_logged_once(make):
    api = make()
    api.candle, api.spx_official = DOWN, 7340.0
    run(api, until=nd.at(TODAY, 15, 52))
    run(api)
    assert len(spx(api)) == 1 and chips(api)["SMH"]
    for _ in range(2):
        nd.Bot(api, TODAY, SESSIONS).run()   # spare runs after the close
    assert len(log_rows()) == 1
    api.pos = {s: q for s, q in api.pos.items() if not nd.is_option(s)}   # settled overnight
    api.clock = nd.at(TOMORROW, 7, 40)
    api.candle = None
    run(api, TOMORROW)
    assert len([r for r in log_rows() if r["symbol"].startswith("SPXW")]) == 1


def test_a_close_that_comes_late_is_logged_the_next_day(make):
    api = make()
    api.candle = DOWN
    run(api)
    assert not log_rows()
    api.pos = {s: q for s, q in api.pos.items() if not nd.is_option(s)}
    api.clock, api.candle, api.spx_official = nd.at(TOMORROW, 7, 40), None, 7340.0
    run(api, TOMORROW)
    assert [r["date"] for r in log_rows() if r["symbol"].startswith("SPXW")] == [str(TODAY)]


def test_an_order_whose_answer_was_lost_is_still_followed(make):
    api = make()
    api.candle, api.limit_fills = DOWN, [0]
    real = api.submit_limit

    def lost(*args):
        real(*args)
        raise nd.ApiError(422, "client_order_id must be unique")
    api.submit_limit = lost
    run(api)
    assert [o["status"] for o in spx(api)] == ["canceled", "filled"]


# ---- Dec 30 2026: a QQQ close counted wrongly, and a late afternoon run

def test_a_lagging_order_list_does_not_buy_one_share_too_many(make):
    api = make(lambda j: 100 - rally(j))   # a falling day: both units short
    run(api, until=nd.at(TODAY, 15, 40))
    a, b = (int(o["qty"]) for o in api.book)
    assert api.pos == {"QQQ": -a - b}
    api.list_lag = 1
    run(api)
    closes = [int(o["qty"]) for o in api.book if "-day-" in o["client_order_id"] and "-close" in o["client_order_id"]]
    assert closes == [a, b] and "QQQ" not in api.pos
    assert chips(api)                       # the overnight buy still happens
    assert [r["qty"] for r in log_rows() if "QQQ" in r["symbol"]] == [str(a), str(b)]


def order(cid, side, qty, price, when, filled=None):
    return {"id": cid, "client_order_id": cid, "symbol": "QQQ", "side": side, "qty": str(qty), "time_in_force": "day",
            "status": "filled", "filled_qty": str(filled or qty), "filled_avg_price": str(price),
            "submitted_at": f"2026-12-30T{when}Z", "filled_at": f"2026-12-30T{when}Z"}


DEC30 = [order("nd-20261230-day-a-59-open", "sell", 12, 665.811666, "19:38:01"),
         order("nd-20261230-day-b-59-open", "sell", 12, 665.81, "19:38:02"),
         order("nd-20261230-day-a-59-close1", "buy", 12, 670.88, "20:55:05"),
         order("nd-20261230-day-a-59-close2", "buy", 1, 670.45, "20:55:18"),
         order("nd-20261230-day-b-59-close1", "buy", 11, 670.2, "20:55:36")]


def test_dec_30_orders_add_up():
    orders = {o["client_order_id"]: o for o in DEC30}
    a, b = (nd.Bot.trade_row(orders, f"nd-20261230-day-{u}-59") for u in "ab")
    assert (a["qty"], a["exit_price"], a["pnl"]) == (12, 670.88, -60.82)
    assert (b["qty"], b["pnl"]) == (12, -52.93)     # together the -$113.75 the account lost
    assert not nd.Bot.open_trades(nd.Bot.__new__(nd.Bot), orders)


def test_yesterdays_extra_share_does_not_touch_todays_trades(make):
    """The Dec 30 orders, moved to the day before: no warning, no stray order, chips bought as usual."""
    plain, api = make(lambda j: 100 - rally(j)), make(lambda j: 100 - rally(j))
    run(plain)
    yesterday = DAYS[29]
    for o in DEC30:
        o = {k: v.replace("20261230", f"{yesterday:%Y%m%d}").replace("2026-12-30", str(yesterday)) if isinstance(v, str) else v
             for k, v in o.items()}
        api.book.append({**o, "id": str(len(api.book))})
    run(api)
    assert ids(api, "")[5:] == ids(plain, "") and "QQQ" not in api.pos and chips(api)
    text = open(f"{nd.LOG_DIR}/bot-{TODAY}.log").read()
    assert "WARNING" not in text


def test_extra_shares_never_count_for_another_day_or_side():
    orders = {o["client_order_id"]: dict(o) for o in DEC30}
    orders["nd-20261230-day-b-59-open"]["side"] = "buy"
    assert [t["qty"] for t in nd.Bot.open_trades(nd.Bot.__new__(nd.Bot), orders)] == [1]


@pytest.mark.parametrize("ready,last", [(True, "13:00"), (None, "13:00"), (False, "14:00")])
def test_handover_waits_for_the_next_run(make, monkeypatch, ready, last):
    monkeypatch.setattr(nd.standby, "running", lambda part: ready)
    api = make()
    api.clock = nd.at(TODAY, 8, 35)
    checks = []
    monkeypatch.setattr(nd.Bot, "check", lambda self, j: checks.append(nd.bar_end(TODAY, j).strftime("%H:%M")))
    nd.Bot(api, TODAY, SESSIONS).run()
    assert checks[-1] == last and not chips(api)
