"""Write trader/settings.json from the evidence in backtest/.

    python3 -B -m backtest.select [--write]

Strategy and risk mode come from the one-time holdout test (holdout.json) and are not chosen again.
Base exposure for the target in results.json: the level, at most the tested one, with the highest
share of windows reaching the target, among those with 10 fills in 99% of windows and liquidations
under 0.5% when every coin gaps 15% against the book.
"""
import argparse
import json
import os

from trader.strategy import MAX_BASE_GROSS

from .fetch import COINS
from .holdout import OUT as HOLDOUT, SETTINGS
from .run import OUT


def choose(results, holdout):
    c = holdout["choice"]
    ok = [r for r in results["rows"] if r["strategy"] == c["strategy"] and r["stress"]
          and r["gross"] <= min(c["gross"], MAX_BASE_GROSS)
          and r["p_ten_fills"] >= 0.99 and r["stress"]["15% adverse gap"]["p_liquidation"] < 0.005]
    adaptive = c["risk"] == "adaptive"
    best = max(ok, key=lambda r: (r if adaptive else r["stress"]["static risk"])["p_target"])
    return {"strategy": c["strategy"], "param": best["param_now"], "adaptive": adaptive, "gross": best["gross"],
            "target": results["target"], "coins": COINS}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--write", action="store_true")
    a = ap.parse_args()
    for path in (OUT, HOLDOUT):
        if not os.path.exists(path):
            raise SystemExit("%s is not in the repository; README.md says how to make it" % os.path.basename(path))
    with open(OUT) as f, open(HOLDOUT) as g:
        cfg = choose(json.load(f), json.load(g))
    print(json.dumps(cfg))
    if a.write:
        with open(SETTINGS, "w") as f:
            json.dump(cfg, f, indent=1)
            f.write("\n")
