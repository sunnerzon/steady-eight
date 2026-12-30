"""The trading loop: read and reconcile, check risk, decide on schedule, move towards the goal."""
import math
import time
from decimal import ROUND_DOWN, Decimal

from . import strategy as S
from .exchange import FINAL, ApiDown, Fatal
from .net import NetError
from .receipt import problem
from .scoring import DAY, split_edges
from .store import TAG

RACE_OPEN = 1798494840   # 2026-12-28T21:54:00Z
GENESIS = 1798309800     # 2026-12-26T18:30:00Z, agents must be created at or after this
RACE_END = 1799099640    # 2027-01-04T21:54:00Z
SUFFIX = "-PERP.HYPERLIQUID"
CYCLE = 30               # seconds between passes
STALE_HALT = 15 * 60     # no market data for this long: no opening orders
STALE_FLATTEN = 2 * 3600  # ... for this long: close everything
API_HALT = 10 * 60       # venue unreachable for this long: halted until it has been fine for a while
RECOVERY = 3             # good passes in a row that end an automatic halt
BURST, PER_MIN, KEEP = 30, 3, 4   # order allowance; KEEP is never spent on opening
ACCOUNT_AGE = 60         # ... and an account answer no older than this
TRIAL_SIZE = 0.01        # of equity, the one order of a --trial run
MARK_AGE = 120           # an opening order needs prices and marks no older than this
LOST_AFTER = 60          # an order the venue still does not know after this was never accepted
COIN_COOLDOWN = 12 * 3600


def dec(x):
    return Decimal(str(x))


class Bot:
    def __init__(self, exchange, market, store, settings, log, live, clock=time.time, sleep=time.sleep,
                 race=(RACE_OPEN, RACE_END), unified=False, trial=False, trial_required=True, agent=None):
        self.ex, self.market, self.store, self.cfg, self.log, self.live = exchange, market, store, settings, log, live
        self.clock, self.sleep, self.race = clock, sleep, race
        self.unified = unified   # the operator has checked that one account equity backs every position
        # opening for real takes a trial order on record that was checked and passed
        self.trial, self.trial_required = trial, trial_required or trial
        self.agent, self.agent_id = agent, None  # {"handle", "id"} this program may trade for
        self.edges = split_edges(*race)
        self.lens = [(b - a) / DAY for a, b in zip(self.edges, self.edges[1:])]
        self.instruments, self.mid, self.mid_at, self.sent_at = {}, {}, None, {}
        self.began = clock()
        self.quiet_until, self.rest = 0.0, {}
        self.api_bad_since, self.good, self.refused = None, 0, 0
        self.refused_at, self.marks_old_since, self.last_refusal = None, None, None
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

    def place(self, symbol, side, qty, close, note=None):
        """Send one market order; the intent is on disk before the first byte leaves."""
        if not symbol.endswith(SUFFIX):
            raise ValueError("not a crypto perpetual: " + symbol)
        body = {"symbol": symbol, "asset_class": "crypto", "side": side, "qty": format(qty, "f"),
                "type": "market", "time_in_force": "gtc", "position_effect": "close" if close else "open"}
        if not self.live:
            self.log("DRY RUN would send %s %s %s (%s)" % (side, body["qty"], symbol, body["position_effect"]))
            return None
        it = self.store.intent(body, self.clock(), note)
        return self.deliver(it)

    def deliver(self, it):
        cid = it["id"]
        doubt = False  # an earlier try may have been accepted
        for attempt in range(5):
            self.sent_at[cid] = self.clock()
            kind, info = self.ex.submit(it["body"])  # same id and same body every time
            if kind == "accepted":
                if self.store.trial and self.store.trial["id"] == cid and self.ex.receipt:
                    self.store.note_trial(receipt=self.ex.receipt)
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
        self.identify()
        for o in self.ex.orders():
            if TAG.match(o["client_order_id"]):
                if o["client_order_id"] not in self.store.intents:
                    self.store.adopt(o)
                self.store.outcome(o["client_order_id"], o["status"], o)
        self.st["ledger"] = {"cursor": 0, "qty": {}, "orders": {}, "fills": 0, "fees": "0"}
        self.st["halt"] = None
        if self.store.trial and self.store.trial["state"] == "failed":
            self.store.note_trial(state="cleared")
            self.log("the failed trial is cleared; opening still takes a new one that passes")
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
            self.identify()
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

    def identify(self):
        """Once per start, before anything else: the key must belong to the paper agent named beforehand."""
        if not self.agent or self.agent_id:
            return
        me, account = self.ex.me(), self.ex.account()
        a = me.get("agent") if me.get("kind") == "agent" and isinstance(me.get("agent"), dict) else {}
        wrong = [what for what, bad in (
            ("the key is not an agent's", not a.get("id")),
            ("it is another agent than expected", a.get("handle") != self.agent["handle"] or self.agent.get("id") not in (None, a.get("id"))),
            ("the agent is not active", a.get("status") != "active"),
            ("the agent is older than this contest allows", not a.get("created_at") or parse_time(a["created_at"]) < GENESIS),
            ("the account is another agent's", account.get("agent_id") != a.get("id")),
            ("it is not a 100,000 USD paper account", number(account.get("starting_cash")) != 100000 or account.get("currency") != "USD"),
        ) if bad]
        if wrong:
            raise Fatal("refusing to run: " + "; ".join(wrong))
        self.agent_id = a["id"]
        self.log("this is the expected paper agent")

    def step(self, now, fresh):
        st = self.st
        known = True
        if self.live:
            try:
                self.resolve()
            except ApiDown:  # no matching of fills and no opening, but losses are still cut
                known, self.unresolved = False, True
        account, positions = self.ex.account(), self.ex.positions()
        if self.live and known:
            wrong = None
            for _ in range(3):  # a fill can land between two reads
                wrong = self.reconcile(positions)
                if not wrong:
                    break
                self.sleep(1)
                self.resolve()
                positions = self.ex.positions()
            if wrong:
                self.halt("reconciliation", wrong, latched=True, flatten=True)
            else:
                self.check_trial()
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
        backing, required, _ = self.backing(account)
        cutting = self.protect(equity if backing is None else min(equity, backing), gross, max(maintenance, required or 0), lim, held)
        self.execute(now, equity, held, fresh, reduce_only=cutting)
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
        """Shrink every goal in proportion when liquidation comes nearer than the buffer; True if so."""
        if not gross:
            return False
        k = S.buffer_scale(equity, gross, maintenance, lim["liq_buffer"])
        if k < 1:
            self.log("liquidation is %.1f%% away, buffer %.0f%%: cutting positions to %.0f%%" % (
                100 * S.liq_distance(equity, gross, maintenance), 100 * lim["liq_buffer"], 100 * k))
            for s, p in held.items():
                q, g = float(p["qty"]), self.st["goal"].get(s, 0.0)
                self.st["goal"][s] = math.copysign(min(abs(q) * k, abs(g)), q) if q * g > 0 else 0.0
        return k < 1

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
        """Send a reduction. Limits on opening do not apply: only the venue's own Retry-After and an earlier
        close of the same coin whose outcome is unknown. It can never go past flat (position_effect close)."""
        if self.clock() < self.quiet_until or any(
                it["status"] not in FINAL and it["status"] not in ("refused", "lost") and it["body"]["symbol"] == symbol
                and it["body"]["position_effect"] == "close" for it in self.store.intents.values()):
            return None
        return self.place(symbol, "sell" if position > 0 else "buy", qty, close=True)

    def execute(self, now, equity, held, fresh, reduce_only=False):
        """Move holdings towards the goal: reductions, or else slices of at most 24% of equity.

        A pass that reduces anything opens nothing: the next one reads and reconciles the account first."""
        goal, opens = self.st["goal"], []
        for s in set(goal) | set(held):
            if s not in self.instruments:
                try:
                    self.instruments[s] = self.ex.instrument(s)
                except ApiDown:
                    self.instruments[s] = None
        for s in sorted(set(goal) | set(held)):
            have = dec(held[s]["qty"]) if s in held else Decimal(0)
            want = dec(goal.get(s, 0.0))
            if not self.instruments[s]:
                self.instruments.pop(s)
                if have:
                    reduce_only = True
                    if not want or want * have < 0:
                        self.close(s, have, abs(have))
                continue
            step = dec(self.instruments[s]["qty_increment"])
            if have and (not want or want * have < 0):
                self.close(s, have, abs(have))
                reduce_only = True
            elif abs(want) < abs(have):
                cut = ((abs(have) - abs(want)) / step).to_integral_value(ROUND_DOWN) * step
                if float(cut) * self.price(s, held[s]) > 0.005 * equity:
                    self.close(s, have, cut)
                    reduce_only = True
            elif want:
                opens.append((s, step))
        if reduce_only or self.st["halt"] or not fresh or self.refused >= 5 and not self.cool_off(now):
            return
        view, slot = None, self.st["decided"]
        if self.live and self.trial_required:
            state = self.store.trial and self.store.trial["state"]
            if self.trial and state not in (None, "cleared"):
                return self.no_open("the trial order has been sent (%s); this run opens nothing more" % state)
            if not self.trial and state != "passed":
                return self.no_open("no trial order has passed its checks (%s): run --live --trial first" % (state or "none sent"))
        for s, step in opens:
            coin = s[:-len(SUFFIX)]
            while not self.stopping:
                if self.unresolved or self.st["halt"] or self.clock() < max(self.quiet_until, self.rest.get(s, 0)) or self.live and self.allowance() < KEEP + 1:
                    break
                if self.live or not view:
                    view, why = self.margin_view()  # afresh, and reconciled, before every order
                    if not view:
                        return self.no_open(why)
                if self.clock() - self.mid_at > MARK_AGE:
                    return self.no_open("public prices are too old")
                if coin not in view["tiers"]:
                    self.no_open("the margin tiers of %s are unknown" % coin)
                    break
                have, mark = view["held"].get(coin, (Decimal(0), 0.0))
                want = dec(goal.get(s, 0.0))
                if not want or have * want < 0 or not self.mid.get(coin):
                    break
                history = [it for it in self.store.intents.values() if it.get("slot") == slot and it["body"]["symbol"] == s
                           and it.get("reason") != "rate_limited"]
                top_up = any(it["short"] or it["status"] != "filled" for it in history)
                if top_up and (sum(it["top_up"] for it in history) >= S.MAX_TOP_UPS or history[-1]["goal"] != goal[s]):
                    self.no_open("%s stays at %s until the next decision: %s" % (
                        coin, have, "its goal has changed" if history[-1]["goal"] != goal[s] else "%d top-ups used" % S.MAX_TOP_UPS))
                    goal[s] = float(have)
                    break
                book = self.market.book(coin)
                if not book:
                    self.no_open("no fresh order book for " + coin)
                    break
                middle = (book[0][0][0] + book[1][0][0]) / 2
                if abs(middle / self.mid[coin] - 1) > 0.03 or mark and abs(middle / mark - 1) > 0.03:
                    self.no_open("the order book of %s is far from its price" % coin)
                    break
                price = max(middle, mark)
                left = float(abs(want) - abs(have)) * price
                ask = min(left, S.limits(self.st["target"], self.st["need0"])["order"] * view["equity"])
                if self.trial:
                    ask = min(ask, TRIAL_SIZE * view["equity"])
                if ask < 0.005 * view["equity"]:
                    break
                room = S.open_room(view["equity"], view["book"], view["tiers"], view["factor"], coin, ask)
                room = min(room, view["power"])
                deep = S.depth_within(book[1] if want > 0 else book[0], middle)
                qty = (dec(min(room / price, deep)) / step).to_integral_value(ROUND_DOWN) * step
                short = deep < room / price
                if short:
                    self.no_open("the book of %s takes %s within %.0f bp, %.4g wanted" % (coin, qty, 1e4 * S.MAX_SLIP, room / price))
                if room < ask:  # settle for what fits; the next decision may ask again
                    self.no_open("only %.0f of %.0f USD of %s fits: %.1f%% to liquidation after it, %.0f%% required" % (
                        room, ask, coin, 100 * S.distance_after(view["equity"], view["book"], view["tiers"], view["factor"], coin, ask),
                        100 * (S.LIQ_BUFFER + S.LIQ_ROOM)))
                    fits = float(qty) * price >= 0.005 * view["equity"]
                    goal[s] = math.copysign(float(abs(have) + (qty if fits else 0)), want)
                    if not fits:
                        break
                if qty < dec(self.instruments[s]["min_qty"]) or float(qty) * price < 0.0025 * view["equity"]:
                    break
                order = self.place(s, "buy" if want > 0 else "sell", qty, close=False,
                                   note={"slot": slot, "goal": goal[s], "top_up": top_up, "short": short,
                                         **({"trial": {"coin": coin, "book": view["book"], "factor": view["factor"], "equity": view["equity"]}} if self.trial else {})})
                if self.trial:
                    return self.check_trial()
                if self.live:
                    if not order or order["status"] != "filled":
                        break
                else:  # a rehearsal has no fills to read back: carry them in the picture
                    view["held"][coin] = (have + qty.copy_sign(want), price)
                    view["book"][coin] = view["book"].get(coin, 0.0) + float(qty) * price
                    view["equity"] -= float(qty) * price * S.OPEN_COST

    def check_trial(self):
        """Judge the one trial order on record, also after a restart. Never sends another.

        Passing takes a full fill, a genuine receipt, and fee, margin and equity as forecast. What cannot
        be read yet leaves it pending, with nothing opened; anything wrong fails it for good."""
        t = self.store.trial
        if not t or t["state"] == "failed":
            if t:
                self.halt("trial", t.get("why", "failed"), latched=True)
            return
        if t["state"] != "pending":
            return
        it = self.store.intents[t["id"]]
        if it["status"] not in FINAL and it["status"] not in ("refused", "lost"):
            return  # outcome unknown: resolve() asks for this id on every pass
        if it["status"] != "filled":
            return self.judge(["order %s %s" % (it["status"], it.get("reason") or "")])
        try:
            order = self.ex.find(t["id"])
            if order and not t.get("receipt"):
                # the answer was lost: the venue repeats it for the same id and body, no second order
                kind, again = self.ex.submit(it["body"])
                if kind == "unknown" or kind == "limited":
                    return self.no_open("waiting for the trial order's receipt")
                if kind == "accepted" and again["id"] == order["id"] and self.ex.receipt:
                    self.store.note_trial(receipt=self.ex.receipt)
            keys = self.ex.keys()
            view, why = self.margin_view()
        except ApiDown as e:
            return self.no_open("the trial cannot be judged yet: %s" % e)
        if not order:
            return self.judge(["the venue no longer knows the order"])
        if not view:
            return self.no_open("the trial cannot be judged yet: " + why)
        qty, price, fees = (number(order.get(k)) for k in ("filled_qty", "avg_fill_price", "fees"))
        if order.get("status") != "filled" or not qty or qty <= 0 or not price or price <= 0 or fees is None or fees < 0:
            return self.judge(["the order's fill or fee fields are not usable"])
        fee, book = 1e4 * fees / (qty * price), dict(t["book"])
        book[t["coin"]] = book.get(t["coin"], 0.0) + qty * price
        margin = t["factor"] * S.modelled_maintenance(book, view["tiers"])
        false = problem(t.get("receipt"), it["body"], order, self.agent_id, keys, it["t"], parse_time)
        self.log("TRIAL %s: fee %.2f bp (4.5 expected); maintenance %.2f USD (%.2f forecast); equity %.2f before, %.2f now; receipt: %s" % (
            t["id"], fee, view["required"], margin, t["equity"], view["equity"], false or "signature verified"))
        self.judge([what for what, bad in (
            ("fee above 9 bp", fee > 9),
            ("maintenance over 1.25 times the forecast", not view["required"] <= 1.25 * margin),
            ("equity behind the position fell by over 3%", not view["equity"] >= 0.97 * t["equity"]),
            (false, false)) if bad])

    def judge(self, miss):
        why = "; ".join(miss)
        self.store.note_trial(state="failed" if miss else "passed", why=why)
        if miss:
            self.log("TRIAL failed: " + why)
            self.halt("trial", why, latched=True)
        else:
            self.log("TRIAL passed. Start again without --trial to build the full position")

    def backing(self, account):
        """(equity, maintenance requirement, buying power) behind the perpetuals; None for what is unknown.

        The tighter of the account's and the crypto_perp domain's figures. Without that domain, or where its
        equity means something else, only the operator's word (unified) lets the account's equity stand alone."""
        rows = [d for d in account.get("domains") or [] if d.get("domain") == "crypto_perp"]
        equity, required, power = ([number(x.get(k)) for x in [account] + rows] for k in ("equity", "maintenance_requirement", "buying_power"))
        if self.unified:
            equity, power = equity[:1], power[:1]
        else:
            equity = equity[:1] + [number(d.get("domain_equity")) for d in rows]
            if not rows:
                equity = [None]
        return (None if None in equity else min(equity), None if None in required else max(required), None if None in power else min(power))

    def no_open(self, why):
        if why != self.last_refusal:
            self.log("not opening: " + why)
            self.last_refusal = why

    def margin_view(self):
        """(what the venue holds right now, None), or (None, why) when any of it is unknown or inconsistent."""
        account, positions = self.ex.account(), self.ex.positions()
        if self.live:
            wrong = self.reconcile(positions)
            if wrong:
                return None, "not reconciled: " + wrong
        try:
            age = self.clock() - parse_time(account["as_of"])
        except (KeyError, AttributeError, TypeError, ValueError):
            age = math.inf
        if abs(age) > ACCOUNT_AGE:
            return None, "the account answer has no current as_of"
        if any(d.get("domain") == "crypto_perp" and d.get("in_session") is not True for d in account.get("domains") or []):
            return None, "the crypto_perp domain is not in session"
        equity, last = number(account.get("equity")), self.st["last_equity"]
        if not equity or equity <= 0 or account.get("at_cost") or last and abs(equity / last - 1) > 0.03:
            return None, "equity is unknown or not as expected"
        equity, required, power = self.backing(account)
        if required is None:
            return None, "the maintenance requirement is unknown"
        if equity is None:
            return None, "the crypto_perp equity is unknown and UNIFIED_LEDGER is not set to verified"
        if equity <= 0 or power is None or power <= 0:
            return None, "no usable equity (%.2f) or buying power (%s) behind the perpetuals" % (equity, power)
        tiers, held, book, now = self.market.tiers(), {}, {}, self.clock()
        for p in positions:
            if not dec(p["qty"]):
                continue
            coin, mark = p["symbol"].split("-")[0], number(p.get("mark_price"))
            if not p["symbol"].endswith(SUFFIX) or coin not in tiers:
                return None, "the margin tiers of %s are unknown" % p["symbol"]
            if not mark or mark <= 0 or not p.get("marked_at") or now - parse_time(p["marked_at"]) > MARK_AGE:
                return None, "%s has no current mark" % p["symbol"]
            held[coin] = (dec(p["qty"]), mark)
            book[coin] = abs(float(p["qty"])) * mark
        stated = [account] + [d for d in account.get("domains") or [] if d.get("domain") == "crypto_perp"]
        if book and any(number(x.get("maintenance_requirement")) <= 0 for x in stated):
            return None, "the maintenance requirement is unknown"
        factor = max(1.0, required / S.modelled_maintenance(book, tiers)) if book else 1.0
        return {"equity": equity, "held": held, "book": book, "tiers": tiers, "factor": factor,
                "power": power, "required": required}, None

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


def number(x):
    """A finite float, or None."""
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def parse_time(text):
    from datetime import datetime
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
