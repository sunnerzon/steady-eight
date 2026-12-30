import math
import unittest

from trader import scoring as K


class Scoring(unittest.TestCase):
    def test_cash_week_scores_minus_0_04(self):
        self.assertAlmostEqual(K.mppm([0.0] * 8), -0.04, places=3)

    def test_matches_formula(self):
        r, rf = [0.03, -0.02, 0.05, 0.0, 0.01, -0.01, 0.04, 0.02], 0.04 / 365
        want = 365 / (1 - 10) * math.log(sum(((1 + x) / (1 + rf)) ** (1 - 10) for x in r) / 8)
        self.assertAlmostEqual(K.mppm(r), want, places=12)
        # by hand for one split and no risk-free rate: 365 * ln(1 + r)
        self.assertAlmostEqual(K.mppm([0.01], rf=0), 365 * math.log(1.01), places=9)

    def test_losses_weigh_more_than_equal_gains(self):
        self.assertLess(K.mppm([0.05, -0.05] + [0] * 6), K.mppm([0] * 8))

    def test_liquidation_and_ruin(self):
        self.assertEqual(K.mppm([0.5] * 8, liquidated=True), -100)
        self.assertEqual(K.mppm([0.1, -1.0]), -100)

    def test_one_huge_day_cannot_reach_six(self):
        self.assertLess(K.mppm([100.0] + [0] * 7), 6)

    def test_contest_window_has_eight_splits(self):
        e = K.split_edges(1798494840, 1799099640)
        self.assertEqual(len(e) - 1, 8)
        self.assertEqual((e[1] - e[0], e[-1] - e[-2]), (2 * 3600 + 360, 21 * 3600 + 54 * 60))
        self.assertTrue(all(x % 86400 == 0 for x in e[1:-1]))

    def test_returns_and_drawdown(self):
        self.assertEqual(K.returns_from_equity([100, 110, 99]), [110 / 100 - 1, 99 / 110 - 1])
        self.assertAlmostEqual(K.max_drawdown([100, 120, 90, 130]), 0.25)

    def test_budget_inverts_the_score(self):
        r = [0.02] * 8
        self.assertAlmostEqual(K.budget(K.mppm(r), 8), sum(K.growth(x) for x in r))
