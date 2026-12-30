"""The trading loop: read and reconcile, check risk, decide on schedule, move towards the goal."""
import math
import time
from decimal import ROUND_DOWN, Decimal

from . import strategy as S
from .exchange import FINAL, ApiDown
from .net import NetError
from .scoring import DAY, split_edges
from .store import TAG

RACE_OPEN = 1798494840   # 2026-12-28T21:54:00Z
RACE_END = 1799099640    # 2027-01-04T21:54:00Z
SUFFIX = "-PERP.HYPERLIQUID"
CYCLE = 30               # seconds between passes
STALE_HALT = 15 * 60     # no market data for this long: no opening orders
STALE_FLATTEN = 2 * 3600  # ... for this long: close everything
API_HALT = 10 * 60       # venue unreachable for this long: halted until it has been fine for a while
RECOVERY = 3             # good passes in a row that end an automatic halt
BURST, PER_MIN, KEEP = 30, 3, 4   # order allowance; KEEP is never spent on opening
LOST_AFTER = 60          # an order the venue still does not know after this was never accepted
COIN_COOLDOWN = 12 * 3600


def dec(x):
    return Decimal(str(x))


class Bot:
    def __init__(self, exchange, market, store, settings, log, live, clock=time.time, sleep=time.sleep,
                 race=(RACE_OPEN, RACE_END)):
        self.ex, self.market, self.store, self.cfg, self.log, self.live = exchange, market, store, settings, log, live
        self.clock, self.sleep, self.race = clock, sleep, race
        self.edges = split_edges(*race)
        self.lens = [(b - a) / DAY for a, b in zip(self.edges, self.edges[1:])]
        self.instruments, self.mid, self.mid_at, self.sent_at = {}, {}, None, {}
        self.began = clock()
        self.quiet_until, self.rest = 0.0, {}
        self.api_bad_since, self.good, self.refused = None, 0, 0
        self.refused_at, self.marks_old_since = None, None
        self.unresolved = False
        self.stopping = False
        self.st = store.load() or {
            "goal": {}, "decided": None, "split": None, "done": [], "day_open": None, "peak": None, "last_equity": None,
            "need0": None, "target": None, "locked": False, "dead": False, "halt": None, "cooldown": {},
            "ledger": {"cursor": 0, "qty": {}, "orders": {}, "fills": 0, "fees": "0"}, "finished": False}

    # ---- halts ----

    def halt(self, kind, detail, latched, flatten=False):
        h = self.st["halt"]
        if h and h["latched"] and not latched:
            return
        if not h or h["kind"] != kind or flatten and not h["flatten"]:
            self.log("HALT %s: %s. No new positions%s%s." % (
                kind, detail, "; closing what is open" if flatten else "; open positions stay under the loss limits",
                "; needs --adopt to resume" if latched else "; resumes by itself after %d good passes" % RECOVERY))
            self.st["halt"] = {"kind": kind, "detail": detail, "since": self.clock(), "latched": latched, "flatten": flatten}
        self.good = 0

    def recover(self):
        h = self.st["halt"]
        if h and not h["latched"]:
            self.good += 1
            if self.good >= RECOVERY:
                self.log("halt %s is over" % h["kind"])
                self.st["halt"] = None

    # ---- orders ----

    def allowance(self):
        """Orders the venue should still take now, from the journal's own send times."""
        now, tokens, last = self.clock(), float(BURST), None
        for it in list(self.store.intents.values())[-120:]:
            if last is not None:
                tokens = min(BURST, tokens + max(0, it["t"] - last) * PER_MIN / 60)
            tokens, last = max(0.0, tokens - 1), it["t"]
        return tokens if last is None else min(BURST, tokens + max(0, now - last) * PER_MIN / 60)

    def place(self, symbol, side, qty, close):
        """Send one market order; the intent is on disk before the first byte leaves."""
        if not symbol.endswith(SUFFIX):
            raise ValueError("not a crypto perpetual: " + symbol)
        body = {"symbol": symbol, "asset_class": "crypto", "side": side, "qty": format(qty, "f"),
                "type": "market", "time_in_force": "gtc", "position_effect": "close" if close else "open"}
        if not self.live:
            self.log("DRY RUN would send %s %s %s (%s)" % (side, body["qty"], symbol, body["position_effect"]))
            return None
        it = self.store.intent(body, self.clock())
        return self.deliver(it)

    def deliver(self, it):
        cid = it["id"]
        doubt = False  # an earlier try may have been accepted
        for attempt in range(5):
            self.sent_at[cid] = self.clock()
            kind, info = self.ex.submit(it["body"])  # same id and same body every time
            if kind == "accepted":
                return self.settle(cid, info)
            if kind == "limited":
                self.quiet_until = self.clock() + info
                if doubt:
                    break
                self.store.outcome(cid, "refused", reason="rate_limited")
                self.log("%s rate limited, waiting %.0fs" % (cid, info))
                return None
            if kind == "refused" and doubt and info != "idempotency_conflict":
                break
            if kind == "refused":
                self.store.outcome(cid, "refused", reason=info)
                self.log("%s refused: %s" % (cid, info))
                if info == "idempotency_conflict":
                    self.halt("orders", "the venue holds a different order under " + cid, latched=True, flatten=True)
                self.refused += 1
                self.rest[it["body"]["symbol"]] = self.clock() + 300
                return None
            doubt = True
            self.log("%s outcome unknown (%s), asking the venue" % (cid, info))
            self.sleep(min(8, 2 ** attempt))
            try:
                found = self.ex.find(cid)
            except ApiDown:
                continue
            if found:
                return self.settle(cid, found)
        self.unresolved = True
        self.log("%s still unknown; nothing new goes out until it is settled" % cid)
        return None

    def settle(self, cid, order):
        """Follow an accepted order to its end."""
        want = self.store.intents[cid]["body"]
        if any(order.get(k) != want[k] for k in ("client_order_id", "symbol", "side")):
            self.halt("orders", "the venue's copy of %s differs from the journal" % cid, latched=True, flatten=True)
        self.store.outcome(cid, order["status"], order)
        for _ in range(12):
            if order["status"] in FINAL:
                break
            self.sleep(0.5)
            try:
                order = self.ex.order(order["id"])
            except ApiDown:
                pass
        else:
            self.ex_cancel(order["id"])
            self.unresolved = True  # it may still fill until the cancel takes effect
            return order
        self.store.outcome(cid, order["status"], order)
        self.refused = self.refused + 1 if order["status"] == "rejected" else 0
        b = self.store.intents[cid]["body"]
        self.log("%s %s %s %s: %s, filled %s at %s, fees %s%s" % (
            cid, b["side"], b["qty"], b["symbol"], order["status"], order["filled_qty"], order.get("avg_fill_price", "-"),
            order.get("fees", "-"), " (%s)" % order["reason"] if order.get("reason") else ""))
        if order["status"] != "filled":
            self.rest[b["symbol"]] = self.clock() + 61  # the volume cap counts by the minute
        return order

    def ex_cancel(self, order_id):
        try:
            self.ex.cancel(order_id)
        except ApiDown:
            pass

    def resolve(self):
        """Settle every journalled order whose end is not known. Never sends anything."""
        self.unresolved = False
        for it in list(self.store.intents.values()):
            if it["status"] in FINAL or it["status"] in ("refused", "lost"):
                continue
            found = self.ex.find(it["id"])
            if found:
                self.settle(it["id"], found)
                self.unresolved |= it["status"] not in FINAL
            elif self.clock() - max(it["t"], self.sent_at.get(it["id"], self.began)) > LOST_AFTER:
                self.store.outcome(it["id"], "lost", reason="never reached the venue")
                self.log("%s never reached the venue; its number is not used again" % it["id"])
            else:
                self.unresolved = True

    # ---- reconciliation ----

    def reconcile(self, positions):
        """Match every fill to a journalled order and the fills to the positions. None or what is wrong."""
        led = self.st["ledger"]
        touched = set()
        for f in self.ex.fills(led["cursor"]):
            if f["seq"] <= led["cursor"]:
                continue
            if f.get("liquidation"):
                return "liquidation fill " + f["id"]
            it = self.store.by_order.get(f["order_id"])
            if not it:
                return "fill %s belongs to order %s, which this bot did not send" % (f["id"], f["order_id"])
            if f["symbol"] != it["body"]["symbol"] or f["side"] != it["body"]["side"] or f["asset_class"] != "crypto":
                return "fill %s does not match order %s" % (f["id"], it["id"])
            q = dec(f["qty"])
            have = dec(led["qty"].get(f["symbol"], "0")) + (q if f["side"] == "buy" else -q)
            led["qty"][f["symbol"]] = str(have)
            led["orders"][it["id"]] = str(dec(led["orders"].get(it["id"], "0")) + q)
            led["fees"] = str(dec(led["fees"]) + dec(f["fees"]))
            led["fills"] += 1
            led["cursor"] = f["seq"]
            touched.add(it["id"])
        for it in self.store.intents.values():
            if it["status"] in FINAL and dec(it["filled"]) != dec(led["orders"].get(it["id"], "0")):
                return "order %s says %s filled, its fills add up to %s" % (it["id"], it["filled"], led["orders"].get(it["id"], "0"))
        real = {p["symbol"]: dec(p["qty"]) for p in positions}
        for s in set(real) | set(led["qty"]):
            a, b = real.get(s, Decimal(0)), dec(led["qty"].get(s, "0"))
            if abs(a - b) > max(Decimal("1e-9"), abs(a) * Decimal("1e-6")):
                return "%s position is %s at the venue, %s by the fills" % (s, a, b)
        return None

    def adopt(self):
        """Operator's reset: rebuild the journal and ledger from the venue and lift a latched halt."""
        for o in self.ex.orders():
            if TAG.match(o["client_order_id"]):
                if o["client_order_id"] not in self.store.intents:
                    self.store.adopt(o)
                self.store.outcome(o["client_order_id"], o["status"], o)
        self.st["ledger"] = {"cursor": 0, "qty": {}, "orders": {}, "fills": 0, "fees": "0"}
        self.st["halt"] = None
        wrong = self.reconcile(self.ex.positions())
        self.log("adopted the venue's history: %s" % (wrong or "%d fills match" % self.st["ledger"]["fills"]))

    # ---- one pass ----

    def split_now(self, now):
        return max(0, min(len(self.lens) - 1, sum(1 for e in self.edges[1:-1] if e <= now)))

    def track(self, equity, now):
        st, k = self.st, self.split_now(now)
        if st["split"] is None:
            st.update(split=k, done=[0.0] * k, day_open=equity, peak=equity)
        while st["split"] < k:
            st["done"].append(equity / st["day_open"] - 1)
            self.log("day closed at %+.2f%%" % (100 * st["done"][-1]))
            st.update(split=st["split"] + 1, day_open=equity, locked=False)
        st["peak"], st["last_equity"] = max(st["peak"], equity), equity

    def clock_args(self, now, equity):
        k = self.st["split"]
        return self.st["done"], equity / self.st["day_open"] - 1, max(0.0, self.edges[k + 1] - now) / DAY, self.lens[k + 1:]

    def limits(self, now, equity):
        """Loss limits for the target; the starting need is fixed once, and again if the target changes."""
        st = self.st
        if st["need0"] is None or st["target"] != self.cfg["target"]:
            st["need0"] = max(1e-4, min(0.1, S.needed_per_day(self.cfg["target"], *self.clock_args(now, equity))))
            st["target"] = self.cfg["target"]
            self.log("target %.1f needs %.2f%% a day from here; limits %s" % (st["target"], 100 * st["need0"], S.limits(st["target"], st["need0"])))
        return S.limits(st["target"], st["need0"])

    def refresh_mids(self, now):
        try:
            self.mid = self.market.mids()
            if "BTC" in self.mid:
                self.mid_at = now
        except (NetError, KeyError, ValueError):
            pass
        age = now - (self.mid_at if self.mid_at is not None else self.began)
        if age > STALE_HALT:
            self.halt("market data", "no prices for %d minutes" % (age // 60), latched=False, flatten=age > STALE_FLATTEN)
        return self.mid_at == now

    def run_once(self):
        """One pass. Returns False when there is nothing left to do."""
        now = self.clock()
        fresh = self.refresh_mids(now)
        try:
            alive = self.step(now, fresh)
        except (ApiDown, ArithmeticError, KeyError, TypeError, ValueError) as e:
            if not isinstance(e, ApiDown):  # an answer that is not what the contract says
                e = "unexpected answer (%s)" % type(e).__name__
            self.api_bad_since = self.api_bad_since or now
            self.good = 0
            self.log("venue unavailable: %s" % e)
            if now - self.api_bad_since > API_HALT:
                self.halt("venue", "no usable answers for %d minutes" % ((now - self.api_bad_since) // 60), latched=False)
            alive = True
        else:
            self.api_bad_since = None
        self.store.save(self.st)
        return alive

    def step(self, now, fresh):
        st = self.st
        if self.live:
            self.resolve()
        account, positions = self.ex.account(), self.ex.positions()
        if self.live:
            wrong = None
            for _ in range(3):  # a fill can land between two reads
                wrong = self.reconcile(positions)
                if not wrong:
                    break
                self.sleep(1)
                positions = self.ex.positions()
            if wrong:
                self.halt("reconciliation", wrong, latched=True, flatten=True)
        equity, unmarked = self.equity(account, positions)
        last = st["last_equity"]
        if last and abs(equity / last - 1) > 0.03:  # one odd reading must not move the peak or end the day
            self.sleep(1)
            account, positions = self.ex.account(), self.ex.positions()
            equity, unmarked = self.equity(account, positions)
        held = {p["symbol"]: p for p in positions if p["symbol"].endswith(SUFFIX) and dec(p["qty"])}
        if now >= self.race[1]:
            if held and not st["finished"]:
                self.log("the window is over: closing what is open")
            self.flatten(held)
            st["finished"] = not held
            return bool(held) and self.live
        self.track(equity, now)
        lim = self.limits(now, equity)
        value = {s: float(p["qty"]) * self.price(s, p) for s, p in held.items()}
        gross = sum(map(abs, value.values()))
        maintenance = float(account.get("maintenance_requirement") or 0) or S.MAINTENANCE * gross
        marks_old = "marked_at" in account and now - parse_time(account["marked_at"]) > 300
        if marks_old or unmarked:
            fresh = False
            self.marks_old_since = self.marks_old_since or now
            if now - self.marks_old_since > STALE_HALT:
                self.halt("venue marks", "position prices at the venue have stopped moving", latched=False)
        else:
            self.marks_old_since = None
        if fresh and not self.unresolved:
            self.recover()

        if equity <= st["peak"] * (1 - lim["drawdown"]) and not st["dead"]:
            st["dead"] = True
            self.log("drawdown limit %.1f%% hit: flat for the rest of the window" % (100 * lim["drawdown"]))
        day = equity / st["day_open"] - 1
        if not st["locked"] and day <= -lim["day_loss"]:
            st["locked"] = True
            self.log("daily loss limit hit (%+.2f%%): flat until 00:00 UTC" % (100 * day))
        if not st["locked"] and day >= lim["day_lock"]:
            st["locked"] = True
            self.log("daily gain kept (%+.2f%%): flat until 00:00 UTC" % (100 * day))
        if st["dead"] or st["locked"] or st["halt"] and st["halt"]["flatten"]:
            st["goal"] = {}
            self.flatten(held)
            return True

        cooling = dict(st["cooldown"])
        for s, p in held.items():
            pnl = float(p["qty"]) * (self.price(s, p) - float(p["avg_cost"]))
            if pnl <= -lim["coin_loss"] * equity and st["goal"].get(s):
                self.log("%s has lost %.2f%% of equity: closing it, no re-entry for 12h" % (s, -100 * pnl / equity))
                st["goal"].pop(s)
                st["cooldown"][s] = now + COIN_COOLDOWN
                self.close(s, dec(p["qty"]), abs(dec(p["qty"])))
        if st["cooldown"] != cooling:  # those closes go first; the rest waits for a fresh look
            return True
        self.decide(now, equity, held, value, fresh)
        self.protect(equity, gross, maintenance, lim, held)
        self.execute(now, equity, held, fresh)
        return True

    def equity(self, account, positions):
        """Equity, with positions the venue has no mark for (it counts them at cost) put at public prices."""
        total, unmarked = float(account["equity"]), False
        for p in positions:
            if p.get("mark_price") is None and dec(p["qty"]):
                unmarked = True
                total += float(p["qty"]) * (self.price(p["symbol"], p) - float(p["avg_cost"]))
        return total, unmarked

    def price(self, symbol, position=None):
        if position and position.get("mark_price"):
            return float(position["mark_price"])
        return self.mid.get(symbol[:-len(SUFFIX)]) or float(position["avg_cost"] if position else 0)

    def protect(self, equity, gross, maintenance, lim, held):
        """Shrink every goal in proportion when liquidation comes nearer than the buffer."""
        if not gross:
            return
        k = S.buffer_scale(equity, gross, maintenance, lim["liq_buffer"])
        if k < 1:
            self.log("liquidation is %.1f%% away, buffer %.0f%%: cutting positions to %.0f%%" % (
                100 * S.liq_distance(equity, gross, maintenance), 100 * lim["liq_buffer"], 100 * k))
            for s, p in held.items():
                q, g = float(p["qty"]), self.st["goal"].get(s, 0.0)
                self.st["goal"][s] = math.copysign(min(abs(q) * k, abs(g)), q) if q * g > 0 else 0.0

    # ---- decisions ----

    def decide(self, now, equity, held, value, fresh):
        st, (hours, lookback) = self.st, self.cfg["param"]
        slot = int(now) // 3600 // hours
        if st["decided"] == slot or st["halt"] or not fresh:
            return
        bars = self.market.history()
        bars = {c: b for c, b in bars.items() if len(b) >= S.MIN_HISTORY and self.tradable(c)}
        if "BTC" not in bars or len(bars) < len(self.market.coins) // 2:
            self.log("only %d coins have current candles: no decision yet" % len(bars))
            return
        args = self.clock_args(now, equity)
        mult = S.risk_multiplier(st["target"], st["need0"], *args) if self.cfg["adaptive"] else 1.0
        gross = S.effective_gross(self.cfg["gross"], mult)
        ranked = sorted(bars, key=lambda c: -sum(b[5] for b in bars[c][-168:]))[:S.TOP_N]
        sig, vol = {}, {}
        for c in ranked:
            if st["cooldown"].get(c + SUFFIX, 0) > now:
                continue
            t, _, h, l, close, _ = map(list, zip(*bars[c]))
            sig[c] = S.signal_series(self.cfg["strategy"], (hours, lookback), t, close, h, l)[-1]
            vol[c] = S.daily_vol(close)[-1]
        w = S.weights(sig, vol, gross, self.cfg["strategy"] == "equal")
        goal = {}
        for s in {c + SUFFIX for c in w} | set(value):
            target, current = w.get(s[:-len(SUFFIX)], 0.0), value.get(s, 0.0) / equity
            if S.worth_trading(target, current):
                if target:
                    goal[s] = target * equity / self.mid[s[:-len(SUFFIX)]]
            elif current:
                goal[s] = float(held[s]["qty"])
        st["goal"], st["decided"] = goal, slot
        self.log("decision %s %s: equity %.0f, day %+.2f%%, need %.2f%%/day (start %.2f%%), risk x%.2f, gross %.2f; signals %s; weights %s" % (
            self.cfg["strategy"], self.cfg["param"], equity, 100 * args[1], 100 * min(9.99, S.needed_per_day(st["target"], *args)),
            100 * st["need0"], mult, gross, {c: round(x, 2) for c, x in sig.items()}, {c: round(x, 2) for c, x in w.items()}))

    def tradable(self, coin):
        """Asked anew at every decision: contracts are halted and come back."""
        s = coin + SUFFIX
        try:
            i = self.ex.instrument(s)
        except ApiDown:
            i = self.instruments.get(s)
        if i:
            self.instruments[s] = i
        return bool(i and i["asset_class"] == "crypto" and i.get("instrument_type", "perp") == "perp"
                    and i["status"] == "active" and i["tradable"] and coin in self.mid)

    # ---- execution ----

    def flatten(self, held):
        for s, p in held.items():
            self.close(s, dec(p["qty"]), abs(dec(p["qty"])))

    def close(self, symbol, position, qty):
        if self.unresolved or self.clock() < self.quiet_until or self.live and self.allowance() < 1:
            return None
        return self.place(symbol, "sell" if position > 0 else "buy", qty, close=True)

    def execute(self, now, equity, held, fresh):
        """Move holdings towards the goal: reductions first, then slices of at most 24% of equity."""
        goal, opens = self.st["goal"], []
        for s in set(goal) | set(held):
            if s not in self.instruments:
                self.instruments[s] = self.ex.instrument(s)
        for s in sorted(set(goal) | set(held)):
            have = dec(held[s]["qty"]) if s in held else Decimal(0)
            want = dec(goal.get(s, 0.0))
            if not self.instruments[s]:
                self.instruments.pop(s)
                self.close(s, have, abs(have)) if have and not want else None
                continue
            step = dec(self.instruments[s]["qty_increment"])
            if have and (not want or want * have < 0):
                self.close(s, have, abs(have))
                if want:
                    opens.append((s, want, step))
            elif abs(want) < abs(have):
                cut = ((abs(have) - abs(want)) / step).to_integral_value(ROUND_DOWN) * step
                if float(cut) * self.price(s, held[s]) > 0.005 * equity:
                    self.close(s, have, cut)
            elif want:
                opens.append((s, want - have, step))
        if self.st["halt"] or not fresh or self.refused >= 5 and not self.cool_off(now):
            return
        # what is really held now decides the room that is left
        room = S.gross_cap() * equity - sum(abs(float(p["qty"])) * self.price(p["symbol"], p) for p in self.ex.positions()) if opens and self.live else math.inf
        for s, delta, step in opens:
            mid, left = self.mid.get(s[:-len(SUFFIX)]), abs(delta)
            if not mid:
                continue
            while not self.stopping:
                notional = min(float(left) * mid, S.limits(self.st["target"], self.st["need0"])["order"] * equity, room)
                qty = (dec(notional / mid) / step).to_integral_value(ROUND_DOWN) * step
                if float(qty) * mid < 0.005 * equity or qty < dec(self.instruments[s]["min_qty"]):
                    break
                if self.unresolved or self.st["halt"] or self.clock() < max(self.quiet_until, self.rest.get(s, 0)) or self.live and self.allowance() < KEEP + 1:
                    break
                order = self.place(s, "buy" if delta > 0 else "sell", qty, close=False)
                if not self.live:
                    left -= qty
                    continue
                if not order or order["status"] != "filled":
                    break
                left -= dec(order["filled_qty"])
                room -= float(order["filled_qty"]) * mid

    def cool_off(self, now):
        """After five refusals in a row, wait half an hour before opening again."""
        self.refused_at = self.refused_at or now
        if now - self.refused_at < 1800:
            return False
        self.refused, self.refused_at = 0, None
        return True

    # ---- the loop ----

    def run(self, wait):
        """`wait(seconds)` returns True when the process was asked to stop."""
        while True:
            try:
                if not self.run_once():
                    self.log("done")
                    return
            finally:
                self.store.save(self.st)
            if wait(CYCLE):
                self.log("asked to stop; state saved")
                return


def parse_time(text):
    from datetime import datetime
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
