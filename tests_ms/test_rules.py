"""Offline checks of the SPY option bot's trade rules. Usage: python -m pytest tests_ms"""
import datetime as dt
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import master_bot as mb

D = dt.date(2026, 12, 23)
C, P = "SPY261223C00728000", "SPY261223P00733000"


def order(tag, sym, side, qty, px, mine=True):
    order.n = getattr(order, "n", 0) + 1
    cid = f"ms261223-{tag}-{order.n}-0" if mine else "alpaca-liquidation"
    return dict(client_order_id=cid, symbol=sym, side=side, status="filled", filled_qty=str(qty), filled_avg_price=str(px))


class Api:
    feed, dry, base = "sip", False, "paper"

    def __init__(self, orders=()):
        self.orders = list(orders)

    def orders_today(self, d): return self.orders

    def positions(self):
        n = {}
        for o in self.orders:
            n[o["symbol"]] = n.get(o["symbol"], 0) + int(o["filled_qty"]) * (1 if o["side"] == "buy" else -1)
        return {s: dict(qty=str(q)) for s, q in n.items() if q}

    def quotes(self, syms): return {s: dict(bid=4.0, ask=4.02, mid=4.01) for s in syms}

    def work_order(self, body, prices, wait=20):
        b = body(prices[0], None)
        self.orders.append(dict(client_order_id=b["client_order_id"] + "-0", symbol=b["symbol"], side=b["side"], status="filled",
                                filled_qty=b["qty"], filled_avg_price=str(prices[0])))
        return int(b["qty"]), prices[0]


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(mb, "LOGDIR", str(tmp_path))
    ids = iter(range(1, 10000))
    monkeypatch.setattr(mb.time, "time", lambda: next(ids))

    def _make(orders=(), zone=None):
        b = mb.Bot(Api(orders), D)
        b.restore()
        b.equity, b.zone, b.sigma, b.prev_close = 10000.0, zone, None, None
        return b
    return _make


def feed(b, closes):
    """Range 100-101 in the first 3 bars, then one bar per close."""
    for j in range(3): b.day.rth[j] = dict(t=mb.at(D, 9, 30), o=100.5, h=101, l=100, c=100.5, v=1)
    for j, c in enumerate(closes, 3):
        b.day.rth[j] = dict(t=mb.at(D, 9, 30), o=c, h=c, l=c, c=c, v=1)
        b.re_step(j)


def test_zone_holds_70_percent_of_volume():
    lo, hi = mb.value_zone([(100.0 + i, 99.0 + i, 1000 if 4 <= i <= 6 else 10) for i in range(10)])
    assert 103 <= lo <= 104 and 106 <= hi <= 106.2     # most of the volume traded between 103 and 106


@pytest.mark.parametrize("up,S,blocked", [(True, 99, True), (True, 105, False), (True, 111, False),
                                          (False, 111, True), (False, 105, False), (False, 99, False)])
def test_zone_rule(up, S, blocked):
    assert mb.zone_blocks((100, 110), up, S) is blocked
    assert not mb.zone_blocks(None, up, S)


def test_loss_run():
    assert mb.loss_run_hit([-1, -2, -3], 3) and mb.loss_run_hit([5, -1, 0, -3, 9], 3)
    assert not mb.loss_run_hit([-1, -2, 3, -4], 3) and not mb.loss_run_hit([-1] * 5, 0)


def test_two_legs_can_share_one_contract(make):
    b = make([order("nbin", C, "buy", 2, 4), order("r15in", C, "buy", 1, 5), order("r15out", C, "sell", 1, 3)])
    assert (b.st["nb"]["open"], b.st["nb"]["qty"]) == (True, 2)
    assert b.st["r15"]["open"] is False
    assert b.st["closed"] == [-200] and b.st["realized"] == -200


def test_alpaca_liquidation_closes_the_trade(make):
    b = make([order("nbin", C, "buy", 1, 4), order("", C, "sell", 1, 6, mine=False)])
    assert b.st["nb"]["open"] is False and b.st["closed"] == [200]


def test_no_new_trades_after_three_losses_even_after_a_restart(make):
    o = [order(t, C, s, 1, p) for _ in range(3) for t, s, p in (("r15in", "buy", 4), ("r15out", "sell", 3.9))]
    b = make(o)
    b.trio_entry("nh", (20, True, 731.0))
    assert len(b.api.orders) == 6 and b.st["nh_done"]


def test_skipped_signal_uses_its_turn_and_is_followed_to_its_exit(make):
    b = make(zone=(200, 300))                  # price is far below last week's zone: calls are skipped, puts are not
    b.st.pop("rebuilt")
    feed(b, [102, 103])
    assert not b.api.orders and b.st["r15_n"] == 1 and b.st["r15_ghost"]["up"]
    feed(b, [102, 103, 100.5])                 # back inside: the skipped trade would have been sold here
    assert b.st["r15_ghost"] is None
    feed(b, [102, 103, 100.5, 100.5, 99])      # inside once more, then a close below: a put
    assert [o["side"] for o in b.api.orders] == ["buy"] and b.api.orders[0]["symbol"][9] == "P"
    assert b.st["r15_n"] == 2 and b.st["r15"]["open"]


def test_sizes_and_strike(make):
    b = make()
    b.trio_entry("nb", (10, True, 731.31))
    assert b.st["nb"]["symbol"] == C and b.st["nb"]["qty"] == 1      # 6% of $10k buys one at $4.01
    assert mb.trio_strike(False, 729.4, 3) == (733, "P")
