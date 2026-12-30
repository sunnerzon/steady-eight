"""Rolling out-of-sample study of the candidates.

    python3 -m backtest.run --trade-start 2026-12-30T18:00:00Z --target 6

Windows open every day at 22:00 UTC and last seven days, like the contest (21:54). The first
trade comes as many hours into the window as --trade-start is into the real one. For a window,
each candidate's bar size and lookback are those with the best P(score >= target) over the
windows that had already ended in the 365 days before it opened. Results: backtest/results.json.
"""
import argparse
import bisect
import calendar
import json
import os
import time
from multiprocessing import Pool

from trader import strategy as S

from .sim import Market, WEEK_H, simulate

OPEN = calendar.timegm((2026, 12, 28, 21, 54, 0))
OOS_FROM = calendar.timegm((2025, 1, 1, 0, 0, 0))
YEAR = 365 * 86400
GROSS = [1, 2, 3, 3.5, 4.5]
HIGH_BUFFER = 0.10  # 4.5x is only possible with a thinner liquidation buffer than the bot's own
STRESS = {
    "static risk": dict(dynamic=False),
    "2x cost": dict(cost=2.0),
    "10% hours without data": dict(drop=0.10),
    "10% adverse gap": dict(gap=0.10),
    "15% adverse gap": dict(gap=0.15),
}
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results.json")
M = None


def init(skip, target):
    global M, SKIP, TARGET
    M, SKIP, TARGET = Market(), skip, target


def buffer_of(g):
    return S.LIQ_BUFFER if g < 4 else HIGH_BUFFER


def base(job):
    name, param = job
    sig = M.signals(name, param)
    starts = [w for w in M.window_starts() if M.time(w) >= OOS_FROM - YEAR]
    levels = GROSS + ([0.5] if name == "equal" else [])
    return job, {g: [pack(simulate(M, sig, name, param, g, w, SKIP, TARGET, dynamic=g != 0.5, buffer=buffer_of(g))) for w in starts] for g in levels}


def stress(job):
    """picks: {gross: [(start, stress names)]} for one candidate and parameter set."""
    name, param, picks = job
    sig = M.signals(name, param)
    return name, {(g, w, k): pack(simulate(M, sig, name, param, g, w, SKIP, TARGET, buffer=buffer_of(g), **STRESS[k]))
                  for g, ws in picks.items() for w in ws for k in STRESS}


def pack(r):
    return (r["start"], r["score"], r["liq"], r["dd"], r["fills"], r["ten"], r["min_dist"], r["ret"])


def summary(rows, target):
    n = len(rows)
    sc = sorted(r[1] for r in rows)
    return {
        "windows": n, "p_target": sum(s >= target for s in sc) / n, "p_positive": sum(s > 0 for s in sc) / n,
        "p_liquidation": sum(r[2] for r in rows) / n, "median": sc[n // 2], "p25": sc[n // 4],
        "worst_drawdown": max(r[3] for r in rows), "median_fills": sorted(r[4] for r in rows)[n // 2],
        "p_ten_fills": sum(r[5] for r in rows) / n, "min_liq_distance": min(r[6] for r in rows),
        "mean_return": sum(r[7] for r in rows) / n,
    }


def block_error(rows, target):
    """Standard error of p_target from non-overlapping four-week blocks (windows overlap)."""
    b = [rows[i:i + 28] for i in range(0, len(rows) - 27, 28)]
    p = [sum(r[1] >= target for r in x) / 28 for x in b]
    m = sum(p) / len(p)
    return (sum((x - m) ** 2 for x in p) / (len(p) - 1) / len(p)) ** 0.5


def paired(rows, control, target):
    """Mean difference in p_target against the equal-weight control, and its block standard error."""
    d = [(a[1] >= target) - (b[1] >= target) for a, b in zip(rows, control)]
    b = [sum(d[i:i + 28]) / 28 for i in range(0, len(d) - 27, 28)]
    m = sum(b) / len(b)
    return sum(d) / len(d), (sum((x - m) ** 2 for x in b) / (len(b) - 1) / len(b)) ** 0.5


def pick_params(res, name, g, target, t_of):
    """[(window position, param)] using only windows finished before each window opens."""
    out = []
    any_rows = res[(name, S.PARAMS[name][0])][g]
    starts = [r[0] for r in any_rows]
    for i, w in enumerate(starts):
        if t_of(w) < OOS_FROM:
            continue
        lo = bisect.bisect_left(starts, w - YEAR // 3600)
        hi = bisect.bisect_right(starts, w - WEEK_H)
        def quality(p):
            rows = res[(name, p)][g][lo:hi]
            return sum(r[1] >= target for r in rows), sum(r[1] > 0 for r in rows)
        out.append((i, max(S.PARAMS[name], key=quality)))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--trade-start", default="2026-12-30T18:00:00Z")
    ap.add_argument("--target", type=float, default=6.0)
    ap.add_argument("--workers", type=int, default=4)
    a = ap.parse_args()
    begun = time.time()
    ts = calendar.timegm(time.strptime(a.trade_start, "%Y-%m-%dT%H:%M:%SZ"))
    skip = max(0, -(-(ts - OPEN) // 3600))
    init(skip, a.target)
    jobs = [(n, p) for n in ("breakout", "reversion", "momentum", "equal") for p in S.PARAMS[n]]
    with Pool(a.workers, init, (skip, a.target)) as pool:
        res = dict(pool.imap_unordered(base, jobs, chunksize=1))
        print("base runs %.0fs" % (time.time() - begun), flush=True)
        tables, picks, now, want = {}, {}, {}, {}
        for name in S.PARAMS:
            for g in GROSS + ([0.5] if name == "equal" else []):
                chosen = pick_params(res, name, g, a.target, M.time)
                rows = [res[(name, p)][g][i] for i, p in chosen]
                tables[(name, g)] = rows
                now[(name, g)] = chosen[-1][1]
                if g != 0.5:
                    for (i, p), r in zip(chosen, rows):
                        want.setdefault((name, p), {}).setdefault(g, []).append(r[0])
        jobs = sorted(((n, p, {g: ws}) for (n, p), gs in want.items() for g, ws in gs.items()), key=lambda j: -len(list(j[2].values())[0]))
        stressed = {}
        for name, got in pool.imap_unordered(stress, jobs, chunksize=1):
            for (g, w, k), r in got.items():
                stressed.setdefault((name, g, k), []).append(r)
    btc = {w: M.vol["BTC"][w] for w in {r[0] for r in tables[("equal", 1)]}}
    cuts = sorted(btc.values())
    third = [cuts[len(cuts) // 3], cuts[2 * len(cuts) // 3]]
    out = {"target": a.target, "trade_start": a.trade_start, "skip_hours": skip,
           "data_until": time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(M.time(M.n))),
           "btc_daily_vol_terciles": third, "btc_daily_vol_now": M.vol["BTC"][M.n - 1],
           "cash": {"score": -0.04, "p_target": 0.0, "p_positive": 0.0}, "rows": []}
    for (name, g), rows in tables.items():
        row = {"strategy": name, "gross": g, "param_now": now[(name, g)], **summary(rows, a.target),
               "p_target_se": block_error(rows, a.target)}
        row["p_target_by_vol"] = []
        for lo, hi in ((0, third[0]), (third[0], third[1]), (third[1], 9)):
            part = [r for r in rows if lo <= btc[r[0]] < hi]
            row["p_target_by_vol"].append(sum(r[1] >= a.target for r in part) / len(part))
        row["by_year"] = {}
        for y in (2025, 2026):
            part = [r for r in rows if time.gmtime(M.time(r[0])).tm_year == y]
            row["by_year"][y] = sum(r[1] >= a.target for r in part) / len(part)
        if g != 0.5:
            row["minus_equal"] = paired(rows, tables[("equal", g)], a.target)
        row["stress"] = {k: summary(stressed[(name, g, k)], a.target) for k in STRESS if (name, g, k) in stressed}
        out["rows"].append(row)
    with open(OUT, "w") as f:
        json.dump(rounded(out), f, indent=1)
        f.write("\n")
    print("done %.0fs" % (time.time() - begun))
    show(out)


def rounded(x):
    if isinstance(x, float):
        return round(x, 4)
    if isinstance(x, dict):
        return {str(k): rounded(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [rounded(v) for v in x]
    return x


def show(out):
    print("strategy  gross  P>=T (se)      P>0   liq    med     p25    maxDD fills P10  minDist | vol lo/mid/hi | 2025/2026")
    for r in out["rows"]:
        print("%-9s %4s  %.3f (%.3f)  %.3f %.3f %7.2f %7.2f %.3f %4d %.2f  %.3f | %s | %s %s" % (
            r["strategy"], r["gross"], r["p_target"], r["p_target_se"], r["p_positive"], r["p_liquidation"], r["median"], r["p25"],
            r["worst_drawdown"], r["median_fills"], r["p_ten_fills"], r["min_liq_distance"],
            " ".join("%.2f" % x for x in r["p_target_by_vol"]), " ".join("%.2f" % x for x in r["by_year"].values()), r["param_now"]))
        if "minus_equal" in r:
            print("      minus equal weight       %+.3f (se %.3f)" % tuple(r["minus_equal"]))
        for k, s in r["stress"].items():
            print("      %-24s P>=T %.3f P>0 %.3f liq %.3f minDist %.3f" % (k, s["p_target"], s["p_positive"], s["p_liquidation"], s["min_liq_distance"]))


if __name__ == "__main__":
    main()
