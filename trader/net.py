"""Small HTTP client on the standard library: keep-alive, proxy support, bounded retries.

Only idempotent requests are retried here. Order submission has its own rules (see
`trader.exchange`), so it always calls with attempts=1.
"""
import http.client
import json
import threading
import time
import urllib.parse
import urllib.request


class NetError(Exception):
    """No usable HTTP answer: the outcome of the request is unknown."""


class Http:
    def __init__(self, timeout=10.0):
        self.timeout = timeout
        self._local = threading.local()

    def _connect(self, scheme, netloc):
        pool = self._local.__dict__.setdefault("pool", {})
        conn = pool.get((scheme, netloc))
        if conn is not None:
            return conn
        host = urllib.parse.urlsplit("//" + netloc).hostname
        proxy = None if urllib.request.proxy_bypass(host) else urllib.request.getproxies().get(scheme)
        cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        if proxy and scheme == "https":
            p = urllib.parse.urlsplit(proxy if "://" in proxy else "http://" + proxy)
            conn = cls(p.hostname, p.port or 80, timeout=self.timeout)
            conn.set_tunnel(netloc)
        else:
            conn = cls(netloc, timeout=self.timeout)
        pool[(scheme, netloc)] = conn
        return conn

    def _drop(self, scheme, netloc):
        conn = self._local.__dict__.get("pool", {}).pop((scheme, netloc), None)
        if conn is not None:
            conn.close()

    def request(self, method, url, body=None, headers=None, attempts=1, pause=0.3, budget=None):
        """Return (status, lower-cased headers, parsed JSON or None). Raise NetError when unanswered.

        budget: seconds after which no further attempt starts."""
        began = time.monotonic()
        u = urllib.parse.urlsplit(url)
        path = (u.path or "/") + ("?" + u.query if u.query else "")
        hdrs = {"Accept": "application/json", "User-Agent": "paper-bot/1"}
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        last = "no attempt"
        for i in range(attempts):
            if i:
                if budget is not None and time.monotonic() - began > budget:
                    break
                time.sleep(pause)
            try:
                conn = self._connect(u.scheme, u.netloc)
                conn.request(method, path, body=data, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
            except (OSError, http.client.HTTPException) as e:
                self._drop(u.scheme, u.netloc)
                last = type(e).__name__  # never the message: it could carry request details
                continue
            if resp.will_close:
                self._drop(u.scheme, u.netloc)
            if resp.status >= 500 and i + 1 < attempts:
                last = "http %d" % resp.status
                continue
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = None
            return resp.status, {k.lower(): v for k, v in resp.getheaders()}, parsed
        raise NetError("%s %s%s: %s" % (method, u.netloc, u.path, last))
