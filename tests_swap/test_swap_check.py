import datetime as dt, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pytest, swap_check as sc

LILLY = ("This Schedule relates to the offer by Lilly to exchange up to an aggregate of 293,290,000 shares of common stock, no par value, "
         "of Elanco Animal Health Incorporated, an Indiana corporation, for outstanding shares of common stock, no par value, of Lilly, upon the terms.")
GE = ("relates to the offer by GE to exchange up to 705,270,833 shares of common stock, par value $0.001 per share, of Synchrony Financial, "
      "for shares of common stock, par value $0.06 per share, of GE, upon the terms.")


@pytest.mark.parametrize("t", [LILLY, GE, "<p>" + GE.replace(" shares", "&nbsp;shares") + "</p>"])
def test_finds_swaps(t):
    assert sc.find_swap(t)


def test_keeps_decimals():
    assert "$0.001" in sc.find_swap(GE)


@pytest.mark.parametrize("t", [
    "The Company is offering to exchange options to purchase shares of common stock for new options to purchase shares of common stock.",
    "offer to exchange its 5% convertible notes for shares of common stock of the company.",
    "offer to exchange warrants to purchase ordinary shares for ordinary shares.",
    "Offer or may postpone payment for Shares tendered, subject to Exchange Act Rule 13e-4, for shares of Class A Common Stock for shares withdrawn.",
    "offer to purchase for cash up to 1,000,000 shares of common stock."])
def test_ignores_others(t):
    assert sc.find_swap(t) is None


@pytest.fixture
def run(monkeypatch, tmp_path):
    def go(offers, text=LILLY, ok=True, argv=(), state=None):
        f = tmp_path / "s.json"; said = []
        if state: f.write_text(json.dumps(state))
        monkeypatch.setattr(sc, "STATE", f); monkeypatch.setenv("SEC_CONTACT", "x")
        monkeypatch.setattr(sc, "new_offers", offers); monkeypatch.setattr(sc, "sec", lambda *a: text)
        monkeypatch.setattr(sc, "tell", lambda m: (said.append(m), ok)[1]); monkeypatch.setattr(sys, "argv", ["x", *argv])
        code = 0
        try: sc.main()
        except SystemExit as e: code = e.code
        return said, code, json.loads(f.read_text()) if f.exists() else {}
    return go


today = dt.datetime.now(dt.timezone.utc).date()
START = {"done_through": str(today - dt.timedelta(days=8)), "sent": []}


def test_alerts_once_and_catches_up(run):
    said, code, st = run(lambda d: [("ELI LILLY", "edgar/a.txt")], state=START)
    assert len(said) == 1 and "ELI LILLY" in said[0] and not code
    assert st == {"done_through": str(today - dt.timedelta(days=1)), "sent": ["edgar/a.txt"]}
    assert run(lambda d: [("ELI LILLY", "edgar/a.txt")], state={**st, "done_through": START["done_through"]})[0] == []


def test_undelivered_alert_is_retried(run):
    _, code, st = run(lambda d: [("ELI LILLY", "edgar/a.txt")], ok=False, state=START)
    assert code and st.get("sent", []) == []


def test_sec_failure_is_reported_and_not_skipped(run):
    def bad(d): raise sc.SecError("HTTP 503")
    said, code, st = run(bad, state=START)
    assert code == 1 and "could not read" in said[0]
    first = next(d for i in range(1, 9) if (d := dt.date.fromisoformat(START["done_through"]) + dt.timedelta(days=i)).weekday() < 5)
    assert st["done_through"] < str(first)


def test_late_file_waits_but_old_holiday_is_passed(run):
    _, _, st = run(lambda d: None, state=START)
    left = (today - dt.date.fromisoformat(st["done_through"])).days
    assert 3 <= left <= 7


def test_never_trades():
    src = open(sc.__file__).read().lower()
    assert "alpaca" not in src and "webull" not in src and "apca" not in src
