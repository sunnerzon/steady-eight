"""Turn backtest/results.json into trader/settings.json.

    python3 -m backtest.select            # show the choice
    python3 -m backtest.select --write    # and use it

Order of rules: tenth fill practically certain; liquidations under 0.5% of windows when every coin
gaps 15% against the book at once; then P(score >= target) among the three candidates (equal
weight is a control, shown beside them). Differences under one point are inside the noise and
go to P(score > 0), then fewer liquidations, then the median.
"""
import argparse
import json
import os

from trader.strategy import PARAMS

from .fetch import COINS
from .run import OUT

SETTINGS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "trader", "settings.json")


def allowed(r):
    return r["p_ten_fills"] >= 0.99 and r["stress"] and r["stress"]["15% adverse gap"]["p_liquidation"] < 0.005


def choose(results):
    ok = [r for r in results["rows"] if allowed(r) and r["strategy"] != "equal"]
    top = max(r["p_target"] for r in ok)
    near = [r for r in ok if r["p_target"] > top - 0.01]
    return max(near, key=lambda r: (r["p_positive"], -r["p_liquidation"], r["median"]))


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    with open(OUT) as f:
        results = json.load(f)
    r = choose(results)
    assert tuple(r["param_now"]) in PARAMS[r["strategy"]]
    cfg = {"strategy": r["strategy"], "param": r["param_now"], "gross": r["gross"], "target": results["target"], "coins": COINS}
    print(json.dumps(cfg))
    if a.write:
        with open(SETTINGS, "w") as f:
            json.dump(cfg, f, indent=1)
            f.write("\n")
