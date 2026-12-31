"""Phase 6: act on a decision of the advisor, after checking everything again. The ONLY place a decision can reach the exchange.

The advisor never touches Binance. advisor.py checks its answer and records it. Only when [ai] execute = true AND the advisor is the
real one (settings.AIConfig.acts) does the id of an accepted decision come here; a decision of the mock is never carried out.
Claude gives a SIGNAL only (HOLD or EXIT). The prices are the bot's: the fixed 1.5 x ATR stop-loss and 3 x ATR take-profit.
This file then decides, on its own evidence, whether anything is sent:

  not halted - execution armed - start-up check passed - the last comparison with Binance clean AND recent (stopwatch time) -
  this machine's clock close to Binance's - the decision's "actionable" mark still alive - the trade still open, the same quantity,
  the same confirmed stop the question was about - a demo price read right now - and for a stop: on the price grid, better than the
  current stop, far enough from the price, and not on the losing side of breakeven with costs.

If one check fails, NOTHING is sent and the reason is written down. The current stop stays where it is.

To act it uses what already exists:
  HOLD             -> DemoExecutor.levels works out both prices from the price of this moment. The stop is moved with replace_stop, the
                      take-profit (a price the bot watches, no order) with set_target; each only if it is BETTER for the trade than the one
                      it has. The stop here only ever lowers the risk, so it need not clear breakeven
  UPDATE_STOP_LOSS -> DemoExecutor.replace_stop (cancel-first, with its own exchange checks and its own failure handling)
  EXIT             -> the execution book closes that ONE trade; the executor sells that trade's own quantity (close_leg)

Records (actions.jsonl, append-only, fixed ids, so nothing is ever done twice, also across restarts):
  <trigger>:X<n>   written BEFORE anything is sent
  <trigger>:R<n>   what happened (or why nothing was sent)
A decision from before a restart is never acted on: the list of decisions to act on lives in memory only.
"""
from __future__ import annotations

import logging
import threading
import time
from decimal import Decimal
from pathlib import Path

import pandas as pd

from . import decisions as dc
from .settings import AIConfig, redact
from .tracking import Log
from .triggers import confirmed_stop, trades_from_legs

MIN_STOP_MOVE = 0.001        # after a HOLD: a stop move under 0.1% of the price is not worth cancelling and placing a stop order for

log = logging.getLogger("live.manage")
ACTION_FILE, ACTION_DAMAGED_FILE = "actions.jsonl", "actions.damaged.txt"
TIME_PATH = "/fapi/v1/time"


def _iso(v) -> str:
    t = pd.Timestamp(v)
    return (t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")).isoformat()


class ClockWatch:
    """How far this machine's clock is from Binance's. One public, allow-listed GET on the demo host, made on a side thread so the
    loop never waits for it. `stopwatch` is time.monotonic: the age of a measurement cannot be faked by a clock that jumps."""

    def __init__(self, client, clock=time.time, timer=time.monotonic):
        self.client, self.clock, self.timer = client, clock, timer
        self.state: dict = dict(offset=None, rtt=None, at=None, error="not measured yet")
        self._lock = threading.Lock()

    def sample(self) -> None:
        """Never raises. A failed read keeps the last good measurement (which then simply gets old)."""
        try:
            w0, t0 = self.clock(), self.timer()
            server = int(self.client.public("futures", TIME_PATH)["serverTime"]) / 1000.0
            rtt = self.timer() - t0
            new = dict(offset=server - (w0 + rtt / 2), rtt=rtt, at=self.timer(), error="")
        except Exception as e:  # noqa: BLE001
            with self._lock:
                self.state = dict(self.state, error=redact(f"{type(e).__name__}: {e}")[:120])
            return
        with self._lock:
            self.state = new

    def view(self, max_offset: float, max_age: float) -> dict:
        """-> dict(ok, why, offset, age). ok only when a measurement exists, is recent, was quick, and the clocks agree."""
        with self._lock:
            s = dict(self.state)
        if s["at"] is None:
            return dict(ok=False, why=f"the clock has not been compared with Binance ({s['error'] or 'no measurement'})", offset=None, age=None)
        age = self.timer() - s["at"]
        if not 0 <= age <= max_age:
            return dict(ok=False, why=f"the last clock comparison with Binance is {age:.0f} seconds old (limit {max_age:g})", offset=s["offset"], age=age)
        if s["rtt"] > max_offset:                                      # a slow answer measures nothing exactly enough
            return dict(ok=False, why=f"the clock comparison took {s['rtt']:.1f} seconds, too long to be exact", offset=s["offset"], age=age)
        if abs(s["offset"]) > max_offset:
            return dict(ok=False, why=f"this machine's clock is {s['offset']:+.1f} seconds from Binance's (limit {max_offset:g})", offset=s["offset"], age=age)
        return dict(ok=True, why="", offset=s["offset"], age=age)

    def run_forever(self, stop: threading.Event, every: float = 30.0) -> None:
        while not stop.is_set():
            self.sample()
            stop.wait(every)


class Actor:
    def __init__(self, cfg: AIConfig, folder: Path, executor, decider, *, safety, clock_watch, price_of, min_hold_hours: float,
                 armed=None, timer=time.monotonic):
        """executor: DemoExecutor. decider: advisor.DecisionLayer. safety(): dict(halted, block) of this moment (block covers the start-up
        check and a clean, RECENT reconciliation). clock_watch: ClockWatch. price_of(symbol): the demo mark price read NOW, or None.
        armed(): is execution armed right now."""
        self.cfg, self.ex, self.decider, self.safety, self.cw, self.price_of = cfg, executor, decider, safety, clock_watch, price_of
        self.min_hold_hours, self.armed, self.timer = float(min_hold_hours), armed, timer
        self.log = Log(Path(folder) / ACTION_FILE, Path(folder) / ACTION_DAMAGED_FILE)
        self.notes, self.last, self.error = list(self.log.notes), None, ""
        for r in [r for r in self.log.logged.values() if r.get("kind") == "action_start"]:
            if f"{r['trigger']}:R{r['attempt']}" not in self.log.logged:       # the program ended while acting
                self._result(r, done=False, result="interrupted", code="interrupted",
                             why="the program ended while this was being carried out. The executor's own records say what reached Binance; "
                                 "an unfinished stop replacement is carried on by the executor. It is not done again from here")
        for r in list(decider.log.logged.values()):                            # accepted before a restart and never started: expired
            if r.get("kind") == "decision" and r.get("act") and r.get("mode") == cfg.mode and r["id"] not in decider.outbox:
                if f"{r['trigger']}:R{r['attempt']}" not in self.log.logged:
                    self._result(r, done=False, result="not_done", code="restart", why="the program was restarted before this decision was carried out; "
                                                                                       "a decision from before a restart is never acted on")
        for r in self.log.logged.values():
            if r.get("kind") == "action":
                decider.actions[r.get("decision_id")] = self._text(r)

    # ------------------------------------------------------------------ records
    @staticmethod
    def _text(r: dict) -> str:
        return (f"done: {r.get('result')}" if r.get("done") else f"NOT done ({r.get('code') or r.get('result')})")

    def _result(self, rec: dict, *, done: bool, result: str, code: str = "", why: str = "", **more) -> dict:
        out = dict(id=f"{rec['trigger']}:R{rec['attempt']}", kind="action", decision_id=rec.get("decision_id") or rec["id"], trigger=rec["trigger"],
                   attempt=rec["attempt"], trade=rec["trade"], key=rec.get("key"), time=_iso(pd.Timestamp.now(tz="UTC")), mode=rec.get("mode"),
                   decision=rec.get("decision"), stop_from=rec.get("stop_from", rec.get("stop_kept")), stop_to=rec.get("stop_to", rec.get("stop_price")),
                   done=bool(done), result=result, code=code, why=why, **more)
        self.log.append(out)
        out = self.log.logged[out["id"]]
        self.last = dict(id=out["id"], time=out["time"], key=out["key"], decision=out["decision"], done=out["done"], result=out["result"], code=out["code"])
        self.decider.actions[out["decision_id"]] = self._text(out)
        (log.info if out["done"] else log.warning)("AI decision %s (%s): %s%s", out["decision_id"], out["decision"],
                                                   "done, " + result if out["done"] else "NOT carried out, " + (code or result), f": {why}" if why else "")
        return out

    # ------------------------------------------------------------------ one cycle
    def step(self, now) -> None:
        """Carry out what is waiting. Never raises."""
        while self.decider.outbox:
            did = self.decider.outbox.pop(0)
            try:
                self._one(did, pd.Timestamp(now))
                self.error = ""
            except Exception as e:  # noqa: BLE001   (a broken check is a failed check: nothing more is sent for this decision)
                self.error = redact(f"{type(e).__name__}: {e}")[:200]
                log.exception("acting on %s failed", did)
                rec = self.decider.log.logged.get(did)
                if rec is not None and f"{rec['trigger']}:R{rec['attempt']}" not in self.log.logged:
                    self._result(rec, done=False, result="error", code="error", why=self.error)

    def _one(self, did: str, now: pd.Timestamp) -> None:
        rec = self.decider.log.logged.get(did)
        if rec is None:
            return
        xid, rid = f"{rec['trigger']}:X{rec['attempt']}", f"{rec['trigger']}:R{rec['attempt']}"
        if xid in self.log.logged or rid in self.log.logged:
            return                                                        # one decision is acted on at most once, ever
        bad, facts = self._check(rec, now)
        if bad:
            self._result(rec, done=False, result="not_done", code=bad[0], why=bad[1], checks=facts.get("checks"))
            return
        t, price = facts["trade"], facts["price"]
        start = dict(id=xid, kind="action_start", decision_id=did, trigger=rec["trigger"], attempt=rec["attempt"], trade=rec["trade"], key=rec.get("key"),
                     time=_iso(now), mode=rec.get("mode"), decision=rec["decision"], stop_from=confirmed_stop(t), stop_to=rec.get("stop_price"),
                     price=price, checks=facts["checks"])
        if rec["decision"] == dc.HOLD:
            start.update(stop_to=facts["stop_to"], target_from=t.get("tp"), target_to=facts["target_to"], atr=facts["atr"], atr_from=facts["atr_from"])
        if not self.log.append(start):
            return
        if rec["decision"] == dc.HOLD:
            self._move_along(start, t, facts, now, price)
        elif rec["decision"] == dc.UPDATE:
            res = self.ex.replace_stop(t["key"], rec["stop_price"], now, price)       # the existing cancel-first replacement and its fail-safes
            self._result(start, done=res == "replaced", result=res, code="" if res == "replaced" else "replace_" + res,
                         why="" if res == "replaced" else "the executor's stop replacement did not end with the new stop active; its own "
                                                          "failure handling applies (see the journal and the alerts)", checks=facts["checks"])
        else:
            ok = self.ex.book.close_by_decision(t["key"], now, price, "ai")            # the existing exit path: this ONE trade's own quantity
            leg = self.ex.legs.get(t["key"])
            state = "closed" if leg is None or leg.get("state") == "CLOSED" or leg["ids"]["E"] != t["id"] else "closing"
            self._result(start, done=bool(ok), result=state if ok else "not_done", code="" if ok else "no_book_position",
                         why="" if ok else "the execution book holds no position for this trade", checks=facts["checks"])

    def _move_along(self, start: dict, t: dict, facts: dict, now, price) -> None:
        """After a HOLD: the stop first, then the take-profit. If the stop could not be moved as planned, the take-profit stays too."""
        stop, target = facts["stop_to"], facts["target_to"]
        more = dict(target_from=t.get("tp"), target_to=None, atr=facts["atr"], atr_from=facts["atr_from"], checks=facts["checks"])
        if stop is not None:
            res = self.ex.replace_stop(t["key"], stop, now, price)
            if res != "replaced":
                self._result(start, done=False, result=res, code="replace_" + res, why="the executor's stop replacement did not end with the new stop "
                             "active; its own failure handling applies (see the journal and the alerts)", **more)
                return
        if target is not None and self.ex.set_target(t["key"], t["id"], target, now):
            more["target_to"] = target
        moved = stop is not None or more["target_to"] is not None
        self._result(start, done=True, result="moved" if moved else "kept",
                     why="" if moved else "the prices 1.5 x and 3 x ATR from the current price are not better for the trade than the ones it has", **more)

    # ------------------------------------------------------------------ the checks. Each is made HERE, on this file's own evidence
    def _check(self, rec: dict, now: pd.Timestamp):
        """-> ((code, why) or None, facts). Nothing in here sends or changes anything."""
        cfg, checks = self.cfg, {}
        facts = dict(checks=checks)

        def no(code, why):
            return (code, why), facts

        if not cfg.execute:
            return no("execute_off", "[ai] execute is false: decisions are only recorded")
        if not cfg.acts or rec.get("mode") != "real":
            return no("not_real", "only a decision of the real advisor is carried out; the mock's fixed test rules are records only")
        if self.ex is None:
            return no("no_executor", "demo execution is not running")
        if rec.get("kind") != "decision" or rec.get("outcome") != "accepted" or rec.get("decision") not in dc.DECISIONS or not rec.get("act"):
            return no("not_actionable", "this is not an accepted decision that asks for a change")
        if rec.get("mode") != cfg.mode:
            return no("wrong_mode", f"the decision was made in {rec.get('mode')!r} mode; the bot runs in {cfg.mode!r} mode")
        try:
            s = self.safety()
            halted, block = bool(s["halted"]), str(s["block"])
            checks["reconcile_age_s"] = s.get("reconcile_age")
        except Exception as e:  # noqa: BLE001
            halted, block = True, f"the safety state cannot be read ({type(e).__name__})"
        if halted:
            return no("halted", f"trading is halted ({block or 'halt'}): the advisor changes nothing")
        if block:
            return no("safety_block", block)
        if self.armed is not None and not self.armed():
            return no("not_armed", "execution is not armed")
        cv = self.cw.view(cfg.max_clock_offset_seconds, cfg.clock_max_age_seconds) if self.cw is not None else dict(ok=False, why="no clock comparison", offset=None)
        checks["clock_offset_s"] = None if cv.get("offset") is None else round(cv["offset"], 3)
        if not cv["ok"]:
            return no("clock_unsure", cv["why"])
        if not rec.get("actionable"):
            return no("not_actionable", f"the decision was not marked actionable ({rec.get('actionable_code') or 'no stop check'}): {rec.get('actionable_why') or ''}".strip())
        if not self.decider.mark_alive(rec):
            return no("mark_expired", "the stop check behind this decision is older than its few seconds of validity; nothing is done with an old check")
        t = next((x for x in trades_from_legs(self.ex.legs) if x["id"] == rec["trade"]), None)
        leg = self.ex.legs.get(rec.get("key") or "")
        if t is None or leg is None or leg.get("state") != "OPEN" or leg["ids"]["E"] != rec["trade"] or t["key"] != rec.get("key"):
            return no("trade_closed", "the trade is no longer open")
        facts["trade"] = t
        seen = rec.get("stop_seen") or {}
        if not _same(t["qty"], rec.get("qty_at_request")) or not _same(t["qty"], seen.get("qty")):
            return no("qty_changed", f"the trade's quantity is {t['qty']} now; the decision was about {rec.get('qty_at_request')}")
        stop = confirmed_stop(t)
        if stop is None or not _same(stop, rec.get("stop_kept")) or t.get("stop_id") != seen.get("id") or not _same(stop, seen.get("price")):
            return no("stop_changed", "the confirmed stop is not the one the decision was about")
        try:
            price = self.price_of(leg["symbol"])
            price = float(price) if price is not None else None
        except Exception:  # noqa: BLE001
            price = None
        if price is None or not price > 0:
            return no("no_price", "the demo price could not be read at this moment")
        facts["price"] = checks["price"] = price
        d = t["dir"]
        if rec["decision"] == dc.EXIT:
            held = (now - pd.Timestamp(t["fill_time"])).total_seconds() / 3600
            if not held >= self.min_hold_hours:
                return no("exit_too_early", f"the trade is {held:.2f} hours old; an exit by judgement needs {self.min_hold_hours:g}")
            p = self.ex.book.positions.get(t["key"])
            if p is None or not self.ex._is_book_position(t["key"], t["id"]):
                return no("no_book_position", "the execution book holds no position for this trade")
            return None, facts
        if rec["decision"] == dc.HOLD:
            lv = self.ex.levels(t["key"], price)
            if lv is None:
                return no("no_levels", "the new stop-loss and take-profit could not be worked out (no ATR)")
            far = min(d * (price - lv["stop"]), d * (lv["target"] - price)) / price >= cfg.min_stop_gap       # tiny ATR: too close to the price
            facts.update(atr=lv["atr"], atr_from=lv["atr_from"],
                         stop_to=lv["stop"] if far and d * (lv["stop"] - float(stop)) >= MIN_STOP_MOVE * price else None,
                         target_to=lv["target"] if far and t.get("tp") is not None and d * (lv["target"] - float(t["tp"])) > 0 else None)
            return None, facts
        new, tick = rec.get("stop_price"), self.decider.tick_of(t["coin"])
        if new is None or tick is None or not Decimal(str(tick)) > 0 or Decimal(str(new)) % Decimal(str(tick)) != 0:
            return no("off_grid", f"{new} is not a multiple of the price step {tick}")
        new = float(new)
        if not d * (new - float(stop)) > 0:
            return no("stop_not_better", f"{new:g} is not better for the trade than the confirmed stop {float(stop):g}")
        gap = d * (price - new) / price
        if not gap >= cfg.min_stop_gap:
            return no("stop_too_close", f"the stop would be {gap * 100:.3f}% from the price of this moment; at least {cfg.min_stop_gap * 100:g}% is required")
        be = self.decider.breakeven_of(t, now)
        checks["breakeven"] = be.get("price") if be.get("ok") else None
        if cfg.stop_must_clear_breakeven:
            if not be.get("ok"):
                return no("breakeven_unknown", f"the breakeven price with costs is not known ({be.get('why') or be.get('code')})")
            if d * (new - float(be["price"])) < 0:
                return no("below_breakeven", f"{new:g} is on the losing side of breakeven with costs ({be['price']:g})")
        return None, facts

    def view(self) -> dict:
        return dict(execute=bool(self.cfg.execute), last_action=self.last, waiting=len(self.decider.outbox), notes=list(self.notes), error=self.error)


def _same(a, b) -> bool:
    try:
        return a is not None and b is not None and Decimal(str(a)) == Decimal(str(b))
    except Exception:  # noqa: BLE001
        return False
