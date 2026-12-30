"""python3 -m trader [--live [--trial]] [--adopt] [--paper-account USD]

Without --live nothing is ever sent. See README.md for the environment variables."""
import argparse
import json
import os
import re
import signal
import sys
import tempfile
import threading
import time

from .bot import Bot
from .exchange import Exchange, Fatal
from .market import Market
from .paper import PaperExchange
from .store import Store
from .strategy import MAX_BASE_GROSS

OFFICIAL = ("https://api.predicted.gg", "https://predicted.gg")  # the paper venue; nothing else is spoken to
BIND = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "PREDICTED.json")

HERE = os.path.dirname(os.path.abspath(__file__))


def make_log(path, secret):
    out = open(path, "a")

    def log(text):
        line = time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + str(text)
        if secret:
            line = line.replace(secret, "[key]")
        print(line, flush=True)
        out.write(line + "\n")
        out.flush()
    return log


def expected_agent():
    """The one agent this program may act for: named by PREDICTED_AGENT, by PREDICTED.json, or by both alike."""
    named, bound = os.environ.get("PREDICTED_AGENT", ""), {}
    if os.path.exists(BIND):
        try:
            with open(BIND, encoding="utf-8") as f:
                bound = json.load(f)
            bound = {"handle": bound.get("handle"), "id": (bound.get("receipt") or {}).get("agent_id")}
        except (ValueError, AttributeError):
            sys.exit("PREDICTED.json is not readable")
    if named and bound.get("handle") and named != bound["handle"]:
        sys.exit("PREDICTED_AGENT and PREDICTED.json name different agents")
    handle = named or bound.get("handle")
    if not handle:
        sys.exit("name the paper agent: set PREDICTED_AGENT to its handle, or add PREDICTED.json")
    return {"handle": handle, "id": bound.get("id")}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trader")
    ap.add_argument("--live", action="store_true", help="really send orders; the default only prints them")
    ap.add_argument("--trial", action="store_true", help="with --live: one opening order of 1%% of equity, checked against the forecast")
    ap.add_argument("--adopt", action="store_true", help="rebuild local records from the venue and lift a latched halt")
    ap.add_argument("--paper-account", type=float, metavar="USD", help="rehearse on a local account; needs no key")
    ap.add_argument("--passes", type=int, default=0, help="stop after this many passes")
    a = ap.parse_args(argv)
    if a.live and a.paper_account:
        ap.error("--live and --paper-account exclude each other")
    if a.trial and not a.live:
        ap.error("--trial needs --live")
    with open(os.path.join(HERE, "settings.json")) as f:
        cfg = json.load(f)
    if os.environ.get("TARGET_SCORE"):
        cfg["target"] = float(os.environ["TARGET_SCORE"])
    if not 0 < cfg["gross"] <= MAX_BASE_GROSS:
        sys.exit("settings.json: base gross must be over 0 and at most %s" % MAX_BASE_GROSS)
    agent = None
    base = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")
    key, commit8 = os.environ.pop("CT_API_KEY", ""), os.environ.get("RACE_COMMIT8", "")
    if not a.paper_account:
        missing = [n for n, v in (("CT_API_KEY", key), ("RACE_COMMIT8", commit8)) if not v]
        if missing:
            sys.exit("missing environment variable: " + ", ".join(missing))
        if not re.fullmatch(r"[0-9a-f]{8}", commit8):
            sys.exit("RACE_COMMIT8 must be the first 8 hex digits of the submitted commit")
        if base.rstrip("/") not in OFFICIAL:
            sys.exit("PREDICTED_API_URL must be the official paper venue: " + OFFICIAL[0])
        agent = expected_agent()
    state = os.environ.get("STATE_DIR", "state")
    market = Market(cfg["coins"])
    if a.paper_account:
        state = tempfile.mkdtemp(prefix="paper-")
        exchange, commit8, mode = PaperExchange(a.paper_account, market), "00000000", "PAPER ACCOUNT, nothing is sent"
    else:
        state = state if a.live else os.path.join(state, "dry")
        exchange, mode = Exchange(base, key), "LIVE" if a.live else "DRY RUN, nothing is sent"
    store = Store(state, commit8)
    log = make_log(os.path.join(state, "bot.log"), key)
    log("start: %s, state in %s, %s" % (mode, state, {k: cfg[k] for k in ("strategy", "param", "adaptive", "gross", "target")}))
    bot = Bot(exchange, market, store, cfg, log, live=a.live or bool(a.paper_account),
              unified=os.environ.get("UNIFIED_LEDGER") == "verified", trial=a.trial, trial_required=not a.paper_account,
              agent=agent)
    stop = threading.Event()

    def ask(*_):
        bot.stopping = True
        stop.set()

    signal.signal(signal.SIGTERM, ask)
    signal.signal(signal.SIGINT, ask)
    left = [a.passes]

    def wait(seconds):
        left[0] -= 1
        return left[0] == 0 or stop.wait(seconds)

    try:
        if a.adopt:
            bot.adopt()
        bot.run(wait)
    except Fatal as e:
        log("STOP: %s" % e)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
