import unittest

from backtest import holdout as T


def cell(wins, n=100, first=0, liq=0, gap=0, ten=None):
    return {"joint": [first <= i < first + wins for i in range(n)], "liquidations": liq, "gap_liquidations": gap,
            "ten_fills": n if ten is None else ten}


def cells(mf, ma, ef, ea):
    return {("momentum", "fixed"): mf, ("momentum", "adaptive"): ma, ("equal", "fixed"): ef, ("equal", "adaptive"): ea}


class Rule(unittest.TestCase):
    def test_sign_p(self):
        self.assertEqual(T.sign_p([1, 1, 0], [0, 1, 0]), 0.5)
        self.assertEqual(T.sign_p([1] * 5, [0] * 5), 1 / 32)
        self.assertEqual(T.sign_p([0, 1], [0, 1]), 1.0)

    def test_simple_wins_without_proof(self):
        self.assertEqual(T.decide(cells(cell(5), cell(12), cell(5), cell(11)))[0], ("equal", "adaptive"))
        self.assertEqual(T.decide(cells(cell(5), cell(6), cell(5), cell(6)))[0], ("equal", "fixed"))

    def test_proof_keeps_momentum(self):
        self.assertEqual(T.decide(cells(cell(5), cell(30), cell(5), cell(12)))[0], ("momentum", "adaptive"))

    def test_clearly_worse_simple_choice_is_not_taken(self):
        final, _, steps = T.decide(cells(cell(0), cell(4), cell(0), cell(0)))
        self.assertEqual(final, ("momentum", "adaptive"))
        self.assertIn("NOT proven", steps[-1]["why"])

    def test_gates(self):
        self.assertEqual(T.decide(cells(cell(5), cell(30, gap=1), cell(5), cell(12)))[0], ("equal", "adaptive"))
        self.assertEqual(T.decide(cells(*[cell(5, liq=1)] * 4))[:2], (("equal", "fixed"), 2))
        self.assertFalse(T.qualifies(cell(5, ten=98)))


class Select(unittest.TestCase):
    """The settings writer, on a hand-made table: no result file is read."""

    @staticmethod
    def row(gross, p, gap=0.0, ten=1.0, strategy="equal"):
        return {"strategy": strategy, "gross": gross, "param_now": [4, 1], "p_target": p, "p_ten_fills": ten,
                "stress": {"15% adverse gap": {"p_liquidation": gap}, "static risk": {"p_target": 0.5 - p}}}

    def choose(self, rows, risk="adaptive", gross=3):
        from backtest.select import choose
        return choose({"target": 6.0, "rows": rows}, {"choice": {"strategy": "equal", "risk": risk, "gross": gross}})

    def test_best_level_inside_the_limits(self):
        rows = [self.row(1, 0.1), self.row(2, 0.2), self.row(3, 0.3), self.row(3.5, 0.4), self.row(3, 0.9, strategy="momentum")]
        got = self.choose(rows)
        self.assertEqual((got["strategy"], got["gross"], got["adaptive"], got["target"]), ("equal", 3, True, 6.0))
        self.assertEqual(self.choose(rows, gross=2)["gross"], 2)
        self.assertEqual(self.choose(rows, risk="fixed")["gross"], 1)

    def test_gap_and_fill_gates(self):
        self.assertEqual(self.choose([self.row(1, 0.1), self.row(2, 0.2, ten=0.9), self.row(3, 0.3, gap=0.005)])["gross"], 1)
