"""Hour-by-hour simulation of one contest window, with the live bot's own strategy and risk code."""
import csv
import math
import os
import random
from array import array

from trader import strategy as S
from trader.scoring import DAY, max_drawdown, mppm, split_edges

from .fetch import COINS, ROOT

H = 3600
ORDER = 0.24            # one order, as a share of equity (venue limit 0.25)
WEEK_H = 168
WINDOW_OPEN_HOUR = 22   # 21:54 UTC, to the hour
FEE = 0.00045           # taker, per side
SLIP = 0.0003           # half spread, impact and 250 ms delay, per side
BURST, PER_MIN = 26, 3  # orders at once (30 less 4 kept for exits), then per minute
START_EQUITY = 100000.0
BOOK_PER_MIN = 50000.0  # assumed size one side of one coin takes per minute; larger of this and
                        # 10% of the minute's volume caps how fast a position can be built
STOP_SLIP = 0.25        # share of the way from a stop level to the bar's extreme that is lost


class Market:
    """Hourly bars of all coins on one shared clock; coins not listed yet hold None."""

    def __init__(self, coins=COINS):
        raw = {}
        for c in coins:
            with open(os.path.join(ROOT, c + "_1h.csv")) as f:
                raw[c] = [(int(r[0]) // 1000, *map(float, r[1:6])) for r in csv.reader(f)]
        self.t0 = min(r[0][0] for r in raw.values())
        end = min(r[-1][0] for r in raw.values())
        self.n = (end - self.t0) // H + 1
        self.coins, self.first, self.o, self.h, self.l, self.c, self.vol, self.fund = list(coins), {}, {}, {}, {}, {}, {}, {}
        self.volume, self._eligible = {}, {}
        for c, rows in raw.items():
            k0 = self.first[c] = (rows[0][0] - self.t0) // H
            cols = [array("d", bytes(8 * self.n)) for _ in range(5)]
            by_t = {(r[0] - self.t0) // H: r for r in rows}
            prev = rows[0][1]
            for i in range(k0, self.n):
                r = by_t.get(i)
                vals = r[1:6] if r else (prev, prev, prev, prev, 0.0)
                for col, v in zip(cols, vals):
                    col[i] = v
                prev = vals[3]
            self.o[c], self.h[c], self.l[c], self.c[c], q = cols
            self.vol[c] = [0.0] * k0 + S.daily_vol(cols[3][k0:])
            cum = array("d", [0.0])
            for v in q:
                cum.append(cum[-1] + v)
            self.volume[c] = cum
            self.fund[c] = {}
            with open(os.path.join(ROOT, c + "_fund.csv")) as f:
                for ms, rate in csv.reader(f):
                    # charged on the position held as the hour before the stamp closes
                    i = (int(ms) // 1000 + 60 - self.t0) // H - 1
                    self.fund[c][i] = self.fund[c].get(i, 0.0) + float(rate)

    def time(self, i):
        return self.t0 + i * H

    def signals(self, name, param):
        out = {}
        for c in self.coins:
            k = self.first[c]
            t = [self.time(i) for i in range(k, self.n)]
            out[c] = [0.0] * k + S.signal_series(name, param, t, list(self.c[c][k:]), list(self.h[c][k:]), list(self.l[c][k:]))
        return out

    def eligible(self, i):
        """Most traded coins over the week that ended with bar i, listed for at least 30 days."""
        if i in self._eligible:
            return self._eligible[i]
        ok = [(self.volume[c][i + 1] - self.volume[c][i + 1 - WEEK_H], c) for c in self.coins if i - self.first[c] >= S.MIN_HISTORY]
        self._eligible[i] = [c for _, c in sorted(ok, reverse=True)[:S.TOP_N]]
        return self._eligible[i]

    def window_starts(self, step=1):
        """Bar indexes at 22:00 UTC with a full week and enough history around them."""
        i = (WINDOW_OPEN_HOUR * H - self.t0 % DAY) // H % 24 + 24 * 45
        while i + WEEK_H <= self.n:
            yield i
            i += 24 * step


def simulate(m, sig, name, param, gross, start, skip_h, target, cost=1.0, dynamic=True,
             drop=0.0, gap=0.0, seed=0, buffer=S.LIQ_BUFFER):
    """One window. skip_h: hours from the window opening to the first possible trade.

    gap: at one random hour every coin jumps by `gap` against the net position before anything can
    react. drop: share of hours without market data (no decisions; exchange-side equity still seen)."""
    rng = random.Random(start * 31 + seed)
    end = start + WEEK_H
    edges = split_edges(m.time(start), m.time(end))
    lens = [(b - a) / DAY for a, b in zip(edges, edges[1:])]
    first = start + skip_h
    gap_at = rng.randrange(first + 4, end) if gap else -1
    bar_h = param[0]
    fee = (FEE + SLIP) * cost
    eq = peak = day_open = 1.0
    qty, basis, cooldown = {}, {}, {}
    pending = None  # target weights to trade to at the next open
    done, fills, first10, min_dist, locked_day, dead = [], 0, None, math.inf, False, False
    curve, turnover = [1.0], 0.0
    need0 = lim = None
    split = 0
    last_price = {}

    def decide(j):
        """Target weights from bar j's close, for the open of bar j + 1; None keeps the book."""
        k = j + 1
        s2 = split + 1 if m.time(k) >= edges[split + 1] else split
        if s2 >= len(lens):
            return None
        mult = 1.0
        if dynamic:
            today = eq / day_open - 1
            d2, r2 = (done + [today], 0.0) if s2 > split else (done, today)
            mult = S.risk_multiplier(target, need0, d2, r2, (edges[s2 + 1] - m.time(k)) / DAY, lens[s2 + 1:])
        coins = [c for c in m.eligible(j) if cooldown.get(c, 0) <= k]
        return S.weights({c: sig[c][j] for c in coins}, {c: m.vol[c][j] for c in coins},
                         S.effective_gross(gross, mult, buffer), name == "equal")

    def trade(targets, i):
        """Move to the target weights around the open of bar i, as fast as the order limits allow."""
        nonlocal eq, fills, turnover, first10
        orders = 0
        deltas = []
        for c in set(qty) | set(targets):
            p = m.o[c][i]
            d = targets.get(c, 0.0) * eq / p - qty.get(c, 0.0)
            if S.worth_trading(targets.get(c, 0.0), qty.get(c, 0.0) * p / eq):
                deltas.append((abs(targets.get(c, 0.0) * eq / p) > abs(qty.get(c, 0.0)), c, d))
        for _, c, d in sorted(deltas):  # reductions first
            p0 = m.o[c][i]
            now_w = targets.get(c, 0.0) * eq / p0
            before = now_w - d * p0
            # a pure reduction is one order; what opens is cut into slices
            opened = abs(now_w) if now_w * before < 0 else max(0.0, abs(now_w) - abs(before))
            n = math.ceil(opened / (ORDER * eq)) + (1 if now_w * before < 0 or abs(now_w) < abs(before) else 0)
            n = max(1, n)
            minute_volume = (m.volume[c][i] - m.volume[c][i - 24]) / 1440
            wait = max((orders + n - BURST) / PER_MIN,
                       abs(d * p0) * START_EQUITY / max(BOOK_PER_MIN, 0.1 * minute_volume) - 1, 0) / 2
            orders += n
            p = p0 + (m.c[c][i] - p0) * min(1.0, wait / 60)
            # the new quantity earns from its own fill price, the bar's P&L runs from the open
            eq -= d * (p - p0) + abs(d * p) * fee
            turnover += abs(d * p)
            fills += n
            q = qty.get(c, 0.0) + d
            old = qty.get(c, 0.0)
            if abs(q * p) < 1e-9:
                qty.pop(c, None); basis.pop(c, None)
            else:
                if old * q <= 0:
                    basis[c] = p
                elif abs(q) > abs(old):
                    basis[c] = (basis[c] * old + p * (q - old)) / q
                qty[c] = q
        if first10 is None and fills >= 10:
            first10 = i

    for i in range(start, end):
        if m.time(i) >= edges[split + 1]:
            done.append(eq / day_open - 1)
            day_open, split, locked_day = eq, split + 1, False
        if i < first:
            curve.append(eq)
            continue
        if need0 is None:
            need0 = min(0.1, S.needed_per_day(target, done, 0.0, (edges[split + 1] - m.time(i)) / DAY, lens[split + 1:]))
            lim = S.limits(target, need0, buffer)
            pending = decide(i - 1)
        # open: the gap from the last close hits before any order can
        for c, q in qty.items():
            eq += q * (m.o[c][i] - last_price[c])
            last_price[c] = m.o[c][i]
        notional = sum(abs(q) * m.o[c][i] for c, q in qty.items())
        if notional:
            min_dist = min(min_dist, S.liq_distance(eq, notional, S.MAINTENANCE * notional))
        if i == gap_at and qty:
            net = sum(q * m.o[c][i] for c, q in qty.items())
            move = -gap if net > 0 else gap
            hit = sum(q * m.o[c][i] * move for c, q in qty.items())
            eq += hit
            n2 = sum(abs(q) * m.o[c][i] * (1 + move) for c, q in qty.items())
            min_dist = min(min_dist, S.liq_distance(eq, n2, S.MAINTENANCE * n2))
            if eq <= S.MAINTENANCE * n2:
                return result(None, True, eq, fills, first10, start, min_dist, turnover, curve)
        if pending is not None:
            trade(pending, i)
            pending = None
        # inside the bar: worst case is every coin at its adverse extreme at the same moment
        if qty:
            adverse = eq + sum(q * ((m.l if q > 0 else m.h)[c][i] - m.o[c][i]) for c, q in qty.items())
            adv_not = sum(abs(q) * (m.l if q > 0 else m.h)[c][i] for c, q in qty.items())
            min_dist = min(min_dist, S.liq_distance(adverse, adv_not, S.MAINTENANCE * adv_not))
            if adverse <= S.MAINTENANCE * adv_not:
                return result(None, True, adverse, fills, first10, start, min_dist, turnover, curve)
            stop = max(day_open * (1 - lim["day_loss"]), peak * (1 - lim["drawdown"]))
            if adverse <= stop:
                level = min(eq, stop)
                fills += len(qty)
                eq = level - STOP_SLIP * (level - adverse) - adv_not * fee
                turnover += adv_not
                qty.clear(); basis.clear()
                locked_day = True
                dead = dead or eq <= peak * (1 - lim["drawdown"])
        for c, q in qty.items():
            eq += q * (m.c[c][i] - m.o[c][i])
            last_price[c] = m.c[c][i]
            eq -= q * m.c[c][i] * m.fund[c].get(i, 0.0)
        peak = max(peak, eq)
        curve.append(eq)
        if i == end - 1 or dead:
            continue
        # decide at the close; orders go out at the next open
        k = i + 1
        today = eq / day_open - 1
        if not locked_day and today >= lim["day_lock"]:
            locked_day = True
            pending = {}
            continue
        if locked_day and m.time(k) < edges[min(split + 1, len(edges) - 1)]:
            continue
        stops = [c for c, q in qty.items() if q * (m.c[c][i] - basis[c]) <= -lim["coin_loss"] * eq]
        for c in stops:
            cooldown[c] = k + 12
        n2 = sum(abs(q) * m.c[c][i] for c, q in qty.items())
        shrink = S.buffer_scale(eq, n2, S.MAINTENANCE * n2, lim["liq_buffer"]) if n2 else 1.0
        if drop and rng.random() < drop:
            if shrink < 1:  # needs only the account, not market data
                pending = {c: q * m.c[c][i] / eq * shrink for c, q in qty.items()}
            continue
        if (m.time(k) // H) % bar_h == 0:
            pending = decide(i)
        elif stops or shrink < 1:
            pending = {c: q * m.c[c][i] / eq * shrink for c, q in qty.items() if c not in stops}
    done.append(eq / day_open - 1)
    return result(done, False, eq, fills, first10, start, min_dist, turnover, curve)


def result(rets, liquidated, eq, fills, first10, start, min_dist, turnover, curve):
    """Scores are per window; first10 is the bar of the tenth fill, None when it never came."""
    return {
        "start": start, "score": mppm(rets or [0], liquidated=liquidated), "liq": liquidated,
        "ret": eq - 1, "dd": 1.0 if liquidated else max_drawdown(curve), "fills": fills,
        "min_dist": min_dist, "ten": first10 is not None, "turnover": turnover, "splits": rets,
    }
