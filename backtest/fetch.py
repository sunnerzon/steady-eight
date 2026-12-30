"""Download public 1-hour candles and funding for USDT-margined perpetuals from Binance.

    python3 -m backtest.fetch            # resumes: finished coins are topped up, not refetched

Written to data/ (not committed): <COIN>_1h.csv = open_time_ms,open,high,low,close,quote_volume
and <COIN>_fund.csv = time_ms,rate. The bot itself trades Hyperliquid perps; `--check` compares
these candles with Hyperliquid's own over the last ~200 days.
"""
import argparse
import calendar
import csv
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from trader.net import Http

COINS = ["BTC", "ETH", "SOL", "XRP", "DOGE", "ADA", "AVAX", "LINK", "BNB", "LTC", "NEAR", "UNI",
         "AAVE", "SUI", "ENA", "ZEC", "HYPE", "BCH", "WLD"]
START = 1672531200000  # 2023-01-01
H = 3600000
ROOT = os.environ.get("BACKTEST_DATA") or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
API = "https://fapi.binance.com"
http = Http(timeout=12)


def get(url):
    while True:
        status, headers, body = http.request("GET", url, attempts=80, pause=0.2)
        if status in (418, 429):
            time.sleep(float(headers.get("retry-after", 30)))
            continue
        if status != 200:
            raise RuntimeError("%s -> %s" % (url, status))
        return body


def load(path):
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [r for r in csv.reader(f)]


def save(path, rows):
    with open(path + ".tmp", "w", newline="") as f:
        csv.writer(f).writerows(rows)
    os.replace(path + ".tmp", path)


def fetch(coin, start=START, end=None):
    """All candles and funding from `start` to `end` (exclusive, ms; None: now), topping up what is there."""
    end = end or int(time.time() * 1000)
    sym = coin + "USDT"
    p = os.path.join(ROOT, coin + "_1h.csv")
    rows = load(p)
    t = int(rows[-1][0]) + H if rows else start
    while True:
        page = get("%s/fapi/v1/klines?symbol=%s&interval=1h&limit=1500&startTime=%d&endTime=%d" % (API, sym, t, end - 1))
        rows += [[k[0], k[1], k[2], k[3], k[4], k[7]] for k in page if k[6] < end]
        if len(page) < 1500:
            break
        t = page[-1][0] + H
        time.sleep(0.8)
    save(p, rows)
    p = os.path.join(ROOT, coin + "_fund.csv")
    fund = load(p)
    t = int(fund[-1][0]) + 1 if fund else start
    while True:
        page = get("%s/fapi/v1/fundingRate?symbol=%s&limit=1000&startTime=%d&endTime=%d" % (API, sym, t, end - 1))
        fund += [[f["fundingTime"], f["fundingRate"]] for f in page]
        if len(page) < 1000:
            break
        t = page[-1]["fundingTime"] + 1
        time.sleep(0.8)
    save(p, fund)
    ts = [int(r[0]) for r in rows]
    gaps = sum(1 for a, b in zip(ts, ts[1:]) if b - a != H)
    return "%s bars=%d gaps=%d funding=%d" % (coin, len(rows), gaps, len(fund))


def check(coin):
    now = int(time.time() * 1000)
    body = {"type": "candleSnapshot", "req": {"coin": coin, "interval": "1h", "startTime": now - 4900 * H, "endTime": now}}
    _, _, hl = http.request("POST", "https://api.hyperliquid.xyz/info", body=body, attempts=80, pause=0.2)
    ours = {int(r[0]): float(r[4]) for r in load(os.path.join(ROOT, coin + "_1h.csv"))}
    diffs = sorted(abs(float(k["c"]) / ours[k["t"]] - 1) for k in hl if k["t"] in ours)
    return "%s common=%d median=%.5f p99=%.5f max=%.5f" % (
        coin, len(diffs), diffs[len(diffs) // 2], diffs[int(len(diffs) * .99)], diffs[-1])


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--until", help="stop at this time, such as 2026-12-30T06:00:00Z; default: now")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    os.makedirs(ROOT, exist_ok=True)
    end = a.until and calendar.timegm(time.strptime(a.until, "%Y-%m-%dT%H:%M:%SZ")) * 1000
    job = check if a.check else lambda coin: fetch(coin, end=end)
    with ThreadPoolExecutor(5) as ex:
        for line in ex.map(job, COINS):
            print(line, flush=True)
    sys.exit(0)
