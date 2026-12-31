"""python -m trade_monitor [run | status | health | check | preview <trade id> | resend <trade id>]

  run       (default) watch the records and send one report per closed trade
  status    what is stored, what waits, what needs a look. Sends nothing
  health    for Docker: is the monitor still looking at the records?
  check     asks Discord whether the webhook exists. Sends no message
  preview   prints the report of a closed trade here. Sends nothing
  resend    puts the report of a closed trade into the queue (again); the running monitor sends it. For a person who knows it did not arrive
"""
from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
import time

from . import discord, report
from .config import LABEL, BadSetting, load
from .service import AlreadyRunning, OnlyOne, Service, make, now_ms
from .store import DB_FILE, NotOurFile, Store
from .util import moment

MEANING = dict(sent="sent", pending="ready, waiting for Discord", sending="being sent at this moment", unconfirmed="may have arrived, not sent again by itself",
               failed="refused by Discord", old="closed before the monitor's first start, not sent", muted="environment not reported (TRADE_MONITOR_REPORT)")


def _run(cfg) -> int:
    lock = OnlyOne(cfg.data_dir)
    stop = threading.Event()
    for name in ("SIGTERM", "SIGINT", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    store = Store(cfg.data_dir)
    try:
        Service(cfg, store).run(stop)
    finally:
        store.close()
        lock.release()
    return 0


def _status(cfg, store) -> int:
    last = store.meta("last_look_ms")
    print(f"Version 2's records : {cfg.state_dir}")
    print(f"Monitor's own data  : {store.path}")
    print("Last look           : " + ("never" if last is None else f"{moment(int(last))} ({max(int(time.time() - int(last) / 1000), 0)} s ago)"))
    print(f"Reported            : {', '.join(LABEL[e] for e in sorted(cfg.report))}")
    print(f"Discord webhook     : {'set' if cfg.webhook else cfg.webhook_problem}")
    for env in LABEL:
        print(f"{LABEL[env]:<20}: {len(store.ids(env, 'open'))} open, {len(store.ids(env, 'closed'))} closed")
    print(f"Closed, report not made yet: {len(store.unreported())}")
    print("Reports:")
    for status, n in sorted(store.counts().items()):
        print(f"  {n:>5}  {status}: {MEANING[status]}")
    for r in store.by_status("pending", "unconfirmed", "failed"):
        print(f"  {r['status']:<12} {r['env']} {r['trade_id']}  closed {moment(r['exit_ms'])}" + (f"  ({r['last_error']})" if r["last_error"] else ""))
    return 0


def _find(store, trade_id):
    found = [t for t in store.find(trade_id) if t["status"] == "closed" and t["env"] in LABEL]
    if not found:
        print(f"No closed trade with the id {trade_id} is known here.", file=sys.stderr)
    return found[0] if found else None


def main(argv=None) -> int:
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            s.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(prog="python -m trade_monitor", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("command", nargs="?", default="run", choices=("run", "status", "health", "check", "preview", "resend"))
    p.add_argument("trade_id", nargs="?")
    a = p.parse_args(argv)
    if (a.command in ("preview", "resend")) != (a.trade_id is not None):
        p.error("preview and resend need a trade id, the other commands take none")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    logging.Formatter.converter = time.gmtime
    try:
        cfg = load()
        if a.command == "run":
            return _run(cfg)
        if a.command == "check":
            problem = cfg.webhook_problem or discord.check(cfg.webhook)
            print(problem or "The webhook exists. No message was sent.")
            return 1 if problem else 0
        if not (cfg.data_dir / DB_FILE).exists():
            print("The monitor has not run yet: there is no data.", file=sys.stderr)
            return 1
        store = Store(cfg.data_dir)
        try:
            if a.command == "status":
                return _status(cfg, store)
            if a.command == "health":
                age = time.time() - int(store.meta("last_look_ms") or 0) / 1000
                print(f"last look {age:.0f} s ago")
                return 0 if age < 3 * cfg.poll_seconds + 120 else 1             # (a delivery that hangs takes up to 40 seconds)
            t = _find(store, a.trade_id)
            if t is None:
                return 1
            message, file, s = make(store, t["env"], t["trade_id"], now_ms())
            if a.command == "preview":
                print(report.full_text(s))
                return 0
            ok = store.queue_again(t["env"], t["trade_id"], now_ms(), message, file, t["exit_ms"])
            print(f"Queued ({LABEL[t['env']]}). The running monitor sends it at its next round." if ok else "It is being sent at this moment.")
            return 0 if ok else 1
        finally:
            store.close()
    except (BadSetting, AlreadyRunning, NotOurFile) as e:
        print(f"Trade monitor: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
