"""One paired 2x2 test on data no earlier study had seen: momentum / equal weight x fixed / adaptive risk.

    BACKTEST_DATA=<empty directory> python3 -B -m backtest.holdout --fetch
    BACKTEST_DATA=<the same>        python3 -B -m backtest.holdout --run

FROZEN BEFORE THE DATA WAS DOWNLOADED (this file's first commit); it runs once and refuses when
backtest/holdout.json exists.

Data     Binance USDT perpetuals before 2023-01-01. Everything earlier in this repository used
         2023-01-01 onwards. It is older than the study period, not newer, and the pool was chosen
         from coins still traded today, which flatters buying everything.
Blocks   Contest weeks: Monday 22:00 UTC (official 21:54, to the hour) for 168 h, one after the
         other without overlap, from the first Monday with 8 eligible coins. All are used.
         Neighbouring weeks still share market conditions, so they are not independent.
Trading  First order 45 h after the opening (2026-12-30T18:00Z in the real window), the costs,
         limits, buffer, pool rule and engine of backtest/sim.py. Momentum is (4h, 84 bars), as
         already configured; base gross 3 in every cell; target 6. Nothing is fitted.
Success  In the same week: at least 10 fills AND score >= 6 AND no liquidation.

Rule
 1. A cell qualifies with no liquidation, liquidations under 0.5% of weeks when every coin gaps 15%
    against the book at a random hour, and 10 fills in at least 99% of weeks. If none qualifies,
    all compete and base gross drops to 2.
 2. A more complex choice beats a simpler one if its extra successes, week by week, have a one-sided
    exact sign-test p < 0.05. Otherwise the simpler one wins unless it has fewer successes by more
    than 2% of the weeks; then the complex one stays, marked as not proven.
 3. First momentum (complex) against equal weight (simple) inside each risk mode, then the adaptive
    winner (complex) against the fixed winner (simple). p-values are nominal.
"""
import argparse
import calendar
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor

from trader import strategy as S
from trader.scoring import split_edges

from . import fetch
from .sim import DAY, H, Market, WEEK_H, simulate

COINS = [c for c in fetch.COINS if c not in ("SUI", "ENA", "HYPE", "WLD")]  # those were listed in 2023 or later
FROM, UNTIL = calendar.timegm((2019, 9, 1, 0, 0, 0)), calendar.timegm((2023, 1, 1, 0, 0, 0))
SKIP, TARGET, GROSS, GAP = 45, 6.0, 3, 0.15
PARAM = {"momentum": (4, 84), "equal": (4, 1)}
CELLS = [(s, r) for s in ("momentum", "equal") for r in ("fixed", "adaptive")]
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "holdout.json")
SETTINGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trader", "settings.json")


def sign_p(a, b):
    """One-sided exact p that a's successes exceed b's, from the weeks where only one succeeded."""
    more, less = sum(x > y for x, y in zip(a, b)), sum(x < y for x, y in zip(a, b))
    n = more + less
    return sum(math.comb(n, k) for k in range(more, n + 1)) / 2 ** n


def prefer(cells, complex_, simple):
    a, b = cells[complex_]["joint"], cells[simple]["joint"]
    p = sign_p(a, b)
    if p < 0.05:
        win, why = complex_, "more complex choice proven better"
    elif sum(b) >= sum(a) - 0.02 * len(a):
        win, why = simple, "no proof for the complex choice; the simpler one is not worse"
    else:
        win, why = complex_, "NOT proven, but the simpler one is worse by over 2% of weeks"
    return win, {"complex": "/".join(complex_), "simple": "/".join(simple), "successes": [sum(a), sum(b)],
                 "only_complex": sum(x > y for x, y in zip(a, b)), "only_simple": sum(x < y for x, y in zip(a, b)),
                 "nominal_p": round(p, 4), "winner": "/".join(win), "why": why}


def qualifies(c):
    n = len(c["joint"])
    return c["liquidations"] == 0 and c["gap_liquidations"] / n < 0.005 and c["ten_fills"] / n >= 0.99


def decide(cells):
    """{(strategy, risk): {joint: [bool per week], liquidations, gap_liquidations, ten_fills}} -> choice, gross, steps"""
    pool = [k for k in cells if qualifies(cells[k])]
    gross = GROSS if pool else 2
    pool, steps, winners = pool or list(cells), [], {}
    for risk in ("fixed", "adaptive"):
        have = [k for k in pool if k[1] == risk]
        if len(have) == 2:
            winners[risk], step = prefer(cells, ("momentum", risk), ("equal", risk))
            steps.append(step)
        elif have:
            winners[risk] = have[0]
    if len(winners) == 2:
        final, step = prefer(cells, winners["adaptive"], winners["fixed"])
        steps.append(step)
    else:
        final = next(iter(winners.values()))
    return final, gross, steps


def weeks(m):
    """Monday 22:00 UTC bars, 168 h apart, from the first with 8 eligible coins when trading starts."""
    i = next(i for i in range(WEEK_H, m.n) if time.gmtime(m.time(i))[6] == 0 and m.time(i) % DAY == 22 * H)
    while i + WEEK_H <= m.n:
        if len(m.eligible(i + SKIP - 1)) == S.TOP_N:
            yield i
        i += WEEK_H


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))


def study(m, starts):
    cells, rows = {}, [{"open": iso(m.time(w))} for w in starts]
    for name, risk in CELLS:
        sig = m.signals(name, PARAM[name])
        a = [simulate(m, sig, name, PARAM[name], GROSS, w, SKIP, TARGET, dynamic=risk == "adaptive") for w in starts]
        g = [simulate(m, sig, name, PARAM[name], GROSS, w, SKIP, TARGET, dynamic=risk == "adaptive", gap=GAP) for w in starts]
        joint = [r["ten"] and r["score"] >= TARGET and not r["liq"] for r in a]
        cells[(name, risk)] = {
            "joint": joint, "liquidations": sum(r["liq"] for r in a), "gap_liquidations": sum(r["liq"] for r in g),
            "ten_fills": sum(r["ten"] for r in a), "positive": sum(r["score"] > 0 for r in a),
            "worst_drawdown": max(r["dd"] for r in a), "min_liq_distance": min(r["min_dist"] for r in a),
            "gap_min_liq_distance": min(r["min_dist"] for r in g),
            "median_score": sorted(r["score"] for r in a)[len(a) // 2], "median_fills": sorted(r["fills"] for r in a)[len(a) // 2]}
        for row, r, j, k in zip(rows, a, joint, g):
            row[name + "/" + risk] = {"score": round(r["score"], 3), "fills": r["fills"], "liquidated": r["liq"], "joint": j,
                                      "gap_liquidated": k["liq"], "drawdown": round(r["dd"], 4),
                                      "splits": [round(x, 5) for x in r["splits"] or []]}
    return cells, rows


def report(m, starts, cells, rows):
    final, gross, steps = decide(cells)
    n = len(starts)
    by_year = {}
    for i, row in enumerate(rows):
        y = by_year.setdefault(row["open"][:4], {"weeks": 0, **{"/".join(k): 0 for k in CELLS}})
        y["weeks"] += 1
        for k in CELLS:
            y["/".join(k)] += cells[k]["joint"][i]
    edges = split_edges(m.time(starts[0]), m.time(starts[0]) + WEEK_H * H)
    return {
        "status": "single run on data unused before; nominal p-values, weeks are not independent",
        "first_open": iso(m.time(starts[0])), "last_close": iso(m.time(starts[-1]) + WEEK_H * H), "weeks": n,
        "skipped_hours_at_start": SKIP, "gross": GROSS, "target": TARGET,
        "utc_splits_of_first_week": [iso(e) for e in edges],
        "cells": {"/".join(k): {"joint_success": "%d/%d" % (sum(c["joint"]), n), "score_above_zero": "%d/%d" % (c["positive"], n),
                                "ten_fills": "%d/%d" % (c["ten_fills"], n), "liquidated": "%d/%d" % (c["liquidations"], n),
                                "liquidated_with_15pct_gap": "%d/%d" % (c["gap_liquidations"], n), "qualifies": qualifies(c),
                                **{x: round(c[x], 4) for x in ("worst_drawdown", "min_liq_distance", "gap_min_liq_distance", "median_score", "median_fills")}}
                  for k, c in cells.items()},
        "joint_success_by_year": by_year, "steps": steps,
        "choice": {"strategy": final[0], "risk": final[1], "gross": gross}, "rows": rows}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fetch", action="store_true")
    ap.add_argument("--run", action="store_true")
    a = ap.parse_args()
    if a.fetch:
        os.makedirs(fetch.ROOT, exist_ok=True)
        with ThreadPoolExecutor(5) as ex:
            for line in ex.map(lambda c: fetch.fetch(c, FROM * 1000, UNTIL * 1000), COINS):
                print(line, flush=True)
    if a.run:
        if os.path.exists(OUT):
            raise SystemExit("holdout.json exists: this test runs once")
        m = Market(COINS)
        if m.time(m.n) != UNTIL:
            raise SystemExit("the data does not end where the holdout ends")
        starts = list(weeks(m))
        out = report(m, starts, *study(m, starts))
        with open(OUT, "w") as f:
            json.dump(out, f, indent=1)
            f.write("\n")
        print(json.dumps({k: v for k, v in out.items() if k != "rows"}, indent=1))


if __name__ == "__main__":
    main()
