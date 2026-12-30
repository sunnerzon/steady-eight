"""A local account for rehearsals without a key: real prices in, orders filled in memory, nothing sent."""
import time

FEE, SLIP = 0.00045, 0.0003


class PaperExchange:
    def __init__(self, cash, market, clock=time.time):
        self.cash, self.market, self.clock = cash, market, clock
        self.pos, self._fills, self._orders, self.seq = {}, [], {}, 0
        self.last, self.read_at, self.receipt = {}, 0.0, None

    def _mid(self, symbol):
        return self.last[symbol.split("-")[0]]

    def account(self):
        if self.clock() - self.read_at > 10:
            self.last, self.read_at = self.market.mids(), self.clock()
        eq = self.cash + sum(q * (self._mid(s) - c) for s, (q, c) in self.pos.items())
        gross = sum(abs(q) * self._mid(s) for s, (q, c) in self.pos.items())
        power = {"maintenance_requirement": str(gross * 0.1), "buying_power": str(max(0.0, 5 * eq - gross))}
        return {"equity": str(eq), "as_of": self._read(), **power,
                "domains": [{"domain": "crypto_perp", "domain_equity": str(eq), "in_session": True, **power}]}

    def _read(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.read_at))

    def positions(self):
        return [{"symbol": s, "asset_class": "crypto", "qty": repr(q), "avg_cost": str(c), "mark_price": str(self._mid(s)),
                 "marked_at": self._read()} for s, (q, c) in self.pos.items()]

    def fills(self, after=0):
        return [f for f in self._fills if f["seq"] > after]

    def orders(self, status="all"):
        return list(self._orders.values()) if status == "all" else []

    def instrument(self, symbol):
        return {"symbol": symbol, "asset_class": "crypto", "instrument_type": "perp", "status": "active", "tradable": True,
                "qty_increment": "0.0001", "min_qty": "0.0001"}

    def find(self, cid):
        return self._orders.get(cid)

    def order(self, order_id):
        return next(o for o in self._orders.values() if o["id"] == order_id)

    def cancel(self, order_id):
        pass

    def submit(self, body):
        side = 1 if body["side"] == "buy" else -1
        s, q = body["symbol"], float(body["qty"])
        p = self._mid(s) * (1 + side * SLIP)
        old, cost = self.pos.get(s, (0.0, 0.0))
        new = round(old + side * q, 8)
        if old * side < 0:
            shut = min(abs(old), q)
            self.cash += (p - cost) * shut * (1 if old > 0 else -1)
            cost = p if new * old < 0 else cost
        else:
            cost = (cost * abs(old) + p * q) / (abs(old) + q)
        self.pos.pop(s, None)
        if new:
            self.pos[s] = (new, cost)
        fees = p * q * FEE
        self.cash -= fees
        self.seq += 1
        o = dict(body, id="paper-%d" % self.seq, status="filled", filled_qty=body["qty"], avg_fill_price="%.6g" % p, fees="%.4f" % fees, seq=self.seq)
        self._orders[body["client_order_id"]] = o
        self._fills.append({"id": "f%d" % self.seq, "seq": self.seq, "order_id": o["id"], "symbol": s, "asset_class": "crypto",
                            "side": body["side"], "qty": body["qty"], "price": o["avg_fill_price"], "fees": o["fees"]})
        return "accepted", o
