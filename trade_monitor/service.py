"""The loop: look at Version 2's records, make the report of every trade whose story is complete, deliver what waits.

It never stops because of a problem. Discord away: the reports wait in the database. Version 2's folder away: it looks again later. Nothing in here can be
felt by the bot: it opens no file of the bot for writing, holds no lock on one, and the bot does not know that this program exists.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

from . import discord, report, story
from .collect import Collector
from .config import Config
from .store import Store

log = logging.getLogger("trade_monitor")
WAITS = (5, 15, 30, 60, 120, 300)                    # seconds between tries while Discord cannot be reached
BETWEEN_MS = 1_000                                   # between two messages (Discord allows a few per second)
LOCK_FILE = "monitor.lock"


def now_ms() -> int:
    return int(time.time() * 1000)


class AlreadyRunning(RuntimeError):
    pass


class OnlyOne:
    """A lock of the operating system on a file in the monitor's own folder. It ends with the program, also after a crash."""

    def __init__(self, folder: Path):
        Path(folder).mkdir(parents=True, exist_ok=True)
        self.f = open(Path(folder) / LOCK_FILE, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.f.seek(0)
                msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.f.close()
            raise AlreadyRunning("another trade monitor already works with this data folder") from None

    def release(self) -> None:
        self.f.close()


def make(store: Store, env: str, trade_id: str, funding_until: int | None = None) -> tuple[dict, str | None, dict]:
    """The report of one closed trade from what is stored about it. -> (message, text file or None, story)."""
    recs = store.records(env, trade_id)
    t = recs["closed"][-1]
    key, end = str(t.get("key") or ""), story.exit_time(t)
    start = story.to_ms(t.get("entry_ms")) or story.to_ms(t.get("entry_time")) or end
    notices = [n for n in store.notices(env, start, end) if key and str(n.get("text")).startswith(key + ":")]
    s = story.tell(env, trade_id, recs, notices, story.funding_open(env, t, funding_until))
    return *report.build(s), s


class Service:
    def __init__(self, cfg: Config, store: Store, *, send=discord.send, clock=now_ms):
        self.cfg, self.store, self.send, self.clock = cfg, store, send, clock
        self.collector = Collector(cfg.state_dir, store)
        self.tries, self.not_before, self.closed = 0, 0, ""
        self._said: dict[str, str] = {}
        for r in store.interrupted():
            log.warning("%s %s: the monitor ended while its report was being sent. It may have arrived, so it is not sent again. "
                        "To send it anyway: python -m trade_monitor resend %s", r["env"], r["trade_id"], r["trade_id"])

    def _say(self, topic: str, text: str) -> None:
        """A standing condition is logged when it starts, changes or ends, not at every look."""
        if text != self._said.get(topic, ""):
            (log.warning if text else log.info)("%s", text or f"{topic}: fine again")
            self._said[topic] = text

    # ------------------------------------------------------------------ one round
    def step(self) -> None:
        for part in (self.look, self.prepare, self.deliver):
            try:
                part()
                self._say(part.__name__, "")
            except Exception as e:  # noqa: BLE001   (one bad record or a full disk must not end the monitor)
                if self._said.get(part.__name__) is None or type(e).__name__ not in self._said[part.__name__]:
                    log.exception("%s failed; tried again at the next round", part.__name__)
                self._said[part.__name__] = type(e).__name__

    def look(self) -> None:
        now = self.clock()
        self._say("Version 2's records", "" if self.collector.look(now) else self.collector.problem)
        self.store.set_meta("last_look_ms", now)

    def prepare(self) -> None:
        for t in self.store.unreported():
            env, tid, now = t["env"], t["trade_id"], self.clock()
            if env not in self.cfg.report:
                self.store.add_report(env, tid, "muted", t["exit_ms"], now)
                continue
            if t["first_seen_ms"] == t["closed_seen_ms"] and t["exit_ms"] < int(self.store.meta(f"since:{env}") or 0):
                self.store.add_report(env, tid, "old", t["exit_ms"], now)        # closed before the monitor existed: not news
                continue
            until = self.collector.source(env).funding_known_until()
            try:
                if story.still_missing(env, self.store.records(env, tid), t["closed_seen_ms"], until, now):
                    continue
                message, file, _ = make(self.store, env, tid, until)
            except Exception:  # noqa: BLE001   (a record this program does not understand must not hold up the other trades)
                if self._said.get(tid) is None:
                    log.exception("%s %s: its report could not be made", env, tid)
                    self._said[tid] = "failed"
                continue
            if self.store.add_report(env, tid, "pending", t["exit_ms"], now, message, file):
                log.info("%s %s: the report is ready", env, tid)

    def deliver(self) -> None:
        waiting = self.store.pending()
        if not waiting:
            return
        if self.cfg.webhook is None or self.closed:
            self._say("Discord", f"{len(waiting)} report(s) wait: {self.closed or self.cfg.webhook_problem}")
            return
        for r in waiting:
            if self.clock() < self.not_before or not self._one(r):
                return

    def _one(self, r) -> bool:
        """-> False when nothing more should be sent in this round."""
        env, tid = r["env"], r["trade_id"]
        if not self.store.claim(env, tid):                                        # committed BEFORE the first byte goes out
            return True
        file = None if r["attachment"] is None else (f"{env.lower()}_{''.join(c if c.isalnum() or c in '-_' else '_' for c in tid)}.txt", r["attachment"])
        try:
            out = self.send(self.cfg.webhook, json.loads(r["payload"]), file)
        except Exception as e:  # noqa: BLE001   (not expected: discord.send answers with an outcome. Whether it arrived is then not known)
            out = discord.Outcome(discord.UNSURE, f"unexpected {type(e).__name__}")
        now = self.clock()
        if out.state == discord.SENT:
            self.store.settle(env, tid, "sent", message_id=out.message_id, sent_ms=now)
            log.info("%s %s: report sent", env, tid)
            self.tries, self.not_before = 0, now + BETWEEN_MS
            self._say("Discord", "")
            return False
        if out.state == discord.UNSURE:
            self.store.settle(env, tid, "unconfirmed", out.why)
            log.warning("%s %s: %s. It is not sent again, because that could be a duplicate. To send it anyway: python -m trade_monitor resend %s", env, tid, out.why, tid)
            self._later(now, None)
            return False
        if out.state == discord.REFUSED:
            self.store.settle(env, tid, "failed", out.why)
            log.error("%s %s: %s", env, tid, out.why)
            self.not_before = now + BETWEEN_MS
            return False
        self.store.settle(env, tid, "pending", out.why)
        if out.state == discord.CLOSED:
            self.closed = out.why + ". Set DISCORD_WEBHOOK_URL again and restart the monitor"
            self._say("Discord", self.closed)
        else:
            self._later(now, out.wait_s)
            self._say("Discord", f"{out.why}; the report is kept and tried again")
        return False

    def _later(self, now: int, wait_s: float | None) -> None:
        self.not_before = now + int(1000 * (wait_s if wait_s is not None else WAITS[min(self.tries, len(WAITS) - 1)]))
        self.tries += 1

    # ------------------------------------------------------------------ the loop
    def run(self, stop: threading.Event) -> None:
        log.info("trade monitor started. Reads %s; reports %s trades after they have closed; Discord: %s", self.cfg.state_dir, ", ".join(sorted(self.cfg.report)),
                 "webhook set" if self.cfg.webhook else self.cfg.webhook_problem + " (everything is collected, the reports wait)")
        while not stop.is_set():
            self.step()
            wait, end = self.cfg.poll_seconds, time.monotonic() + self.cfg.poll_seconds
            while self.store.pending() and self.cfg.webhook and not self.closed and time.monotonic() < end:      # several waiting: one after the other
                if stop.wait(min(max((self.not_before - self.clock()) / 1000, 0.1), wait)):
                    return
                self.deliver()
            stop.wait(max(end - time.monotonic(), 0))
        log.info("trade monitor stopped")
