"""The contest score: annualised MPPM (gamma = 10) over UTC calendar-day splits."""
import math

GAMMA = 10
LIQUIDATED = -100.0
RF_DAILY = 0.04 / 365  # makes an all-cash week score about -0.04, as the rules describe
DAY = 86400


def growth(r, rf=RF_DAILY):
    """g_t for one split: small is good, 1 is flat."""
    return ((1 + r) / (1 + rf)) ** (1 - GAMMA)


def mppm(returns, rf=RF_DAILY, liquidated=False):
    if liquidated or any(1 + r <= 0 for r in returns):
        return LIQUIDATED
    return 365 / (1 - GAMMA) * math.log(sum(growth(r, rf) for r in returns) / len(returns))


def budget(target, splits):
    """The largest sum of g_t over all splits that still scores `target`."""
    return splits * math.exp(target * (1 - GAMMA) / 365)


def split_edges(start, end):
    """[start, midnight, ..., end] in unix seconds: UTC days, the first and last partial."""
    edges = [start]
    t = (int(start) // DAY + 1) * DAY
    while t < end:
        edges.append(t)
        t += DAY
    return edges + [end]


def returns_from_equity(equities):
    """Split returns from equity at each edge."""
    return [b / a - 1 for a, b in zip(equities, equities[1:])]


def max_drawdown(equities):
    peak, worst = equities[0], 0.0
    for e in equities:
        peak = max(peak, e)
        worst = max(worst, 1 - e / peak)
    return worst
