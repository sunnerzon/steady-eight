"""Public prices: Hyperliquid first (the contracts traded), Binance perpetuals as a stand-in."""
import time
from concurrent.futures import ThreadPoolExecutor

from .net import Http, NetError

HOUR = 3600
BARS = 1100
TIERS_TTL = 15 * 60   # margin tiers older than this must be read again
BOOK_AGE = 15         # seconds
HL = "https://api.hyperliquid.xyz/info"
BN = "https://fapi.binance.com/fapi/v1/"


class Market:
    def __init__(self, coins, http=None, clock=time.time):
        self.coins, self.http, self.clock = coins, http or Http(timeout=4), clock
        self._tiers, self._tiers_at = {}, 0.0

    def _hl(self, body, budget=15):
        status, _, out = self.http.request("POST", HL, body=body, attempts=30, pause=0.3, budget=budget)
        if status != 200 or out is None:
            raise NetError("hyperliquid http %d" % status)
        return out

    def _bn(self, path, budget=15):
        status, _, out = self.http.request("GET", BN + path, attempts=30, pause=0.3, budget=budget)
        if status != 200 or out is None:
            raise NetError("binance http %d" % status)
        return out

    def mids(self):
        """{coin: price now}; raises NetError when no source answers."""
        try:
            raw = self._hl({"type": "allMids"}, 8)
            return {c: float(raw[c]) for c in self.coins if c in raw}
        except (NetError, ValueError, TypeError):
            raw = {r["symbol"]: float(r["price"]) for r in self._bn("ticker/price", 8)}
            return {c: raw[c + "USDT"] for c in self.coins if c + "USDT" in raw}

    def book(self, coin):
        """(bids, asks) as [(price, size)] from the best, or None when missing, old or nonsense."""
        try:
            raw = self._hl({"type": "l2Book", "coin": coin}, 8)
            bids, asks = [[(float(x["px"]), float(x["sz"])) for x in side] for side in raw["levels"]]
            good = (raw["coin"] == coin and abs(self.clock() - raw["time"] / 1000) <= BOOK_AGE and 0 < bids[0][0] < asks[0][0]
                    and all(a[0] > b[0] for a, b in zip(bids, bids[1:])) and all(a[0] < b[0] for a, b in zip(asks, asks[1:]))
                    and all(p > 0 and q > 0 for p, q in bids + asks))
            return (bids, asks) if good else None
        except (NetError, KeyError, ValueError, TypeError, IndexError):
            return None

    def tiers(self):
        """{coin: [(position size from, max leverage)]}, the venue's published margin tiers.

        Read again every 15 minutes; empty when that fails, never an old copy."""
        if not self._tiers or not 0 <= self.clock() - self._tiers_at <= TIERS_TTL:
            self._tiers = {}
            try:
                raw = self._hl({"type": "meta"})
                tables = dict(raw["marginTables"])
                out = {}
                for u in raw["universe"]:
                    if u["name"] in self.coins:
                        table = tables.get(u.get("marginTableId"))
                        rows = [(float(t["lowerBound"]), float(t["maxLeverage"])) for t in table["marginTiers"]] if table else [(0.0, float(u["maxLeverage"]))]
                        if rows[0][0] == 0 and all(lev > 0 for _, lev in rows):
                            out[u["name"]] = rows
                self._tiers, self._tiers_at = out, self.clock()
            except (NetError, KeyError, ValueError, TypeError, IndexError):
                pass
        return self._tiers

    def _candles(self, coin, end):
        start = end - BARS * HOUR
        try:
            raw = self._hl({"type": "candleSnapshot", "req": {
                "coin": coin, "interval": "1h", "startTime": start * 1000, "endTime": end * 1000 - 1}})
            rows = [(k["t"] // 1000, float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]), float(k["v"]) * float(k["c"])) for k in raw]
        except (NetError, KeyError, ValueError, TypeError):
            raw = self._bn("klines?symbol=%sUSDT&interval=1h&limit=%d&startTime=%d&endTime=%d" % (coin, BARS, start * 1000, end * 1000 - 1))
            rows = [(k[0] // 1000, *map(float, k[1:5]), float(k[7])) for k in raw]
        return usable(rows, end)

    def history(self):
        """{coin: closed hourly bars (t, o, h, l, c, usd volume)} for coins whose data is current."""
        end = int(self.clock()) // HOUR * HOUR

        def one(coin):
            try:
                return coin, self._candles(coin, end)
            except (NetError, KeyError, ValueError, TypeError, IndexError):
                return coin, None

        with ThreadPoolExecutor(10) as ex:
            return {c: rows for c, rows in ex.map(one, self.coins) if rows}


def usable(rows, end):
    """Rows up to `end` with short holes filled, or None if stale, broken or full of holes."""
    rows = [r for r in rows if r[0] + HOUR <= end]
    if not rows or rows[-1][0] != end - HOUR:
        return None
    out, holes = [], 0
    for r in rows:
        if not (0 < r[3] <= min(r[1], r[4]) and r[2] >= max(r[1], r[4])):
            return None
        while out and r[0] > out[-1][0] + HOUR:
            last = out[-1]
            out.append((last[0] + HOUR, last[4], last[4], last[4], last[4], 0.0))
            holes += 1
            if holes > 24:
                return None
        if not out or r[0] > out[-1][0]:
            out.append(r)
    return out
