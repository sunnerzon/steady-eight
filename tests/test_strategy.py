import math
import random
import unittest

from trader import strategy as S
from trader.scoring import mppm


def walk(n, seed=1):
    r, c = random.Random(seed), [100.0]
    for _ in range(n - 1):
        c.append(c[-1] * math.exp(r.gauss(0, 0.01)))
    return c, [x * 1.004 for x in c], [x * 0.996 for x in c]


class Signals(unittest.TestCase):
    def test_no_look_ahead(self):
        c, h, l = walk(900)
        t = [i * 3600 for i in range(900)]
        for name in S.SIGNALS:
            for p in S.PARAMS[name]:
                full = S.signal_series(name, p, t, c, h, l)
                cut = S.signal_series(name, p, t[:700], c[:700], h[:700], l[:700])
                self.assertEqual(full[:700], cut, (name, p))
                self.assertTrue(all(-1 <= x <= 1 for x in full))

    def test_directions(self):
        up = [100 * 1.002 ** i for i in range(300)]
        self.assertGreater(S.momentum(up, up, up, 24)[-1], 0.5)
        self.assertEqual(S.breakout(up, up, up, 24)[-1], 1.0)
        down = up[::-1]
        self.assertLess(S.momentum(down, down, down, 24)[-1], -0.5)
        flat = [100 + (i % 2) * 0.1 for i in range(100)] + [101.0]
        self.assertEqual(S.reversion(flat, flat, flat, 48)[-1], 0.0)  # beyond 3.5 sd: not faded
        flat[-1] = 100.21
        self.assertEqual(S.reversion(flat, flat, flat, 48)[-1], -1.0)

    def test_resample_uses_closed_bars_only(self):
        c, h, l = walk(48)
        t = [i * 3600 for i in range(48)]
        C, H, L, idx = S.resample(t, c, h, l, 4)
        self.assertEqual(idx[:5], [-1, -1, -1, 0, 0])
        self.assertEqual((C[0], H[0], L[0]), (c[3], max(h[:4]), min(l[:4])))


class Sizing(unittest.TestCase):
    def test_gross_and_coin_caps(self):
        r = random.Random(3)
        for _ in range(300):
            k = r.randint(1, 8)
            sig = {i: r.uniform(-1, 1) for i in range(k)}
            w = S.weights(sig, {i: r.uniform(0.01, 0.2) for i in range(k)}, 3)
            self.assertLessEqual(sum(map(abs, w.values())), 3 + 1e-9)
            self.assertTrue(all(abs(x) <= 1.5 + 1e-9 for x in w.values()))

    def test_worth_trading(self):
        self.assertTrue(S.worth_trading(0, 0.01))
        self.assertTrue(S.worth_trading(-0.01, 0.01))
        self.assertFalse(S.worth_trading(0, 0))
        self.assertFalse(S.worth_trading(1.0, 0.9))
        self.assertTrue(S.worth_trading(1.0, 0.7))


class Risk(unittest.TestCase):
    LATER = [1, 1, 1, 0.9]

    def mult(self, done, today=0.0, target=6):
        n0 = S.needed_per_day(target, [0, 0], 0, 1, [1] + self.LATER)
        return S.risk_multiplier(target, n0, [0, 0] + done, today, 1, self.LATER)

    def test_needed_per_day_reaches_the_target(self):
        x = S.needed_per_day(6, [0, 0], 0, 1, [1, 1, 1, 1, 0.9])
        got = mppm([0, 0] + [math.exp(x) - 1] * 5 + [math.exp(0.9 * x) - 1])
        self.assertAlmostEqual(got, 6, delta=0.01)

    def test_ahead_lowers_and_behind_raises(self):
        self.assertLess(self.mult([0.05]), 1)
        self.assertGreater(self.mult([-0.02]), 1)
        self.assertLess(self.mult([0.05]), self.mult([0.02]))

    def test_target_banked_means_flat(self):
        # five strong days, almost nothing left: the rest at zero still scores above the target
        self.assertEqual(S.risk_multiplier(6, 0.024, [0, 0, .1, .1, .1, .1], 0.05, 1, [0.9]), 0.0)

    def test_losing_streak_never_passes_the_cap(self):
        for g in (1, 2, 3, 3.5, 4.5):
            done = []
            for _ in range(3):
                done.append(-0.10)
                m = S.risk_multiplier(6, 0.024, [0, 0] + done, -0.05, 0.5, [1, 0.9])
                self.assertLessEqual(m, S.MULT_MAX)
                self.assertLessEqual(S.effective_gross(g, m), S.gross_cap())
                self.assertLess(S.gross_cap(), 3.6)
        self.assertLessEqual(m, 1.0)  # target out of reach: no chasing

    def test_limits_follow_the_target(self):
        low, high = (S.limits(t, S.needed_per_day(t, [0, 0], 0, 0.5, [1] + self.LATER)) for t in (2, 8))
        for k in ("coin_loss", "day_loss", "drawdown", "day_lock"):
            self.assertLess(low[k], high[k])

    def test_liquidation_distance_and_buffer(self):
        eq, gross = 100.0, 300.0
        d = S.liq_distance(eq, gross, 30.0)
        # after that adverse move, equity equals maintenance
        self.assertAlmostEqual(eq - gross * d, 0.10 * gross * (1 - d))
        self.assertEqual(S.buffer_scale(eq, gross, 30.0, 0.12), 1.0)
        k = S.buffer_scale(60.0, gross, 30.0, 0.12)
        self.assertLess(k, 1)
        self.assertGreaterEqual(S.liq_distance(60.0, gross * k, 30.0 * k), 0.12)
        self.assertAlmostEqual(S.liq_distance(1, S.max_gross_for_buffer(0.15), 0.1 * S.max_gross_for_buffer(0.15)), 0.15)
