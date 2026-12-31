"""Rules of the Blend strategy. No broker calls, no state: the bot and the backtest both use this file.

Five published ideas. Four are traded once a day near the close, long only:
  TREND  TQQQ while QQQ closed above its 200-day average (Gayed 2016)
  RSI2   QQQ after a sharp 2-day dip inside an uptrend, until a close above the 5-day average (Connors 2008)
  IBS    QQQ or SPY for a day when the price is near the bottom of the day's range (Pagonidis 2013)
  TOM    QQQ from the 4th last trading day of a month to the 3rd of the next (Etula et al. 2020)
One is a day trade, looked at every half hour:
  NB     TQQQ or SQQQ while QQQ is outside its usual range for the time of day (Zarattini et al. 2024)
"""
import math

# Share of each idea. Chosen by the walk-forward code from data up to Dec 30 2026, for Jan to Jun 2027.
WEIGHTS = {"LRS QQQ 3x": 0.46, "RSI2 QQQ 5": 0.08, "RSI2 QQQ 10": 0.10, "RSI2 SPY 5": 0.09, "IBS QQQ 0.1": 0.39,
           "IBS QQQ 0.2": 0.05, "IBS SPY 0.1": 0.27, "IBS SPY 0.2": 0.13, "TOM QQQ": 0.39}
NB_WEIGHT = 0.36
FUNDS = ("QQQ", "SPY", "TQQQ")
MARGIN = {"QQQ": .5, "SPY": .5, "TQQQ": .75}
MARGIN_MAX = 0.95                  # of the balance
# A 7% market fall in one day must cost less than Murray's 20% limit.
SHOCK = {"QQQ": .07, "SPY": .07, "TQQQ": .21}
SHOCK_MAX = 0.19
NB_VOL, NB_VOL_DAYS, NB_MAX = 0.02, 14, 4.0   # aims at a 2% day, at most 4x (the paper's numbers)
DAY_MARGIN_MAX = 0.97


def mean(x):
    return sum(x) / len(x)


def stdev(x):
    m = mean(x)
    return math.sqrt(sum((v - m) ** 2 for v in x) / (len(x) - 1))


def rsi2_on(closes, below):
    """closes: at least 260 daily closes, the last one is the price now."""
    if len(closes) < 260:
        raise ValueError("RSI2 needs 260 days")
    closes = closes[-300:]
    up = down = 0.0
    held = False
    total = sum(closes[:200])
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        up, down = up / 2 + max(d, 0) / 2, down / 2 + max(-d, 0) / 2
        if i < 200:
            continue
        total += closes[i] - closes[i - 200]
        rsi = 100 * up / (up + down) if up + down > 0 else 50
        if held and closes[i] > mean(closes[i - 4:i + 1]):
            held = False
        elif not held and rsi < below and closes[i] > total / 200:
            held = True
    return held


def ibs(high, low, price):
    high, low = max(high, price), min(low, price)
    return (price - low) / (high - low) if high > low else 0.5


def month_turn(day, sessions):
    """True if QQQ is held overnight from `day`. sessions: trading days covering this whole month."""
    month = [d for d in sorted(sessions) if (d.year, d.month) == (day.year, day.month)]
    i = month.index(day)
    return i <= 1 or len(month) - 1 - i <= 4


def nb_size(closes):
    """Dollars of TQQQ or SQQQ per dollar of balance, from QQQ's daily closes up to yesterday."""
    c = closes[-NB_VOL_DAYS - 1:]
    r = [b / a - 1 for a, b in zip(c, c[1:])]
    return NB_WEIGHT * min(NB_MAX, NB_VOL / stdev(r)) / 3


def nb_side(side, price, vwap, day_open, prev_close, move):
    """Wanted side after a half-hour check: 1 up, -1 down, 0 nothing. side: what is held now."""
    upper, lower = max(day_open, prev_close) * (1 + move), min(day_open, prev_close) * (1 - move)
    if price > upper and price > vwap:
        return 1
    if price < lower and price < vwap:
        return -1
    if side > 0 and price < max(upper, vwap) or side < 0 and price > min(lower, vwap):
        return 0
    return side


def nb_room(size, held):
    """The size that fits next to the overnight holdings. held: {fund: times the balance}."""
    used = sum(held.get(f, 0.0) * MARGIN[f] for f in FUNDS)
    return max(0.0, min(size, (DAY_MARGIN_MAX - used) / MARGIN["TQQQ"]))


def targets(ideas, weights=None):
    """ideas: {name: 0 or 1}. Returns {fund: times the balance}."""
    out = dict.fromkeys(FUNDS, 0.0)
    for name, k in (weights or WEIGHTS).items():
        out["TQQQ" if name.startswith("LRS") else name.split()[1]] += k * ideas[name]
    cut = max(1.0, sum(out[f] * MARGIN[f] for f in FUNDS) / MARGIN_MAX,
              sum(out[f] * SHOCK[f] for f in FUNDS) / SHOCK_MAX)
    return {f: v / cut for f, v in out.items()}


def worth_trading(target, held):
    """Small size changes are left alone (both as times the balance)."""
    if target == 0:
        return held > 0
    return abs(target - held) > max(0.02, 0.10 * max(target, held))
