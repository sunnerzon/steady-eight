import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

from trader import bot as B
from trader.exchange import ApiDown, Exchange, Fatal
from trader.net import Http, NetError
from trader.store import Store
from tests.venue import KEY, P, Venue

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COINS = ["BTC", "ETH", "SOL"]
CFG = {"strategy": "momentum", "param": [4, 42], "gross": 3, "adaptive": True, "target": 6.0, "coins": COINS}
T0 = 1798653600 + 60  # 2026-12-30T18:01Z


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class FakeMarket:
    """Steady trends: BTC and ETH up, SOL down."""

    def __init__(self, venue, clock):
        self.venue, self.clock, self.coins, self.ok = venue, clock, COINS, True
        self.margin_tiers = {c: [(0.0, 10.0), (2e7, 5.0)] for c in COINS}

        self.depth = {}  # coin: USD on each of two levels, 1 bp and 30 bp from the middle

    def tiers(self):
        return self.margin_tiers

    def book(self, coin):
        p, usd = float(self.venue.prices[coin + P]), self.depth.get(coin, 1e7)
        return usd and tuple([(p * (1 + k * x), usd / p) for x in (0.0001, 0.003)] for k in (-1, 1))

    def mids(self):
        if not self.ok:
            raise NetError("no data")
        return {c: float(self.venue.prices[c + P]) for c in COINS}

    def history(self):
        end, out = int(self.clock()) // 3600 * 3600, {}
        for c, g in zip(COINS, (1.001, 1.0012, 0.999)):
            last = float(self.venue.prices[c + P])
            rows = []
            for i in range(1000):
                x = last * g ** (i - 999) * (1 + 0.004 * (-1) ** i)
                rows.append((end - (1000 - i) * 3600, x, x * 1.003, x * 0.997, x, 1e8))
            out[c] = rows
        return out


class Case(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.venue = Venue({"BTC": 50000, "ETH": 2000, "SOL": 100})
        self.addCleanup(self.venue.close)
        self.clock, self.lines = Clock(), []
        self.venue.clock = self.clock
        self.store = None
        self.bot = self.start()

    def start(self, live=True, cfg=CFG, commit="abcdef12", **kw):
        if self.store:
            self.store.close()
        self.store = Store(self.dir.name, commit)
        self.addCleanup(self.store.close)
        self.market = FakeMarket(self.venue, self.clock)
        ex = Exchange(self.venue.url, KEY, Http(timeout=2), pause=0)
        kw.setdefault("trial_required", False)  # the trial has its own tests
        return B.Bot(ex, self.market, self.store, cfg, self.lines.append, live, self.clock, self.clock.sleep, **kw)

    def passes(self, n=1, step=30):
        for _ in range(n):
            alive = self.bot.run_once()
            self.clock.t += step
        return alive

    def said(self, text):
        return any(text in x for x in self.lines)

    def gross(self):
        return float(self.venue.gross() / self.venue.equity())

    def numbers(self):
        return [int(b["client_order_id"].rsplit(".", 1)[1]) for b in self.venue.posts]

    def ids(self):
        return [o["client_order_id"] for o in self.venue.orders]


class Orders(Case):
    def test_builds_the_book_in_small_tagged_orders(self):
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)
        self.assertLess(self.gross(), 3.1)
        self.assertGreaterEqual(len(self.venue.fills), 10)
        self.assertEqual(self.ids(), ["mf1.abcdef12.%d" % (i + 1) for i in range(len(self.venue.orders))])
        self.assertTrue(all(o["asset_class"] == "crypto" for o in self.venue.orders))
        self.assertGreater(self.venue.pos["BTC" + P][0], 0)
        self.assertLess(self.venue.pos["SOL" + P][0], 0)
        self.assertIsNone(self.bot.st["halt"])
        self.assertEqual(self.bot.st["ledger"]["fills"], len(self.venue.fills))

    def test_nothing_is_repeated_without_a_reason(self):
        self.passes(3)
        n = len(self.venue.posts)
        self.passes(20)
        self.assertEqual(len(self.venue.posts), n)

    def test_partial_fill_is_completed_after_a_minute(self):
        self.venue.faults = ["partial"]
        self.passes(1)
        self.assertEqual(self.venue.orders[0]["status"], "cancelled")
        self.passes(5)
        self.assertGreater(self.gross(), 2.7)
        self.assertIsNone(self.bot.st["halt"])

    def test_refusal(self):
        self.venue.faults = ["refuse"]
        self.passes(1)
        self.assertTrue(self.said("refused: volume_cap"))
        self.passes(15)
        self.assertGreater(self.gross(), 2.7)
        self.assertEqual(self.numbers(), sorted(set(self.numbers())))

    def test_429_waits_as_told(self):
        self.venue.faults = [None, "429"]
        self.passes(1, step=3)
        n = len(self.venue.posts)
        self.assertEqual(n, 2)
        self.passes(1, step=10)  # still inside Retry-After
        self.assertEqual(len(self.venue.posts), n)
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def test_lost_answer_does_not_double_the_order(self):
        for fault in ("drop", "500"):
            with self.subTest(fault):
                self.venue.faults = [fault]
                self.passes(2)
                self.assertEqual(len(self.ids()), len(set(self.ids())))
                self.assertIsNone(self.bot.st["halt"])
        self.assertLess(self.gross(), 3.1)

    def test_lost_request_is_resent_under_the_same_number(self):
        self.venue.faults = ["500-lost"]
        self.passes(1)
        self.assertEqual(self.venue.posts[0], self.venue.posts[1])
        self.assertEqual(self.numbers()[:3], [1, 1, 2])
        self.assertEqual(len(self.ids()), len(set(self.ids())))

    def test_order_that_stays_open_is_cancelled(self):
        self.venue.faults = ["slow"]
        self.passes(6)
        self.assertEqual(self.venue.orders[0]["status"], "cancelled")
        self.assertIsNone(self.bot.st["halt"])
        self.assertGreater(self.gross(), 2.7)

    def test_allowance_keeps_a_reserve_for_exits(self):
        for i in range(30):
            self.store.intent({"symbol": "BTC" + P}, self.clock())
            self.store.outcome("mf1.abcdef12.%d" % (i + 1), "refused")
        self.assertLess(self.bot.allowance(), 1)
        self.clock.t += 60
        self.assertAlmostEqual(self.bot.allowance(), 3, places=1)
        self.passes(1)
        self.assertEqual(self.venue.posts, [])

    def test_rate_limited_resend_of_an_accepted_order(self):
        """Accepted, answer lost, the lookup fails too, the resend is rate limited: still our order."""
        find, calls = self.bot.ex.find, []

        def blind(cid):
            calls.append(cid)
            if len(calls) == 1:
                raise ApiDown("lookup lost")
            return find(cid)

        self.bot.ex.find = blind
        submit, tries = self.bot.ex.submit, []

        def limited(body):
            tries.append(body)
            return ("limited", 5.0) if len(tries) == 2 else submit(body)

        self.bot.ex.submit = limited
        self.venue.faults = ["drop"]
        self.passes(1)
        self.assertEqual(self.store.intents["mf1.abcdef12.1"]["status"], "sent")
        self.assertEqual(len(self.venue.orders), 1)
        self.passes(3)
        self.assertIsNone(self.bot.st["halt"])
        self.assertGreater(self.gross(), 2.7)
        self.assertLess(self.gross(), 3.1)

    def test_empty_page_with_more_behind_it(self):
        self.passes(3)
        get, seen = self.bot.ex._get, []

        def odd(path, missing_ok=False):
            seen.append(path)
            if len(seen) == 1:
                return {"items": [], "has_more": True, "next_cursor": 1}
            return get(path, missing_ok)

        self.bot.ex._get = odd
        self.assertEqual(len(self.bot.ex.fills()), len([f for f in self.venue.fills if f["seq"] > 1]))
        self.bot.ex._get = lambda *a: {"items": [], "has_more": True}
        with self.assertRaises(ApiDown):
            self.bot.ex.fills()

    def test_market_that_opens_later_is_used(self):
        real = self.bot.ex.instrument
        self.bot.ex.instrument = lambda s: dict(real(s), tradable=False)
        self.passes(3)
        self.assertEqual(self.venue.posts, [])
        self.bot.ex.instrument = real
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def test_dry_run_sends_nothing(self):
        self.bot = self.start(live=False)
        self.passes(2)
        self.assertEqual(self.venue.posts, [])
        self.assertTrue(self.said("DRY RUN would send buy"))

    def test_only_perpetuals_can_be_ordered(self):
        with self.assertRaises(ValueError):
            self.bot.place("AAPL", "buy", B.dec(1), False)


class Restart(Case):
    def test_state_and_numbers_survive(self):
        self.passes(3)
        n = len(self.venue.posts)
        self.bot = self.start()
        self.passes(3)
        self.assertEqual(len(self.venue.posts), n)
        self.venue.prices["BTC" + P] *= B.dec("0.99")
        self.clock.t += 4 * 3600
        self.bot = self.start(commit="12abcdef")
        self.bot.st["goal"], self.bot.st["locked"] = {}, True
        self.passes(1)
        self.assertGreater(self.numbers()[n], self.numbers()[n - 1])
        self.assertTrue(self.ids()[-1].startswith("mf1.12abcdef."))

    def test_restart_halfway_through_building(self):
        self.venue.faults = [None, None, "429"]
        self.passes(1)
        self.assertLess(self.gross(), 1)
        self.bot = self.start()
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def kill_after_send(self, fault):
        """A real process, killed with SIGKILL while its order is out and unanswered."""
        self.store.close()
        self.venue.faults = [fault]
        code = textwrap.dedent("""
            import sys, time
            from trader.bot import Bot
            from trader.exchange import Exchange
            from trader.net import Http
            from trader.store import Store
            from tests.venue import KEY, P
            s = Store(sys.argv[2], "abcdef12")
            b = Bot(Exchange(sys.argv[1], KEY, Http(timeout=30)), None, s, {}, print, True)
            b.place("BTC" + P, "buy", __import__("decimal").Decimal("0.4"), False)
        """)
        child = subprocess.Popen([sys.executable, "-c", code, self.venue.url, self.dir.name], cwd=ROOT)
        self.venue.on_post = lambda: (child.send_signal(signal.SIGKILL), child.wait())
        self.assertEqual(child.wait(20), -signal.SIGKILL)
        for _ in range(100):  # let the venue finish handling the request
            if len(self.venue.orders) or fault == "500-lost":
                break
            time.sleep(0.02)
        self.venue.on_post = lambda: None
        self.clock.t = time.time()
        self.bot = B.Bot(Exchange(self.venue.url, KEY, Http(timeout=2), pause=0), None, Store(self.dir.name, "abcdef12"), CFG, self.lines.append, True, self.clock, self.clock.sleep)
        self.store = self.bot.store

    def test_killed_between_send_and_answer(self):
        self.kill_after_send("drop")
        self.assertEqual(self.store.intents["mf1.abcdef12.1"]["status"], "sent")
        self.bot.resolve()
        self.assertIsNone(self.bot.reconcile(self.bot.ex.positions()))
        self.assertEqual(self.ids(), ["mf1.abcdef12.1"])
        self.assertEqual(len(self.venue.posts), 1)
        self.bot.place("BTC" + P, "sell", B.dec("0.4"), True)
        self.assertEqual(self.ids(), ["mf1.abcdef12.1", "mf1.abcdef12.2"])

    def test_killed_and_never_arrived(self):
        self.kill_after_send("500-lost")
        self.bot.resolve()
        self.assertTrue(self.bot.unresolved)  # too early to call it lost: nothing may be opened
        self.clock.t += 120
        self.bot.resolve()
        self.assertFalse(self.bot.unresolved)
        self.bot.place("BTC" + P, "buy", B.dec("0.4"), False)
        self.assertEqual(self.ids(), ["mf1.abcdef12.2"])

    def test_half_written_journal_line_is_dropped(self):
        self.store.intent({"symbol": "BTC" + P}, 0)
        self.store.file.write(b'{"e":"intent","id":"mf1.abc')
        self.store.close()
        again = Store(self.dir.name, "abcdef12")
        self.assertEqual(again.intent({}, 0)["id"], "mf1.abcdef12.2")
        again.close()
        self.store = Store(self.dir.name, "abcdef12")
        self.assertEqual(self.store.top, 2)

    def test_second_copy_is_refused(self):
        with self.assertRaises(SystemExit):
            Store(self.dir.name, "abcdef12")


class RiskRules(Case):
    def hold(self):
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def move(self, pct):
        """Every price against the book by pct."""
        for s, (q, _) in list(self.venue.pos.items()):
            self.venue.prices[s] = (self.venue.prices[s] * B.dec(1 - pct if q > 0 else 1 + pct)).quantize(B.dec("0.0001"))

    def test_daily_loss_goes_flat_until_midnight(self):
        self.hold()
        self.bot.st["decided"] += 1000
        self.move(0.045)
        self.passes(2)
        self.assertTrue(self.said("daily loss limit"))
        self.assertEqual(self.venue.pos, {})
        self.bot.st["decided"] = None
        self.passes(5)
        self.assertEqual(self.venue.pos, {})
        self.clock.t = T0 + 6 * 3600
        self.bot.st["decided"], self.bot.st["cooldown"] = None, {}
        self.passes(3)
        self.assertNotEqual(self.venue.pos, {})

    def test_drawdown_is_final(self):
        self.hold()
        self.move(0.09)
        self.passes(2)
        self.assertTrue(self.said("drawdown limit"))
        self.clock.t += 2 * 86400
        self.passes(5)
        self.assertEqual(self.venue.pos, {})

    def test_daily_gain_is_kept(self):
        self.hold()
        self.move(-0.05)
        self.passes(2)
        self.assertTrue(self.said("daily gain kept"))
        self.assertEqual(self.venue.pos, {})

    def test_single_coin_loss(self):
        self.hold()
        s = max(self.venue.pos, key=lambda k: abs(self.venue.pos[k][0] * self.venue.prices[k]))
        self.venue.prices[s] *= B.dec("0.95" if self.venue.pos[s][0] > 0 else "1.05")
        self.passes(3)
        self.assertNotIn(s, self.venue.pos)
        self.assertEqual(len(self.venue.pos), 2)

    def test_liquidation_buffer_cuts_positions(self):
        self.hold()
        before = self.gross()
        self.venue.mm = B.dec("0.25")  # the venue asks for more margin
        self.passes(2)
        self.assertTrue(self.said("liquidation is"))
        self.assertLess(self.gross(), before)
        from trader.strategy import liq_distance
        self.assertGreater(liq_distance(float(self.venue.equity()), float(self.venue.gross()), float(self.venue.gross()) * 0.25), 0.17)

    def test_exposure_cap_after_losses(self):
        self.bot = self.start(cfg=dict(CFG, gross=4.5))
        for day in range(4):
            self.clock.t = T0 + day * 86400
            self.passes(4)
            self.move(0.01)
            self.passes(1)
            self.assertLess(self.gross(), 3.95)  # 17% from liquidation at 10% maintenance

    def test_stale_prices_stop_then_flatten_then_resume(self):
        self.hold()
        held = dict(self.venue.pos)
        self.market.ok = False
        self.passes(40)
        self.assertEqual(self.bot.st["halt"]["kind"], "market data")
        self.assertEqual(self.venue.pos, held)
        self.passes(3, step=3600)
        self.assertEqual(self.venue.pos, {})
        self.market.ok = True
        self.passes(8)
        self.assertIsNone(self.bot.st["halt"])
        self.assertNotEqual(self.venue.pos, {})

    def test_loss_limit_works_without_market_data(self):
        self.hold()
        self.market.ok = False
        self.move(0.045)
        self.passes(1)
        self.assertEqual(self.venue.pos, {})

    def test_venue_outage_halts_and_recovers(self):
        self.hold()
        self.venue.down = True
        self.passes(25)
        self.assertEqual(self.bot.st["halt"]["kind"], "venue")
        self.venue.down = False
        self.passes(4)
        self.assertIsNone(self.bot.st["halt"])

    def test_malformed_answers_do_not_crash_or_trade(self):
        self.venue.reply = {"equity": None}
        self.passes(3)
        self.assertEqual(self.venue.posts, [])
        self.assertTrue(self.said("unexpected answer"))

    def test_foreign_fill_stops_for_good(self):
        self.hold()
        s = "BTC" + P
        self.venue.fill({"id": "x", "symbol": s, "side": "buy", "filled_qty": "0"}, B.dec("0.1"))
        self.passes(2)
        self.assertTrue(self.said("did not send"))
        self.assertTrue(self.bot.st["halt"]["latched"])
        self.assertEqual(self.venue.pos, {})
        self.bot = self.start()
        self.clock.t += 86400
        self.passes(5)
        self.assertEqual(self.venue.pos, {})

    def test_position_that_disagrees_with_fills(self):
        self.hold()
        self.venue.pos["ETH" + P] = (B.dec("1"), B.dec("2000"))
        self.passes(1)
        self.assertEqual(self.bot.st["halt"]["kind"], "reconciliation")

    def test_lost_state_halts_and_adopt_restores(self):
        self.hold()
        for n in ("state.json", "orders.jsonl"):
            os.remove(os.path.join(self.dir.name, n))
        self.bot = self.start()
        self.bot.adopt()
        self.assertIsNone(self.bot.reconcile(self.bot.ex.positions()))
        self.assertEqual(self.store.top, len(self.venue.orders))

    def test_window_end(self):
        self.hold()
        self.clock.t = B.RACE_END + 5
        self.passes(1)
        self.assertEqual(self.venue.pos, {})
        self.assertFalse(self.passes(1))

    def test_one_odd_equity_reading_changes_nothing(self):
        self.hold()
        peak, account, n = self.bot.st["peak"], self.bot.ex.account, []

        def odd():
            n.append(1)
            a = account()
            return dict(a, equity="140000") if len(n) == 1 else a

        self.bot.ex.account = odd
        self.passes(3)
        self.assertAlmostEqual(self.bot.st["peak"], peak, delta=100)
        self.assertGreater(self.gross(), 2.7)

    def test_loss_limit_sees_positions_without_a_mark(self):
        self.hold()
        value = str(self.venue.cash)
        real = self.bot.ex.positions
        self.bot.ex.positions = lambda: [{k: v for k, v in p.items() if k != "mark_price"} for p in real()]
        self.venue.reply = {"equity": value, "at_cost": True}
        self.move(0.045)
        self.passes(1)
        self.assertEqual(self.venue.pos, {})

    def test_late_401_is_an_outage(self):
        self.hold()
        good, self.bot.ex._auth = self.bot.ex._auth, {"Authorization": "Bearer another-fake"}
        self.passes(2)
        self.bot.ex._auth = good
        self.move(0.045)
        self.passes(2)
        self.assertEqual(self.venue.pos, {})

    def test_bad_key_is_fatal(self):
        self.bot.ex = Exchange(self.venue.url, "another-fake", Http(timeout=2))
        with self.assertRaises(Fatal):
            self.bot.run_once()


class Modes(Case):
    EQUAL = dict(CFG, strategy="equal", param=[4, 1])

    def test_equal_weight_buys_every_coin_alike(self):
        self.bot = self.start(cfg=self.EQUAL)
        self.passes(3)
        self.assertGreater(self.gross(), 2.8)
        self.assertGreaterEqual(len(self.venue.fills), 10)
        held = [float(q * self.venue.prices[s]) for s, (q, _) in self.venue.pos.items()]
        self.assertEqual(len(held), len(COINS))
        self.assertLess(max(held) / min(held), 1.05)

    def test_fixed_risk_ignores_progress_and_adaptive_does_not(self):
        for adaptive, low in ((False, False), (True, True)):
            self.bot = self.start(cfg=dict(self.EQUAL, adaptive=adaptive))
            self.bot.st["decided"] = None
            self.bot.track(100000.0, self.clock())
            self.bot.st["done"][-1] = 0.08  # well ahead
            self.passes(1)
            line = next(x for x in reversed(self.lines) if x.startswith("decision"))
            self.assertEqual("risk x1.00" not in line, low)

    def test_shipped_settings(self):
        """What the frozen holdout rule chose (README.md), written out so that no result file is needed."""
        from trader.strategy import MAX_BASE_GROSS
        with open(os.path.join(ROOT, "trader", "settings.json")) as f:
            cfg = json.load(f)
        self.assertEqual({k: cfg[k] for k in ("strategy", "param", "adaptive", "gross", "target")},
                         {"strategy": "equal", "param": [4, 1], "adaptive": True, "gross": 3, "target": 6.0})
        self.assertLessEqual(cfg["gross"], MAX_BASE_GROSS)


class OpeningGate(Case):
    """No opening order without a fresh, complete picture of the account after its fill."""

    def distance(self):
        from trader.strategy import liq_distance
        return liq_distance(float(self.venue.equity()), float(self.venue.gross()), float(self.venue.margin()))

    def opens(self, since=0):
        return [o for o in self.venue.orders[since:] if o["position_effect"] == "open"]

    def test_higher_margin_than_assumed_limits_the_build(self):
        self.venue.mm = B.dec("0.22")
        self.passes(6)
        self.assertGreater(len(self.opens()), 3)
        self.assertGreaterEqual(self.distance(), 0.199)
        self.assertLess(self.gross(), 2.7)
        self.assertTrue(self.said("fits"))
        self.assertFalse(self.said("cutting"))
        n = len(self.venue.posts)
        self.passes(10)
        self.assertEqual(len(self.venue.posts), n)  # it does not keep nibbling at the edge

    def test_every_single_opening_order_leaves_the_reserve(self):
        self.venue.mm = B.dec("0.18")
        seen, submit = [], self.bot.ex.submit

        def watched(body):
            out = submit(body)
            seen.append(self.distance())
            return out

        self.bot.ex.submit = watched
        self.passes(4)
        self.assertGreater(len(seen), 5)
        self.assertGreaterEqual(min(seen), 0.199)

    def test_published_size_tier_is_applied_before_the_venue_shows_it(self):
        self.market.margin_tiers = {c: [(0.0, 10.0), (30000.0, 1.0)] for c in COINS}  # 50% above 30k
        self.passes(4)
        self.venue.margin = lambda: sum(abs(q) * self.venue.prices[s] * B.dec("0.5" if abs(q) * self.venue.prices[s] >= 30000 else "0.1")
                                        for s, (q, _) in self.venue.pos.items())
        self.assertGreater(len(self.opens()), 1)
        self.assertGreaterEqual(self.distance(), 0.199)

    def test_a_cutting_pass_opens_nothing(self):
        self.passes(3)
        self.venue.mm = B.dec("0.42")
        # room to grow is on the table in the same pass: one goal unfilled, one far above the holding
        self.bot.st["goal"]["BTC" + P] *= 2
        s = "SOL" + P
        q = self.venue.pos[s][0]
        self.bot.place(s, "buy", abs(q), True)
        n = len(self.venue.orders)
        self.passes(1)
        self.assertTrue(self.said("cutting positions"))
        self.assertGreater(len(self.venue.orders), n)
        self.assertEqual(self.opens(n), [])
        self.passes(6)
        self.assertGreaterEqual(self.distance(), 0.17)

    def test_cut_too_small_to_send_still_opens_nothing(self):
        self.passes(3)
        self.bot.protect = lambda *a: True  # the buffer rule fired, every single cut is under the minimum
        self.bot.st["goal"]["ETH" + P] *= 1.2
        n = len(self.venue.posts)
        self.passes(3)
        self.assertEqual(len(self.venue.posts), n)
        del self.bot.protect
        self.passes(1)
        self.assertGreater(len(self.venue.posts), n)

    def test_any_reduction_waits_for_the_next_pass(self):
        self.passes(3)
        self.bot.st["goal"]["BTC" + P] = 0.0
        self.bot.st["goal"]["ETH" + P] *= 1.2
        n = len(self.venue.orders)
        self.passes(1)
        self.assertEqual([o["position_effect"] for o in self.venue.orders[n:]], ["close"])
        self.passes(1)
        self.assertEqual({o["symbol"] for o in self.opens(n)}, {"ETH" + P})

    def test_unknown_figures_stop_opening(self):
        full = dict(self.market.margin_tiers)
        cases = {
            "no maintenance": lambda: self.venue.reply.update(maintenance_requirement=None),
            "nonsense maintenance": lambda: self.venue.reply.update(maintenance_requirement="NaN"),
            "zero maintenance with a book": lambda: self.venue.reply.update(maintenance_requirement="0"),
            "unknown domain margin": lambda: self.venue.domain.update(maintenance_requirement=None),
            "unknown domain equity": lambda: self.venue.domain.update(domain_equity=None),
            "no domain at all": lambda: self.venue.reply.update(domains=[]),
            "domain out of session": lambda: self.venue.domain.update(in_session=False),
            "no buying power": lambda: self.venue.domain.update(buying_power="0"),
            "old account": lambda: self.venue.reply.update(as_of="2026-12-30T17:58:00Z"),
            "account without a time": lambda: self.venue.reply.update(as_of=None),
            "positions at cost": lambda: self.venue.reply.update(at_cost=True),
            "no mark time": lambda: self.venue.position_reply.update(marked_at=None),
            "old mark": lambda: self.venue.position_reply.update(marked_at="2026-12-30T17:00:00Z"),
            "no mark": lambda: self.venue.position_reply.update(mark_price=None),
            "no tiers": lambda: setattr(self.market, "margin_tiers", {}),
        }
        self.venue.faults = [None, None, "429"]  # a small book, with a goal still ahead of it
        self.passes(1)
        n = len(self.venue.posts)
        for name, spoil in cases.items():
            with self.subTest(name):
                spoil()
                self.passes(1)
                self.assertEqual(len(self.venue.posts), n)
                self.assertTrue(self.said("not opening") or name == "no mark")
                self.venue.reply, self.venue.position_reply, self.venue.domain, self.market.margin_tiers = {}, {}, {}, full
        self.passes(4)
        self.assertGreater(self.gross(), 2.7)

    def test_published_tiers_are_read_or_unknown(self):
        from trader.market import Market
        m = Market(["BTC", "XYZ", "SOL"])
        m._hl = lambda *a: {"no": "tables"}
        self.assertEqual(m.tiers(), {})
        m._hl = lambda *a: {"universe": [{"name": "BTC", "maxLeverage": 40, "marginTableId": 56}, {"name": "SOL", "maxLeverage": 3, "marginTableId": 3}],
                            "marginTables": [[56, {"marginTiers": [{"lowerBound": "0.0", "maxLeverage": 40}, {"lowerBound": "150000000.0", "maxLeverage": 20}]}]]}
        self.assertEqual(m.tiers(), {"BTC": [(0.0, 40.0), (1.5e8, 20.0)], "SOL": [(0.0, 3.0)]})

    def test_flat_account_without_maintenance_field_stays_flat(self):
        self.venue.reply = {"maintenance_requirement": None}
        self.passes(3)
        self.assertEqual(self.venue.posts, [])

    def test_restart_reconciles_before_opening(self):
        self.venue.faults = [None, None, "429"]
        self.passes(1)
        self.bot = self.start()
        calls = []
        reconcile, submit = self.bot.reconcile, self.bot.ex.submit
        self.bot.reconcile = lambda p: calls.append("reconcile") or reconcile(p)
        self.bot.ex.submit = lambda b: calls.append("send") or submit(b)
        self.passes(1)
        self.assertGreater(calls.count("send"), 3)
        for i, c in enumerate(calls):  # the pass's own check first, then one before each order
            if c == "send":
                self.assertEqual(calls[i - 1], "reconcile")

    def test_restart_with_a_foreign_position_opens_nothing(self):
        self.venue.faults = [None, None, "429"]
        self.passes(1)
        self.venue.pos["SOL" + P] = (B.dec("-10"), B.dec("100"))
        n = len(self.venue.orders)
        self.bot = self.start()
        self.passes(3)
        self.assertEqual(self.bot.st["halt"]["kind"], "reconciliation")
        self.assertEqual(self.opens(n), [])


class Execution(Case):
    """Depth, the limit on top-ups, and closes that nothing about opening can hold back."""
    BTC = "BTC" + P

    def sent(self, symbol, effect="open"):
        return [b for b in self.venue.posts if b["symbol"] == symbol and b["position_effect"] == effect]

    def test_depth_within_ten_basis_points(self):
        from trader.strategy import depth_within
        asks = [(100.05, 10.0), (100.25, 100.0)]
        q = depth_within(asks, 100.0)
        self.assertAlmostEqual((10 * 100.05 + (q - 10) * 100.25) / q, 100.1)
        bids = [(99.95, 10.0), (99.75, 100.0)]
        self.assertAlmostEqual(depth_within(bids, 100.0), q)
        self.assertEqual(depth_within([(100.2, 5.0)], 100.0), 0.0)
        self.assertEqual(depth_within([(100.01, 5.0)], 100.0), 5.0)  # no more than what is shown

    def test_thin_book_shrinks_the_order_and_three_top_ups_end_it(self):
        self.market.depth["BTC"] = 1000.0
        self.passes(3)
        first = self.sent(self.BTC)[0]
        self.assertLess(float(first["qty"]) * 50000, 1500)
        self.assertTrue(self.said("the book of BTC takes"))
        self.passes(20)
        self.assertEqual(len(self.sent(self.BTC)), 4)  # the order and three top-ups
        self.assertTrue(self.said("3 top-ups used"))
        self.market.depth.clear()
        self.passes(5)
        self.assertEqual(len(self.sent(self.BTC)), 4)
        self.clock.t += 4 * 3600  # a new decision starts a new count
        self.passes(3)
        self.assertGreater(len(self.sent(self.BTC)), 4)

    def test_book_too_thin_or_missing_is_skipped(self):
        for depth in (100.0, None):
            self.market.depth["BTC"] = depth
            self.passes(3)
            self.assertEqual(self.sent(self.BTC), [])
        self.assertTrue(self.said("no fresh order book for BTC"))
        self.assertTrue(self.sent("ETH" + P))

    def test_restart_does_not_reset_the_count(self):
        self.market.depth["BTC"] = 1000.0
        self.bot.run_once()  # crashes would lose state.json's newest copy, not the journal
        self.bot.allowance = lambda: 30.0
        for _ in range(8):
            self.bot = self.start()
            self.passes(1)
        self.assertEqual(len(self.sent(self.BTC)), 4)

    def test_no_top_up_once_the_goal_has_changed(self):
        self.venue.faults = ["partial"]
        self.passes(1)
        s = self.venue.posts[0]["symbol"]
        n = len(self.sent(s))
        self.bot.st["goal"][s] *= 0.9
        self.passes(5)
        self.assertEqual(len(self.sent(s)), n)
        self.assertTrue(self.said("its goal has changed"))

    def test_full_slices_are_not_top_ups(self):
        self.passes(3)
        self.assertGreater(len(self.sent(self.BTC)), 4)
        self.assertFalse(any(it["top_up"] for it in self.store.intents.values()))

    def test_closes_ignore_every_opening_limit(self):
        self.passes(3)
        self.assertTrue(self.venue.pos)
        self.store.intent({"symbol": self.BTC, "position_effect": "open"}, self.clock())  # an opening order in doubt
        self.bot.allowance = lambda: 0.0
        self.bot.refused = 9
        self.market.depth = {c: None for c in COINS}
        self.market.margin_tiers = {}
        self.venue.domain = {"domain_equity": None}
        self.bot.st["locked"] = True
        self.passes(1)
        self.assertEqual(self.venue.pos, {})

    def test_closes_go_out_while_orders_cannot_be_looked_up(self):
        self.passes(3)
        self.store.intent({"symbol": self.BTC, "position_effect": "open"}, self.clock())

        def down(cid):
            raise ApiDown("orders")

        self.bot.ex.find = down
        self.bot.st["locked"] = True
        self.passes(1)
        self.assertEqual(self.venue.pos, {})
        self.assertIsNone(self.bot.st["halt"])

    def test_close_in_doubt_is_not_sent_twice(self):
        self.passes(3)
        self.store.intent({"symbol": self.BTC, "position_effect": "close"}, self.clock())
        self.assertIsNone(self.bot.close(self.BTC, B.dec("1"), B.dec("0.01")))
        self.assertEqual(self.sent(self.BTC, "close"), [])


class Domains(Case):
    def test_tighter_domain_equity_limits_the_book(self):
        from trader.strategy import liq_distance
        self.venue.domain = {"domain_equity": "50000"}
        self.passes(5)
        self.assertGreater(len(self.venue.orders), 3)
        self.assertGreaterEqual(liq_distance(50000, float(self.venue.gross()), float(self.venue.margin())), 0.199)

    def test_tighter_domain_margin_limits_the_book(self):
        real = self.venue.handle

        def handle(method, path, body):
            self.venue.domain = {"maintenance_requirement": str(self.venue.gross() * B.dec("0.25"))}
            return real(method, path, body)

        self.venue.handle = handle
        self.passes(5)
        self.assertGreater(len(self.venue.orders), 3)
        self.assertLess(self.gross(), 2.6)

    def test_buying_power_caps_an_order(self):
        self.venue.domain = {"buying_power": "7000"}
        self.passes(1)
        self.assertTrue(self.venue.posts)
        for b in self.venue.posts:
            self.assertLessEqual(float(b["qty"]) * float(self.venue.prices[b["symbol"]]), 7000.01)

    def test_unified_ledger_needs_the_operators_word(self):
        self.venue.reply = {"domains": []}
        self.passes(3)
        self.assertEqual(self.venue.posts, [])
        self.assertTrue(self.said("UNIFIED_LEDGER"))
        self.bot = self.start(unified=True)
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def test_tiers_expire_and_a_failed_refresh_stops_opening(self):
        from trader.market import Market
        real = Market(COINS, clock=self.clock)
        answer = {"universe": [{"name": c, "maxLeverage": 10, "marginTableId": 1} for c in COINS], "marginTables": []}
        real._hl = lambda *a: answer
        self.assertEqual(len(real.tiers()), 3)

        def down(*a):
            raise NetError("down")

        real._hl = down
        self.clock.t += 800
        self.assertEqual(len(real.tiers()), 3)
        self.clock.t += 200
        self.assertEqual(real.tiers(), {})
        self.market.tiers = real.tiers
        self.passes(3)
        self.assertEqual(self.venue.posts, [])
        real._hl = lambda *a: answer
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def test_order_book_answers_are_checked(self):
        from trader.market import Market
        m = Market(["BTC"], clock=self.clock)
        level = lambda p: {"px": str(p), "sz": "2"}
        good = {"coin": "BTC", "time": self.clock() * 1000, "levels": [[level(99), level(98)], [level(101), level(102)]]}
        m._hl = lambda *a: good
        self.assertEqual(m.book("BTC"), ([(99.0, 2.0), (98.0, 2.0)], [(101.0, 2.0), (102.0, 2.0)]))
        for bad in ({"time": good["time"] - 60000}, {"levels": [[level(103)], [level(101)]]}, {"levels": [[], []]}, {"coin": "ETH"}):
            m._hl = lambda *a, bad=bad: dict(good, **bad)
            self.assertIsNone(m.book("BTC"))


class Trial(Case):
    AGENT = {"handle": "fixture", "id": None}

    def begin(self, trial=True):
        self.bot = self.start(trial=trial, trial_required=True, agent=self.AGENT)

    def ids_sent(self):
        return {b["client_order_id"] for b in self.venue.posts}

    def assert_closed_for_good(self):
        """Failed, one opening order id ever used, and no kind of restart opens anything."""
        self.assertEqual(self.store.trial["state"], "failed")
        opens = lambda: [b["client_order_id"] for b in self.venue.posts if b["position_effect"] == "open"]
        n, sent = len(self.venue.posts), len(opens())
        for trial in (False, True):
            self.begin(trial)
            self.passes(3)
            self.assertEqual(len(self.venue.posts), n)
            self.assertEqual(self.bot.st["halt"]["kind"], "trial")
        for trial in (False, True):  # the journal alone must hold the verdict; an orphan position may be closed
            self.store.close()
            os.remove(self.store.state_path)
            self.begin(trial)
            self.passes(3)
            self.assertEqual(self.bot.st["halt"]["kind"], "trial")
        self.assertEqual(len(opens()), sent)
        self.assertEqual(len(set(opens())), 1)

    def test_pass_then_build(self):
        self.begin()
        self.passes(6)
        self.assertEqual(len(self.venue.posts), 1)
        self.assertAlmostEqual(self.gross(), 0.01, delta=0.001)
        self.assertTrue(self.said("signature verified"))
        self.assertEqual(self.store.trial["state"], "passed")
        self.begin()  # --trial again: nothing more
        self.passes(3)
        self.assertEqual(len(self.venue.posts), 1)
        self.begin(trial=False)
        self.passes(3)
        self.assertGreater(self.gross(), 2.7)

    def test_nothing_opens_without_a_trial(self):
        self.begin(trial=False)
        self.passes(5)
        self.assertEqual(self.venue.posts, [])
        self.assertTrue(self.said("no trial order has passed"))

    def test_pending_is_on_disk_before_the_order_leaves(self):
        seen = []

        def look():
            with open(self.store.path) as f:
                last = json.loads(f.readlines()[-1])
            seen.append((last["e"], last["id"], "trial" in last))

        self.venue.on_post = look
        self.begin()
        self.passes(1)
        self.assertEqual(seen[0], ("intent", "mf1.abcdef12.1", True))

    def test_refused_limited_or_partial_fails_closed(self):
        for fault in ("refuse", "429", "partial"):
            with self.subTest(fault):
                self.setUp()
                self.venue.faults = [fault]
                self.begin()
                self.passes(3)
                self.assertEqual(len(self.venue.posts), 1)
                self.assert_closed_for_good()

    def test_lost_answer_is_looked_up_not_sent_anew(self):
        for fault in ("drop", "500"):
            with self.subTest(fault):
                self.setUp()
                self.venue.faults = [fault]
                self.begin()
                self.passes(3)
                self.assertEqual(self.store.trial["state"], "passed")
                self.assertEqual(len(self.venue.orders), 1)
                self.assertEqual(len(self.ids_sent()), 1)

    def test_unknown_outcome_across_a_restart(self):
        def down(cid):
            raise ApiDown("orders")

        self.venue.faults = ["drop"]
        self.begin()
        self.bot.ex.find = down
        submit = self.bot.ex.submit
        self.bot.ex.submit = lambda b: submit(b) if not self.venue.posts else ("unknown", "still down")
        self.passes(1)
        self.assertEqual(self.store.trial["state"], "pending")
        for trial in (True, False):  # restarted while the lookup still fails: waits
            self.begin(trial)
            self.bot.ex.find = down
            self.passes(2)
            self.assertEqual((len(self.venue.posts), self.store.trial["state"]), (1, "pending"))
        self.begin()
        self.passes(2)
        self.assertEqual(self.store.trial["state"], "passed")
        self.assertEqual(len(self.venue.orders), 1)
        self.assertEqual(len(self.ids_sent()), 1)

    def test_request_that_never_arrived(self):
        self.venue.faults = ["500-lost"] * 5
        self.begin()
        self.passes(6)
        self.assertEqual(self.venue.orders, [])
        self.assertIn("lost", self.store.trial["why"])
        self.assert_closed_for_good()

    def test_bad_receipts_and_figures(self):
        def without(key):
            return lambda r: {k: v for k, v in r.items() if k != key}

        v = lambda **kw: [setattr(self.venue, k, x) for k, x in kw.items()]
        cases = {
            "other order": lambda: v(receipt_edit=lambda r: dict(r, order_id="o999")),
            "other agent": lambda: v(receipt_edit=lambda r: dict(r, agent_id="someone")),
            "other body": lambda: v(receipt_edit=lambda r: dict(r, body_hash="1" * 64)),
            "text for a number": lambda: v(receipt_edit=lambda r: dict(r, seq=str(r["seq"]))),
            "other sequence": lambda: v(receipt_edit=lambda r: dict(r, seq=r["seq"] + 1)),
            "bad time": lambda: v(receipt_edit=lambda r: dict(r, server_time="yesterday")),
            "old time": lambda: v(receipt_edit=lambda r: dict(r, server_time="2026-12-29T00:00:00.000000Z")),
            "unknown key": lambda: v(receipt_edit=lambda r: dict(r, key_id="receipt-other")),
            "changed after signing": lambda: v(receipt_break=lambda r: dict(r, commitment="f" * 64)),
            "signature not base64": lambda: v(receipt_break=lambda r: dict(r, signature="*")),
            "no signature": lambda: v(receipt_break=without("signature")),
            "null receipt": lambda: v(receipt_break=lambda r: None),
            "list receipt": lambda: v(receipt_break=lambda r: [1]),
            "fee": lambda: v(fee=B.dec("0.002")),
            "margin": lambda: v(mm=B.dec("0.2")),
            "unusable fee field": lambda: v(order_reply={"fees": "n/a"}),
        }
        for name, do in cases.items():
            with self.subTest(name):
                self.setUp()
                do()
                self.begin()
                self.passes(2)
                self.assertEqual(len(self.venue.orders), 1)
                self.assert_closed_for_good()

    def test_unreadable_account_waits_instead_of_judging(self):
        self.begin()
        self.bot.ex.keys = lambda: (_ for _ in ()).throw(ApiDown("keys"))
        self.passes(2)
        self.assertEqual(self.store.trial["state"], "pending")
        self.venue.domain = {"domain_equity": None}
        self.begin()
        self.passes(2)
        self.assertEqual(self.store.trial["state"], "pending")
        self.venue.domain = {}
        self.passes(1)
        self.assertEqual(self.store.trial["state"], "passed")
        self.assertEqual(len(self.venue.orders), 1)

    def test_adopt_allows_another_trial_but_no_build(self):
        self.venue.faults = ["refuse"]
        self.begin()
        self.passes(2)
        self.begin(trial=False)
        self.bot.adopt()
        self.passes(3)
        self.assertEqual(len(self.venue.posts), 1)
        self.clock.t += 600
        self.begin()
        self.passes(2)
        self.assertEqual((len(self.venue.orders), self.store.trial["state"]), (1, "passed"))

    def test_only_the_expected_paper_agent(self):
        good = self.venue.me["agent"]
        cases = {"handle": dict(good, handle="other"), "retired": dict(good, status="retired"), "old": dict(good, created_at="2026-12-01T00:00:00Z")}
        for name, agent in cases.items():
            with self.subTest(name):
                self.venue.me = {"kind": "agent", "agent": agent}
                self.begin()
                self.assertRaises(Fatal, self.bot.run_once)
        self.venue.me = {"kind": "owner", "owner": {}}
        self.begin()
        self.assertRaises(Fatal, self.bot.run_once)
        self.venue.me = {"kind": "agent", "agent": good}
        for reply in ({"starting_cash": "2500"}, {"currency": "EUR"}, {"agent_id": "other"}):
            with self.subTest(reply):
                self.venue.reply = reply
                self.begin()
                self.assertRaises(Fatal, self.bot.run_once)
        self.venue.reply = {}
        self.AGENT = {"handle": "fixture", "id": "id-in-another-receipt"}
        self.begin()
        self.assertRaises(Fatal, self.bot.run_once)
        self.assertEqual(self.venue.posts, [])


class Program(Case):
    def test_other_venues_and_unnamed_agents_are_refused(self):
        base = dict(os.environ, CT_API_KEY=KEY, RACE_COMMIT8="abcdef12", STATE_DIR=self.dir.name)
        base.pop("PREDICTED_AGENT", None)
        code = "import sys, trader.__main__ as m\nm.BIND = sys.argv[1]\nsys.exit(m.main([]))"
        bind = os.path.join(self.dir.name, "bind.json")
        with open(bind, "w") as f:
            json.dump({"handle": "fixture", "order": {}, "receipt": {"agent_id": "a"}}, f)
        for env, path, text in ((dict(PREDICTED_API_URL=self.venue.url), bind, "official paper venue"),
                                (dict(PREDICTED_API_URL="https://api.predicted.gg.example.com"), bind, "official paper venue"),
                                ({}, "no-such-file", "name the paper agent"), (dict(PREDICTED_AGENT="other"), bind, "different agents")):
            r = subprocess.run([sys.executable, "-c", code, path], cwd=ROOT, env=dict(base, **env), capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn(text, r.stderr)

    def test_missing_key(self):
        env = {k: v for k, v in os.environ.items() if k not in ("CT_API_KEY", "RACE_COMMIT8")}
        r = subprocess.run([sys.executable, "-m", "trader"], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CT_API_KEY", r.stderr)

    def test_sigterm_saves_and_no_file_or_output_holds_the_key(self):
        self.store.close()
        env = dict(os.environ, CT_API_KEY=KEY, RACE_COMMIT8="abcdef12", PREDICTED_API_URL=self.venue.url, STATE_DIR=self.dir.name, PREDICTED_AGENT="fixture")
        code = ("import sys, trader.__main__ as m, tests.test_bot as t, tests.venue as v\n"
                "class F:\n"
                "    def __init__(s, coins): s.coins = coins\n"
                "    def mids(s): return {'BTC': 50000.0}\n"
                "    def history(s): return {}\n"
                "m.Market, m.BIND = F, 'no-such-file'\nm.OFFICIAL = (%r,)\nsys.exit(m.main(['--live']))" % self.venue.url)
        for key, want in ((KEY, 0), ("wrong-secret-value", 3)):
            env["CT_API_KEY"] = key
            p = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            if want == 0:
                time.sleep(1.2)
                p.terminate()
            out = p.communicate(timeout=20)[0]
            self.assertEqual(p.returncode, want, out)
            self.assertNotIn(key, out)
            for name in os.listdir(self.dir.name):
                with open(os.path.join(self.dir.name, name)) as f:
                    self.assertNotIn(key, f.read())
        with open(os.path.join(self.dir.name, "state.json")) as f:
            self.assertEqual(json.load(f)["peak"], 100000.0)
        self.assertNotIn(KEY, repr(Exchange(self.venue.url, KEY)))


if __name__ == "__main__":
    unittest.main()
