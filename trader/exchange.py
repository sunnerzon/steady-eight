"""predicted.gg client. Reads retry; an order is sent once per call and never guesses its outcome."""
from .net import Http, NetError

FINAL = {"filled", "cancelled", "rejected", "expired"}


class ApiDown(Exception):
    """The venue gave no usable answer; nothing is known about the request."""


class Fatal(Exception):
    """The program cannot go on (bad key, broken contract)."""


class Exchange:
    def __init__(self, base, key, http=None, pause=0.4):
        self.base = base.rstrip("/")
        self._auth = {"Authorization": "Bearer " + key}
        self.http = http or Http(timeout=10)
        self.pause = pause
        self.receipt = None  # of the last accepted order
        self.proven = False  # the key has worked: a later 401 or 403 is an outage, not a bad key

    def __repr__(self):
        return "Exchange(%s)" % self.base

    def _call(self, method, path, body=None, attempts=1):
        try:
            return self.http.request(method, self.base + path, body=body, headers=self._auth, attempts=attempts, pause=self.pause, budget=20)
        except NetError as e:
            raise ApiDown(str(e)) from None

    def _get(self, path, missing_ok=False):
        status, headers, body = self._call("GET", path, attempts=8)
        if status in (401, 403) and not self.proven:
            raise Fatal("the API key was refused (http %d)" % status)
        if status == 404 and missing_ok:
            return None
        if status != 200 or not isinstance(body, dict):
            raise ApiDown("GET %s: http %d" % (path.split("?")[0], status))
        self.proven = True
        return body

    def _pages(self, path, after=0):
        while True:
            page = self._get("%s%safter=%d&limit=200" % (path, "&" if "?" in path else "?", after))
            yield from page["items"]
            if not page["has_more"]:
                return
            # a page may be short or empty while more follow
            cursor = page.get("next_cursor") or (page["items"][-1]["seq"] if page["items"] else after)
            if cursor <= after:
                raise ApiDown("GET %s: the cursor does not move" % path.split("?")[0])
            after = cursor

    def account(self):
        return self._get("/v1/account")

    def me(self):
        return self._get("/v1/me")

    def keys(self):
        return self._get("/v1/log/keys")["items"]

    def positions(self):
        return self._get("/v1/positions")["items"]

    def fills(self, after=0):
        return list(self._pages("/v1/fills", after))

    def orders(self, status="all"):
        return list(self._pages("/v1/orders?status=" + status))

    def instrument(self, symbol):
        return self._get("/v1/instruments/" + symbol, missing_ok=True)

    def order(self, order_id):
        return self._get("/v1/orders/" + order_id)

    def find(self, client_order_id):
        """The order with this client id, or None when the venue says it has none."""
        items = self._get("/v1/orders?client_order_id=" + client_order_id)["items"]
        return next((o for o in items if o["client_order_id"] == client_order_id), None)

    def cancel(self, order_id):
        self._call("DELETE", "/v1/orders/" + order_id)

    def submit(self, body):
        """("accepted", order) | ("refused", reason) | ("limited", seconds) | ("unknown", why)"""
        try:
            status, headers, answer = self._call("POST", "/v1/orders", body)
        except ApiDown as e:
            return "unknown", str(e)
        answer = answer if isinstance(answer, dict) else {}
        if status in (200, 202):
            order, self.receipt = answer.get("order"), answer.get("receipt")
            return ("accepted", order) if order and order.get("id") else ("unknown", "answer without an order")
        if status == 429:
            try:
                wait = float(headers.get("retry-after", 20))
            except ValueError:
                wait = 20.0
            return "limited", max(1.0, wait)
        if status >= 500 or status in (401, 403, 408):
            return "unknown", "http %d" % status
        details = answer.get("details") if isinstance(answer.get("details"), dict) else {}
        return "refused", str(details.get("reason") or answer.get("code") or "http %d" % status)
