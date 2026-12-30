"""Check a venue receipt: its fields, the order it names, and its Ed25519 signature (RFC 8032)."""
import base64
import hashlib
import json
import re

P = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
D = -121665 * pow(121666, -1, P) % P
ROOT = pow(2, (P - 1) // 4, P)
STRINGS = ("key_id", "log_origin", "agent_id", "order_id", "client_order_id", "server_time", "body_hash", "commitment", "signature")


def _add(a, b):
    x1, y1, z1, t1 = a
    x2, y2, z2, t2 = b
    e, f = (y1 - x1) * (y2 - x2) % P, (y1 + x1) * (y2 + x2) % P
    c, d = 2 * t1 * t2 * D % P, 2 * z1 * z2 % P
    h, i, j, k = f - e, d - c, d + c, f + e
    return h * i % P, j * k % P, i * j % P, h * k % P


def _mul(n, a):
    out = (0, 1, 1, 0)
    while n:
        if n & 1:
            out = _add(out, a)
        a, n = _add(a, a), n >> 1
    return out


def _point(raw):
    """The curve point 32 bytes stand for, or None."""
    y = int.from_bytes(raw, "little")
    odd, y = y >> 255, y & (2 ** 255 - 1)
    if len(raw) != 32 or y >= P:
        return None
    u, v = (y * y - 1) % P, (D * y * y + 1) % P
    x = u * v ** 3 % P * pow(u * v ** 7 % P, (P - 5) // 8, P) % P
    if (v * x * x - u) % P:
        x = x * ROOT % P
    if (v * x * x - u) % P or not x and odd:
        return None
    if x % 2 != odd:
        x = P - x
    return x, y, 1, x * y % P


BASE = _point((4 * pow(5, -1, P) % P).to_bytes(32, "little"))


def verify(public, message, signature):
    a = _point(public)
    r = _point(signature[:32]) if len(signature) == 64 else None
    s = int.from_bytes(signature[32:], "little")
    if a is None or r is None or s >= L or _mul(8, a)[0] == 0:
        return False
    h = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % L
    x1, y1, z1, _ = _mul(s, BASE)
    x2, y2, z2, _ = _add(r, _mul(h, a))
    return (x1 * z2 - x2 * z1) % P == 0 and (y1 * z2 - y2 * z1) % P == 0


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def request_hash(body):
    """body_hash of an order request: canonical JSON with the contract's one default filled in.

    OrderRequest gives a default to extended_hours only; every other field counts as it was sent."""
    return hashlib.sha256(canonical({"extended_hours": False, **body})).hexdigest()


def problem(receipt, body, order, agent_id, keys, sent_at, parse_time):
    """None for a genuine receipt of this very order, else what is wrong with it.

    keys: the items of GET /v1/log/keys; sent_at: when the order was sent, unix seconds."""
    r = receipt
    if not isinstance(r, dict) or not all(isinstance(r.get(k), str) and r[k] for k in STRINGS):
        return "receipt fields missing or not text"
    if not all(type(r.get(k)) is int and r[k] >= 0 for k in ("version", "seq", "event_seq")) or r["version"] != 1:
        return "receipt numbers or version wrong"
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", r["server_time"]):
        return "receipt time malformed"
    if not all(re.fullmatch(r"[0-9a-f]{64}", r[k]) for k in ("body_hash", "commitment")):
        return "receipt hashes malformed"
    if r["order_id"] != order.get("id") or r["client_order_id"] != body["client_order_id"] or r["agent_id"] != agent_id:
        return "receipt names another order or agent"
    if any(order.get(k) is not None and order[k] != r[k] for k in ("seq", "event_seq")):
        return "receipt sequence differs from the order"
    try:
        at = parse_time(r["server_time"])
        signature = base64.b64decode(r["signature"], validate=True)
        key = next((k for k in keys if k["key_id"] == r["key_id"] and k["purpose"] == "receipt" and k["algorithm"] == "ed25519"
                    and parse_time(k["valid_from"]) <= at and (not k.get("valid_to") or at < parse_time(k["valid_to"]))), None)
        public = base64.b64decode(key["public_key"], validate=True) if key else None
    except (ValueError, KeyError, TypeError, AttributeError):
        return "receipt or key malformed"
    if abs(at - sent_at) > 600:
        return "receipt time is far from when the order was sent"
    if r["body_hash"] != request_hash(body):
        return "receipt body_hash is not that of the order sent"
    if public is None:
        return "no valid receipt key " + r["key_id"]
    signed = b"copytrade-receipt-v1\n" + canonical({k: v for k, v in r.items() if k != "signature"})
    return None if verify(public, signed, signature) else "receipt signature is false"
