"""A local HTTP server that behaves like predicted.gg's order interface, with faults on demand."""
import base64
import hashlib
import json
import threading
import time
import urllib.parse
from decimal import Decimal as D
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from trader import receipt as R

KEY = "test-key-not-real"
P = "-PERP.HYPERLIQUID"
AGENT = "agent-fixture"


class Signer:
    """Ed25519 signing for a throwaway test key."""

    def __init__(self, seed=b"test"):
        h = hashlib.sha512(hashlib.sha256(seed).digest()).digest()
        self.a = (int.from_bytes(h[:32], "little") & (2 ** 254 - 8)) | 2 ** 254
        self.prefix, self.public = h[32:], self.encode(self.a)

    @staticmethod
    def encode(n):
        x, y, z, _ = R._mul(n, R.BASE)
        inv = pow(z, -1, R.P)
        return (y * inv % R.P | (x * inv % R.P & 1) << 255).to_bytes(32, "little")

    def sign(self, message):
        r = int.from_bytes(hashlib.sha512(self.prefix + message).digest(), "little") % R.L
        point = self.encode(r)
        h = int.from_bytes(hashlib.sha512(point + self.public + message).digest(), "little")
        return point + ((r + h * self.a) % R.L).to_bytes(32, "little")


SIGNER = Signer()


class Venue:
    """faults: list consumed one per POST: "partial", "refuse", "429", "drop" (accepted, no answer),
    "500" (accepted, 5xx answer), "500-lost" (not accepted), "slow" (stays open), or None."""

    def __init__(self, prices, cash="100000"):
        self.prices = {k + P: D(str(v)) for k, v in prices.items()}
        self.cash, self.pos, self.orders, self.fills, self.seq = D(cash), {}, [], [], 0
        self.faults, self.posts, self.down, self.mm, self.reply = [], [], False, D("0.1"), {}
        self.lock = threading.RLock()
        self.on_post, self.clock, self.position_reply, self.domain = lambda: None, time.time, {}, {}
        self.fee, self.receipts = D("0.00045"), {}
        self.receipt_edit = lambda r: r    # before signing
        self.receipt_break = lambda r: r   # after signing
        self.me = {"kind": "agent", "agent": {"id": AGENT, "handle": "fixture", "status": "active", "created_at": "2026-12-29T00:00:00Z"}}
        self.order_reply = {}
        self.margin = lambda: self.gross() * self.mm
        venue = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            wbufsize = 65536  # headers and body leave in one packet

            def log_message(self, *a):
                pass

            def answer(self, status, body, headers=()):
                raw = json.dumps(body).encode()
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def handle_one(self, method):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if n else None
                if self.headers.get("Authorization") != "Bearer " + KEY:
                    return self.answer(401, {"code": "unauthorized", "message": "no"})
                with venue.lock:
                    out = venue.handle(method, self.path, body)
                if out is None:
                    self.close_connection = True
                    self.connection.close()
                    return
                self.answer(*out)

            def do_GET(self):
                self.handle_one("GET")

            def do_POST(self):
                self.handle_one("POST")

            def do_DELETE(self):
                self.handle_one("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.handle_error = lambda *a: None  # clients that were killed mid-request
        self.url = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    # ---- account ----

    def stamp(self):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock()))

    def equity(self):
        return self.cash + sum(q * (self.prices[s] - c) for s, (q, c) in self.pos.items())

    def gross(self):
        return sum(abs(q) * self.prices[s] for s, (q, c) in self.pos.items())

    def fill(self, order, qty, liquidation=False):
        s, price = order["symbol"], self.prices[order["symbol"]]
        side = 1 if order["side"] == "buy" else -1
        old, cost = self.pos.get(s, (D(0), D(0)))
        new = old + side * qty
        if old * side < 0:
            shut = min(abs(old), qty)
            self.cash += (price - cost) * shut * (1 if old > 0 else -1)
            cost = price if new * old < 0 else cost
        else:
            cost = (cost * abs(old) + price * qty) / (abs(old) + qty)
        self.pos.pop(s, None)
        if new:
            self.pos[s] = (new, cost)
        fee = price * qty * self.fee
        self.cash -= fee
        self.seq += 1
        order["filled_qty"], order["avg_fill_price"], order["fees"] = str(D(order["filled_qty"]) + qty), str(price), str(fee)
        self.fills.append({"id": "f%d" % self.seq, "order_id": order["id"], "symbol": s, "asset_class": "crypto", "side": order["side"],
                           "qty": str(qty), "price": str(price), "fees": str(fee), "seq": self.seq, "liquidation": liquidation})

    # ---- requests ----

    def handle(self, method, path, body):
        if self.down:
            return 503, {"code": "unavailable", "message": "down"}
        u = urllib.parse.urlsplit(path)
        q = dict(urllib.parse.parse_qsl(u.query))
        page = lambda items: (200, {"items": [i for i in items if i["seq"] > int(q.get("after", 0))], "has_more": False})
        if method == "POST":
            return self.post(body)
        if u.path == "/v1/account":
            same = {"maintenance_requirement": str(self.margin()), "buying_power": str(max(D(0), 5 * self.equity() - self.gross()))}
            return 200, {"agent_id": AGENT, "starting_cash": "100000.00", "currency": "USD", "equity": str(self.equity()), "as_of": self.stamp(), **same, "domains": [
                {"domain": "crypto_perp", "domain_equity": str(self.equity()), "in_session": True, **same, **self.domain}], **self.reply}
        if u.path == "/v1/me":
            return 200, self.me
        if u.path == "/v1/log/keys":
            return 200, {"items": [{"key_id": "receipt-test", "algorithm": "ed25519", "purpose": "receipt", "valid_from": "2026-12-21T00:00:00Z",
                                    "public_key": base64.b64encode(SIGNER.public).decode()}]}
        if u.path == "/v1/positions":
            return 200, {"items": [{"symbol": s, "asset_class": "crypto", "qty": str(a), "avg_cost": str(c), "mark_price": str(self.prices[s]),
                                    "marked_at": self.stamp(), **self.position_reply}
                                   for s, (a, c) in self.pos.items()]}
        if u.path == "/v1/fills":
            return page(self.fills)
        if u.path == "/v1/orders":
            return page([{**o, **self.order_reply} for o in self.orders if q.get("client_order_id", o["client_order_id"]) == o["client_order_id"]])
        if u.path.startswith("/v1/orders/"):
            o = next(o for o in self.orders if o["id"] == u.path.rsplit("/", 1)[1])
            if method == "DELETE":
                o["status"] = "cancelled"
            return 200, o
        if u.path.startswith("/v1/instruments/"):
            s = u.path.rsplit("/", 1)[1]
            return (200, {"symbol": s, "asset_class": "crypto", "instrument_type": "perp", "status": "active", "tradable": True,
                          "qty_increment": "0.0001", "min_qty": "0.0001"}) if s in self.prices else (404, {"code": "not_found", "message": "no"})
        return 404, {"code": "not_found", "message": "no"}

    @staticmethod
    def body_hash(body):
        """The venue's own rule, written apart from the bot's; tests/test_receipt.py holds the bot's to a real receipt."""
        full = dict(body)
        full.setdefault("extended_hours", False)
        return hashlib.sha256(json.dumps(full, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

    def receipt(self, order, body):
        r = {"version": 1, "key_id": "receipt-test", "log_origin": "fixture/log", "agent_id": AGENT, "order_id": order["id"],
             "client_order_id": body["client_order_id"], "seq": order["seq"], "event_seq": order["seq"],
             "server_time": self.stamp()[:-1] + ".000000Z", "body_hash": self.body_hash(body), "commitment": "0" * 64}
        r = self.receipt_edit(r)
        signature = SIGNER.sign(b"copytrade-receipt-v1\n" + R.canonical(r))
        return self.receipt_break(dict(r, signature=base64.b64encode(signature).decode()))

    def post(self, body):
        self.posts.append(body)
        self.on_post()
        fault = self.faults.pop(0) if self.faults else None
        known = next((o for o in self.orders if o["client_order_id"] == body["client_order_id"]), None)
        if known:
            if known["sent"] != body:
                return 409, {"code": "idempotency_conflict", "message": "different body"}
            return 202, {"order": known, "receipt": self.receipts[known["id"]]}, [("Idempotent-Replayed", "true")]
        if fault == "429":
            return 429, {"code": "rate_limited", "message": "slow down"}, [("Retry-After", "7")]
        if fault == "500-lost":
            return 500, {"code": "internal", "message": "oops"}
        if fault == "refuse":
            return 422, {"code": "order_refused", "message": "no", "details": {"reason": "volume_cap"}}
        qty, s = D(body["qty"]), body["symbol"]
        have = self.pos.get(s, (D(0), D(0)))[0]
        opens = have * (1 if body["side"] == "buy" else -1) >= 0
        if opens and body["position_effect"] == "close":
            return 422, {"code": "order_refused", "message": "no", "details": {"reason": "nothing_to_close"}}
        if opens and qty * self.prices[s] > self.equity() / 4:
            return 422, {"code": "order_refused", "message": "no", "details": {"reason": "size_cap"}}
        self.seq += 1
        o = {"id": "o%d" % self.seq, "seq": self.seq, "status": "accepted", "filled_qty": "0", "fees": "0", "sent": body, **body}
        self.orders.append(o)
        self.receipts[o["id"]] = self.receipt(o, body)
        if fault != "slow":
            if body["position_effect"] == "close":
                qty = min(qty, abs(have))
            if fault == "partial":
                qty = (qty / 2).quantize(D("0.0001"))
            self.fill(o, qty)
            o["status"] = "cancelled" if fault == "partial" else "filled"
            if fault == "partial":
                o["reason"] = "volume_cap"
        if fault == "drop":
            return None
        if fault == "500":
            return 500, {"code": "internal", "message": "oops"}
        return 202, {"order": o, "receipt": self.receipts[o["id"]]}
