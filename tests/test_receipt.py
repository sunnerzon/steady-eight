import unittest

from trader.receipt import verify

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
