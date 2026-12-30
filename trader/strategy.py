"""Pure strategy and risk maths. The backtest and the live bot call exactly this code."""
import math

from .scoring import budget, growth

LIQ_BUFFER = 0.17    # cut positions when an adverse move this size would liquidate: covers an instant
                     # 15% gap, and every hour since 2023 for a basket of large coins but one (35%)
MAX_BASE_GROSS = 3    # 3.5 and more failed the 15% gap test (over 0.5% of windows liquidated)
LIQ_ROOM = 0.03      # orders keep this much more than the buffer, so a cut is not needed at once
MAINTENANCE = 0.10   # assumed when the venue does not say: half of the 20% initial margin at 5x
TOP_N = 8            # coins traded: the most traded of the pool over the last week
MIN_HISTORY = 24 * 30
BAND = 0.25          # relative change of one coin's weight that is worth an order


# ---- signals: closed bars in, one value in [-1, 1] per bar out; value i uses bars 0..i only ----

def momentum(c, h, l, n):
    out, var = [0.0] * len(c), 0.0
    for i in range(1, len(c)):
        r = math.log(c[i] / c[i - 1])
        var = r * r if i == 1 else var + (r * r - var) / 60
        if i >= n and var > 0:
            z = math.log(c[i] / c[i - n]) / math.sqrt(var * n)
            out[i] = math.tanh(z) if abs(z) > 0.25 else 0.0
    return out


def breakout(c, h, l, n):
    """Enter on a close beyond the last n bars, leave on a close beyond the opposite n/2 bars."""
    out, s, half = [0.0] * len(c), 0.0, max(2, n // 2)
    for i in range(n, len(c)):
        if c[i] > max(h[i - n:i]):
            s = 1.0
        elif c[i] < min(l[i - n:i]):
            s = -1.0
        elif s > 0 and c[i] < min(l[i - half:i]) or s < 0 and c[i] > max(h[i - half:i]):
            s = 0.0
        out[i] = s
    return out


def reversion(c, h, l, n):
    """Fade moves of 2 sd from the n-bar mean while the market is ranging."""
    out, s = [0.0] * len(c), 0.0
    for i in range(n, len(c)):
        w = c[i - n + 1:i + 1]
        m = sum(w) / n
        sd = math.sqrt(sum((x - m) ** 2 for x in w) / n)
        z = (c[i] - m) / sd if sd > 0 else 0.0
        path = sum(abs(a - b) for a, b in zip(w, w[1:]))
        ranging = path > 0 and abs(w[-1] - w[0]) / path < 0.35
        if s and (s * z >= -0.3 or s * z < -3.5):
            s = 0.0
        if not s and ranging and 2 <= abs(z) <= 3.5:
            s = -1.0 if z > 0 else 1.0
        out[i] = s
    return out


def always_long(c, h, l, n):
    return [1.0] * len(c)


SIGNALS = {"momentum": momentum, "breakout": breakout, "reversion": reversion, "equal": always_long}
PARAMS = {  # (bar hours, lookback bars)
    "momentum": [(1, 24), (1, 72), (1, 168), (4, 12), (4, 42), (4, 84)],
    "breakout": [(1, 24), (1, 72), (1, 168), (4, 12), (4, 30), (4, 60)],
    "reversion": [(1, 24), (1, 48), (1, 96), (4, 12), (4, 24), (4, 48)],
    "equal": [(4, 1)],
}


def resample(t, c, h, l, hours):
    """Hourly bars (open times in seconds) to closed `hours` bars on UTC boundaries.

    Also returns, for every hourly bar, the index of the last closed big bar (-1: none)."""
    if hours == 1:
        return c, h, l, list(range(len(c)))
    C, H, L, idx, hi, lo = [], [], [], [], None, None
    for i in range(len(c)):
        hi = h[i] if hi is None else max(hi, h[i])
        lo = l[i] if lo is None else min(lo, l[i])
        if (t[i] // 3600 + 1) % hours == 0:
            C.append(c[i]); H.append(hi); L.append(lo)
            hi = lo = None
        idx.append(len(C) - 1)
    return C, H, L, idx


def signal_series(name, param, t, c, h, l):
    """Signal as known at the close of every hourly bar."""
    C, H, L, idx = resample(t, c, h, l, param[0])
    s = SIGNALS[name](C, H, L, param[1])
    return [s[k] if k >= 0 else 0.0 for k in idx]


def daily_vol(c):
    """Daily volatility known at each hourly close (three-day exponential memory)."""
    out, var = [0.0] * len(c), 0.0
    for i in range(1, len(c)):
        r = math.log(c[i] / c[i - 1])
        var = r * r if i == 1 else var + (r * r - var) / 72
        out[i] = max(0.005, math.sqrt(var * 24))
    return out


def weights(signals, vols, gross, equal=False):
    """Signed weights (fraction of equity): inverse-volatility, |sum| <= gross, one coin <= gross/2."""
    raw = {k: s if equal else s / vols[k] for k, s in signals.items() if s and vols[k] > 0}
    total = sum(abs(x) for x in raw.values())
    if not total or gross <= 0:
        return {}
    cap = gross / 2
    return {k: max(-cap, min(cap, x / total * gross)) for k, x in raw.items()}


def worth_trading(target, current):
    """Skip small adjustments (weights as shares of equity); always finish a close or a flip."""
    if not target or target * current < 0:
        return bool(target or current)
    return abs(target - current) >= max(0.05, BAND * max(abs(target), abs(current)))


# ---- risk that follows from the target score ----

def needed_per_day(target, done, today, today_left, later):
    """Equal daily log gain that still reaches `target`; inf when nothing can.

    done: returns of closed splits; today: return of the open split so far; today_left: share of
    a day left in it; later: lengths of the splits after it, in days."""
    goal = budget(target, len(done) + 1 + len(later)) - sum(growth(r) for r in done)
    parts = [(growth(today), -9 * today_left)] + [(growth(0), -9 * d) for d in later]

    def total(x):
        s = 0.0
        for g, k in parts:
            s += g * math.exp(k * x)
        return s

    if total(0) <= goal:
        return 0.0
    if total(1.0) > goal:
        return math.inf
    a, b = 0.0, 1.0
    for _ in range(20):
        m = (a + b) / 2
        a, b = (m, b) if total(m) > goal else (a, m)
    return b


def limits(target, need, buffer=LIQ_BUFFER):
    """Loss limits as fractions of equity, scaled by the daily gain the target asks for."""
    need = min(need, 0.05)

    def lim(k, lo, hi):
        return round(max(lo, min(hi, k * need)), 4)

    return {
        "order": 0.24,                      # one order; venue limit 0.25, the rest is price room
        "coin_loss": lim(1.6, 0.015, 0.06),  # loss on one coin's position
        "day_loss": lim(5.0, 0.04, 0.15),    # loss since 00:00 UTC
        "drawdown": lim(8.0, 0.08, 0.25),    # fall from the equity peak
        "day_lock": lim(5.0, 0.05, 0.20),    # gain in one day after which the day is kept
        "liq_buffer": buffer,               # smallest adverse move to liquidation tolerated
    }


FALLBACK_TARGET = 0.5   # when the target is out of reach: still try to finish above zero
MULT_MIN, MULT_MAX = 0.35, 1.5


def risk_multiplier(target, need0, done, today, today_left, later):
    """Scale on the base exposure: 0 once the target is banked, lower ahead, higher behind, bounded."""
    if needed_per_day(target + 0.3, done, today, 0.0, [0.0] * len(later)) == 0:
        return 0.0
    need, top = needed_per_day(target, done, today, today_left, later), MULT_MAX
    if need > 3 * need0:
        need, top = needed_per_day(FALLBACK_TARGET, done, today, today_left, later), 1.0
        if need == math.inf:
            return MULT_MIN
    return max(MULT_MIN, min(top, need / need0))


def liq_distance(equity, gross_notional, maintenance):
    """Adverse move of the whole book, as a fraction, that would reach maintenance margin."""
    if gross_notional <= 0:
        return math.inf
    mm = maintenance / gross_notional
    if mm >= 1:
        return 0.0
    return (equity / gross_notional - mm) / (1 - mm)


def max_gross_for_buffer(buffer, mm=MAINTENANCE):
    return 1 / (buffer * (1 - mm) + mm)


def buffer_scale(equity, gross_notional, maintenance, buffer):
    """Factor (<= 1) to shrink every position by when liquidation is nearer than `buffer`."""
    if liq_distance(equity, gross_notional, maintenance) >= buffer:
        return 1.0
    mm = maintenance / gross_notional
    allowed = max(0.0, equity) * max_gross_for_buffer(buffer + LIQ_ROOM, mm)
    return min(1.0, allowed / gross_notional)


def effective_gross(gross, mult, buffer=LIQ_BUFFER):
    """Base exposure times the risk multiplier, never past what keeps liquidation far enough."""
    return min(gross * mult, gross_cap(buffer))


def gross_cap(buffer=LIQ_BUFFER):
    return max_gross_for_buffer(buffer + LIQ_ROOM)


# ---- live check before every opening order ----

VENUE_MAX_LEVERAGE = 5
OPEN_COST = 0.002   # fee, slippage and mark drift charged to equity in the forecast


def maintenance_rate(tiers, notional):
    """Half the initial margin of the size tier the whole position falls in; tiers: [(from usd, max leverage)]."""
    leverage = min(lev for floor, lev in tiers if floor <= notional)
    return 1 / (2 * min(VENUE_MAX_LEVERAGE, leverage))


def modelled_maintenance(book, tiers):
    return sum(n * maintenance_rate(tiers[c], n) for c, n in book.items())


def distance_after(equity, book, tiers, factor, coin, add):
    """Distance to liquidation once `add` dollars more of `coin` have filled.

    book: {coin: absolute notional at mark}; factor: how much more margin the venue asks than the tiers say."""
    after = dict(book)
    after[coin] = after.get(coin, 0.0) + add
    return liq_distance(equity - add * OPEN_COST, sum(after.values()), factor * modelled_maintenance(after, tiers))


def open_room(equity, book, tiers, factor, coin, want, buffer=LIQ_BUFFER):
    """The part of `want` dollars that still leaves the buffer and its reserve after the fill."""
    floor = buffer + LIQ_ROOM
    if distance_after(equity, book, tiers, factor, coin, want) >= floor:
        return want
    a, b = 0.0, want
    for _ in range(30):
        m = (a + b) / 2
        a, b = (m, b) if distance_after(equity, book, tiers, factor, coin, m) >= floor else (a, m)
    return a


MAX_SLIP = 0.0010   # frozen: average fill of an opening order against the middle of the book
MAX_TOP_UPS = 3     # orders per coin and decision after one that did not fill as asked


def depth_within(levels, mid, limit=MAX_SLIP):
    """Quantity one side of the book gives at an average price within `limit` of `mid`.

    levels: [(price, size)] from the best; works for asks and for bids."""
    qty = cost = 0.0
    sign = 1 if levels[0][0] >= mid else -1
    worst = mid * (1 + sign * limit)
    for price, size in levels:
        if sign * (cost + price * size) <= sign * worst * (qty + size):
            qty, cost = qty + size, cost + price * size
        else:
            return qty + max(0.0, (worst * qty - cost) / (price - worst))
    return qty
