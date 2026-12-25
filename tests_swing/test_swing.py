"""python -m pytest tests_swing"""
import csv
import datetime as dt

import pytest
from fake_broker import FakeBroker, sb

DAY = dt.date(2027, 1, 5)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """QQQ at 600 after a pullback, SMH quiet. Spread marks follow w['m'] (value of the long leg)."""
    monkeypatch.setattr(sb, "LOG_DIR", str(tmp_path))
    said = []
    monkeypatch.setattr(sb, "telegram", said.append)
    w = {"QQQ": 600.0, "SMH": 300.0, "mult": 1.0, "said": said, "dir": tmp_path}
    up = [(i * 0.5 + 501, i * 0.5 + 499, i * 0.5 + 500.0) for i in range(230)]
    dip = [(590, 580, 581.0)] * 3
    daily = lambda f, d: up + dip if f == "QQQ" else [(301, 299, 300.0)] * 230

    def chain(f, e, u, p):
        return {k: f"{f}{e:%y%m%d}{'C' if u else 'P'}{int(k * 1000):08d}" for k in map(float, range(570, 760, 5))}

    def mark(s, now):   # a straight-line price curve: 25 at the money, falling 0.3 per point
        k = sb.strike(s)
        return max(25 - (k - 600) * 0.32, 0.5) * w["mult"]
    w["api"] = FakeBroker(daily, lambda f, now: w[f], chain, mark, half=0.05)
    return w


def day(w, d, start=(12, 10), close=(16, 0)):
    api = w["api"]
    api.clock = sb.at(d, *start)
    sb.Bot(api, d, {d: (sb.at(d, 9, 30), sb.at(d, *close))}).run()


def test_buys_a_spread_within_half_the_balance(world):
    day(world, DAY)
    t, = sb.Bot(world["api"], DAY, {DAY: (sb.at(DAY, 9, 30), sb.at(DAY, 16, 0))}).trades()
    width = sb.strike(t.short) - sb.strike(t.long)
    assert t.fund == "QQQ" and t.up and width >= 30 and t.cost <= width / 3 + 0.2
    assert 100 * t.paid <= 5000 and 60 <= (sb.expiry_of(t.long) - DAY).days <= 95
    assert world["api"].clock.time() < dt.time(16)


def test_holds_then_sells_at_double_only_on_the_second_check(world):
    day(world, DAY)
    d2 = DAY + dt.timedelta(days=1)
    day(world, d2, start=(12, 10))
    assert world["api"].pos
    world["mult"] = 2.3
    d3 = d2 + dt.timedelta(days=1)
    day(world, d3)
    assert not world["api"].pos
    sold = world["api"].book[-1]
    assert sb.parse(sold["filled_at"]).time() >= dt.time(12, 30)
    rows = list(csv.DictReader(open(world["dir"] / "trades.csv")))
    assert len(rows) == 1 and float(rows[0]["pnl"]) > 0
    assert any("doubled" in s for s in world["said"])


def test_sells_at_half(world):
    day(world, DAY)
    world["mult"] = 0.45
    day(world, DAY + dt.timedelta(days=1))
    assert not world["api"].pos and any("lost half" in s for s in world["said"])


def test_no_new_trade_on_the_day_it_sold(world):
    day(world, DAY)
    world["mult"] = 0.45
    day(world, DAY + dt.timedelta(days=1))
    assert sum("-open" in o["client_order_id"] and o["filled_qty"] != "0" for o in world["api"].book) == 1


def test_sells_21_days_before_expiry(world):
    day(world, DAY)
    e = sb.expiry_of(next(iter(world["api"].pos)))
    day(world, e - dt.timedelta(days=22))
    assert world["api"].pos
    day(world, e - dt.timedelta(days=21))
    assert not world["api"].pos


def test_unfilled_entry_is_cancelled_and_not_repeated(world):
    world["api"].fill = "never"
    day(world, DAY)
    assert not world["api"].pos and all(o["status"] == "canceled" for o in world["api"].book)
    assert any("did not fill" in s for s in world["said"])


def test_partial_fill_is_finished_and_counted(world):
    world["api"].fill = "half"
    day(world, DAY)
    world["mult"] = 0.45
    day(world, DAY + dt.timedelta(days=1))
    assert not world["api"].pos


def test_stuck_cancel_sends_nothing_more(world):
    world["api"].fill, world["api"].live_cancel = "never", False
    day(world, DAY)
    assert len(world["api"].book) == 1


@pytest.mark.parametrize("cash", [2400.0, 98000.0])
def test_plan_ends(world, cash):
    world["api"].cash = cash
    day(world, DAY)
    assert not world["api"].book


def test_plan_ends_after_a_year(world):
    day(world, DAY)
    world["mult"] = 0.45
    day(world, DAY + dt.timedelta(days=1))
    n = len(world["api"].book)
    world["mult"] = 1.0
    day(world, DAY + dt.timedelta(days=370))
    assert len(world["api"].book) == n


def test_refuses_an_account_someone_else_uses(world):
    api = world["api"]
    api.clock = sb.at(DAY, 12, 10) - dt.timedelta(days=1)
    api._add("nd-20270104-day-a-05-open", symbol="SPY", side="buy")
    with pytest.raises(SystemExit):
        day(world, DAY)


def test_refuses_without_level_3(world):
    world["api"].level = 2
    with pytest.raises(SystemExit):
        day(world, DAY)


def test_early_exercise_closes_everything(world):
    day(world, DAY)
    api = world["api"]
    short = next(s for s, q in api.pos.items() if q < 0)
    n = -api.pos.pop(short)
    api.pos["QQQ"] = -100 * n
    d2 = DAY + dt.timedelta(days=1)
    day(world, d2)
    assert not api.pos


def test_after_early_exercise_the_bot_can_trade_again(world):
    test_early_exercise_closes_everything(world)
    bot = sb.Bot(world["api"], DAY, {DAY: (sb.at(DAY, 9, 30), sb.at(DAY, 16, 0))})
    t, = bot.trades()
    assert t.left == 0 and t.closed_on == DAY + dt.timedelta(days=1)
    # paid 9.70; got the short strike for the shares bought back at 600, and 25.00 for the long call
    assert t.pnl == pytest.approx(100 * t.bought * (sb.strike(t.short) - 600 + 25 - t.cost), rel=1e-6)


def test_flat_early_run_hands_over(world):
    day(world, DAY, start=(9, 40))
    assert not world["api"].book


def test_half_day_enters_before_the_early_close(world):
    day(world, DAY, start=(9, 40), close=(13, 0))
    assert world["api"].pos and world["api"].clock.time() < dt.time(13)
