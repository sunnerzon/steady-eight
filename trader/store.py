"""What must survive a crash: the order journal (append-only) and the state file (atomic)."""
import fcntl
import json
import os
import re

TAG = re.compile(r"^mf1\.([0-9a-f]{8})\.([0-9]+)$")


class Store:
    def __init__(self, directory, commit8):
        os.makedirs(directory, exist_ok=True)
        self.commit8 = commit8
        self.lock = open(os.path.join(directory, "lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another copy of the bot is using this state directory")
        self.state_path = os.path.join(directory, "state.json")
        self.path = os.path.join(directory, "orders.jsonl")
        self.intents, self.by_order, self.top = {}, {}, 0
        self.trial = None  # {"id", "state": pending | passed | failed | cleared, forecast, ...}
        good = 0
        if os.path.exists(self.path):
            with open(self.path, "rb") as f:
                for line in f:
                    if not line.endswith(b"\n"):
                        break  # cut off by a crash before the fsync returned, so never sent
                    self._apply(json.loads(line))
                    good += len(line)
        self.file = open(self.path, "ab")
        self.file.truncate(good)

    def close(self):
        self.file.close()
        self.lock.close()

    def _apply(self, e):
        if e["e"] == "intent":
            self.intents[e["id"]] = {"id": e["id"], "body": e["body"], "t": e["t"], "status": "sent", "order_id": None, "filled": "0",
                                     **{k: e[k] for k in ("slot", "goal", "top_up", "short") if k in e}}
            self.top = max(self.top, int(TAG.match(e["id"]).group(2)))
            if "trial" in e:
                self.trial = dict(e["trial"], id=e["id"], state="pending")
        elif e["e"] == "trial":
            self.trial.update({k: e[k] for k in ("state", "why", "receipt") if k in e})
        else:
            it = self.intents[e["id"]]
            it.update({k: e[k] for k in ("status", "order_id", "filled", "reason") if e.get(k) is not None})
            if it["order_id"]:
                self.by_order[it["order_id"]] = it

    def _append(self, e):
        self.file.write(json.dumps(e, separators=(",", ":")).encode() + b"\n")
        self.file.flush()
        os.fsync(self.file.fileno())
        self._apply(e)

    def intent(self, body, now, note=None):
        """Write the order down, with the next number, before anything is sent.

        note: for an opening order, the decision it serves, so that a restart can count its top-ups."""
        cid = "mf1.%s.%d" % (self.commit8, self.top + 1)
        self._append({"e": "intent", "id": cid, "t": now, "body": dict(body, client_order_id=cid), **(note or {})})
        return self.intents[cid]

    def outcome(self, cid, status, order=None, reason=None):
        order = order or {}
        self._append({"e": "outcome", "id": cid, "status": status, "order_id": order.get("id"),
                      "filled": order.get("filled_qty"), "reason": reason or order.get("reason")})

    def note_trial(self, **what):
        """Put on record what became of the trial order: its receipt, or the verdict."""
        self._append(dict(what, e="trial"))

    def adopt(self, order):
        """Take over an order found at the venue that this journal has never seen."""
        body = {k: order[k] for k in ("symbol", "asset_class", "side", "qty", "type", "time_in_force", "client_order_id") if k in order}
        self._append({"e": "intent", "id": order["client_order_id"], "t": 0, "body": body})
        self.outcome(order["client_order_id"], order["status"], order)

    def load(self):
        try:
            with open(self.state_path) as f:
                return json.load(f)
        except FileNotFoundError:
            return None

    def save(self, state):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_path)
