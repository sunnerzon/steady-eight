import hashlib
import json
import os
import unittest

from trader.bot import parse_time
from trader.receipt import problem, request_hash, verify

BIND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "PREDICTED.json")

H = bytes.fromhex


class Ed25519(unittest.TestCase):
    """RFC 8032, section 7.1, test 1."""
    KEY = H("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    SIG = H("e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
            "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b")

    def test_vector(self):
        self.assertTrue(verify(self.KEY, b"", self.SIG))

    def test_anything_changed_is_false(self):
        flip = lambda b, i: b[:i] + bytes([b[i] ^ 1]) + b[i + 1:]
        self.assertFalse(verify(self.KEY, b"x", self.SIG))
        self.assertFalse(verify(self.KEY, b"", self.SIG[:-1]))
        self.assertFalse(verify(bytes(32), b"", self.SIG))
        for i in (0, 31, 32, 63):
            self.assertFalse(verify(self.KEY, b"", flip(self.SIG, i)))
        self.assertFalse(verify(flip(self.KEY, 0), b"", self.SIG))


class RealReceipt(unittest.TestCase):
    """The rules held to the venue's own signed receipt of the bind order, not to the fake venue."""
    # published at GET /v1/log/keys
    KEYS = [{"key_id": "receipt-398e9ec12bbe", "algorithm": "ed25519", "purpose": "receipt",
             "public_key": "NTD6kxXJpAs3w9kpiyolAI4lg7U8BmOIBWkkzDpd7m0=", "valid_from": "2026-12-21T18:51:10.14001Z"}]
    SENT = ("client_order_id", "symbol", "asset_class", "side", "type", "time_in_force", "qty", "limit_price")

    def setUp(self):
        with open(BIND, encoding="utf-8") as f:
            bind = json.load(f)
        self.order, self.receipt = bind["order"], bind["receipt"]
        self.body = {k: self.order[k] for k in self.SENT}  # the request, without extended_hours

    def check(self, body=None, **changes):
        return problem(dict(self.receipt, **changes), body or self.body, self.order, self.order["agent_id"], self.KEYS,
                       parse_time(self.order["accepted_at"]), parse_time)

    def test_genuine(self):
        self.assertIsNone(self.check())
        self.assertIsNone(self.check(dict(self.body, extended_hours=False)))

    def test_hash_spelled_out_by_hand(self):
        text = ('{"asset_class":"%(asset_class)s","client_order_id":"%(client_order_id)s","extended_hours":false,'
                '"limit_price":"%(limit_price)s","qty":"%(qty)s","side":"%(side)s","symbol":"%(symbol)s",'
                '"time_in_force":"%(time_in_force)s","type":"%(type)s"}' % self.body)
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), self.receipt["body_hash"])
        self.assertEqual(request_hash(self.body), self.receipt["body_hash"])

    def test_any_other_request_fails(self):
        others = [dict(self.body, **{k: v + "0"}) for k, v in self.body.items()]
        others += [{k: v for k, v in self.body.items() if k != gone} for gone in self.SENT if gone != "client_order_id"]
        others += [dict(self.body, **extra) for extra in (
            {"extended_hours": True}, {"extended_hours": None}, {"position_effect": "open"}, {"position_effect": "close"},
            {"stop_price": "1"}, {"notional": "1"}, {"unknown": 1})]
        for body in others:
            with self.subTest(body=sorted(body)):
                self.assertNotEqual(request_hash(body), self.receipt["body_hash"])
                self.assertIsNotNone(self.check(body))

    def test_any_changed_receipt_field_fails(self):
        for k, v in self.receipt.items():
            with self.subTest(k):
                self.assertIsNotNone(self.check(**{k: v + 1 if isinstance(v, int) else v[:-1] + ("0" if v[-1] != "0" else "1")}))
        other = dict(self.order)
        other.pop("seq"), other.pop("event_seq")
        self.order = other  # nothing left to compare the sequence with: the signature alone must catch it
        self.assertEqual(self.check(event_seq=self.receipt["event_seq"] + 1), "receipt signature is false")
