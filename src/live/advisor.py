"""Phases 4 and 5: ask a MOCK advisor about a trigger, check its answer, write down the result. RECORDS ONLY.

An accepted UPDATE_STOP_LOSS or EXIT is written to decisions.jsonl as "would do" with executed = false. That is the end of it:
this file has no executor, no order client and no way to change anything on the exchange, and nothing reads decisions.jsonl to act
on it. No real AI call exists here. The only advisor is the mock below (fixed rules); tests add broken ones.

Every question has a fixed id, so a restart cannot ask or record twice:
    <trigger>:A<n>   written (and flushed to disk) BEFORE the advisor is asked (attempt n). It carries the cost reservation.
    <trigger>:D<n>   what became of attempt n. Written before anything else is updated. One per attempt, ever.
A question without a result means the program ended in between. It is closed as a technical failure, never asked again under the
same attempt number, its answer (if one ever comes) is never used, and its reservation stays charged. A technical failure (error,
timeout, interrupted) is tried once more after the cooldown, as attempt 2 of the SAME trigger. There is no attempt 3. A rejected
answer (malformed, contradictory, unsafe, old) is never retried.

Phase 5:
  * The advisor is asked on a side worker (a thread). The loop hands the question over and goes on; it looks for the answer later.
    A worker that never answers is abandoned at the deadline. PYTHON CANNOT KILL A THREAD: an abandoned worker stays alive until
    its call returns by itself. It holds nothing but a copy of the question, its late answer is thrown away, and such workers are
    counted: at `max_stuck_workers` no new question is sent, so they cannot pile up.
  * Money: the reservation is charged before asking and replaced by the real cost when the answer is recorded.
  * An accepted UPDATE_STOP_LOSS / EXIT is marked "actionable" only if the stop is read from Binance DEMO right then (stop_check.py)
    and is exactly the stop the question was about. The mark ends at most 5 seconds after that read. NOTHING ACTS ON IT here.
  * The mock's stop is never on the losing side of the breakeven price with costs (breakeven.py).
"""
from __future__ import annotations

import json
import logging
import threading
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import pandas as pd

from . import decisions as dc
from . import stop_check as sc
from .breakeven import breakeven
from .settings import AI_MODES, AIConfig, redact
from .tracking import DECISION_DAMAGED_FILE, DECISION_FILE, Log

log = logging.getLogger("live.manage")
MAX_ATTEMPTS = 2
ACCEPTED, REJECTED, FAILED, SKIPPED = "accepted", "rejected", "failed", "skipped"
TECHNICAL = ("timeout", "advisor_error")           # failures of the advisor itself: these count towards the pause


def _iso(v) -> str:
    t = pd.Timestamp(v)
    return (t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")).isoformat()


class MockAdvisor:
    """Fixed rules that stand in for a model, so the whole path can be tested without paying. It answers with JSON TEXT, exactly as a
    model would, and its answer is checked like any other. The rules are deliberately simple; they say nothing about good trading."""
    name = "mock"

    def __init__(self, cfg: AIConfig):
        self.cfg = cfg

    def ask(self, request: dict) -> dict:
        return dict(text=json.dumps(self.decide(request)), tokens_in=0, tokens_out=0, cost=self.cfg.mock_cost_per_call)

    def decide(self, q: dict) -> dict:
        pos, seen, kinds = q["picture"]["position"], q["picture"]["observed"], [r.get("type") for r in q["reasons"]]
        d, entry, stop = (1 if pos["side"] == "long" else -1), pos["entry_price"], q["stop"]
        out = dict(trigger=q["trigger"], decision=dc.HOLD, reason="mock rule: nothing to do")
        reached = [r.get("milestone") for r in q["reasons"] if r.get("type") == "milestone"]
        steps = dict(M1=self.cfg.mock_stop_m1, M2=self.cfg.mock_stop_m2, M3=self.cfg.mock_stop_m3)
        best = max((steps[m] for m in reached if m in steps), default=None)
        if best is not None and stop is not None and q.get("tick"):
            be = q.get("breakeven") or {}
            if not be.get("ok"):                                     # costs unknown: a stop "at breakeven" would be a guess
                return dict(out, reason=f"mock rule: no stop proposed, breakeven with costs is unknown ({be.get('code') or 'not worked out'})")
            tick = Decimal(str(q["tick"]))
            target = Decimal(str(entry)) * (1 + d * Decimal(str(best)))
            target = (target / tick).to_integral_value(ROUND_FLOOR if d > 0 else ROUND_CEILING) * tick       # onto the price grid
            floor = Decimal(str(be["price"]))                        # never on the losing side of breakeven with costs
            target = max(target, floor) if d > 0 else min(target, floor)
            if d * (float(target) - float(stop)) > 0:
                return dict(out, decision=dc.UPDATE, stop_price=float(target), reason=f"mock rule: profit milestone {max(reached)} reached")
        weak = [k for k in kinds if k in ("sharp_pullback", "momentum_weakening")]
        if weak and (seen.get("profit") or 0) > 0 and (pos.get("hours_held") or 0) >= q["min_hold_hours"]:
            return dict(out, decision=dc.EXIT, reason=f"mock rule: {weak[0].replace('_', ' ')} while in profit")
        return out


class _Flight:
    """One question that is with the advisor. Lives in memory only: after a restart the log alone says what was asked."""

    def __init__(self, trigger, attempt, trade, reasons, stop, tick, when, sent, t0, reserved, be):
        self.trigger, self.attempt, self.trade, self.reasons, self.stop, self.tick = trigger, attempt, dict(trade), list(reasons), stop, tick
        self.when, self.sent, self.t0, self.reserved, self.breakeven = when, sent, t0, reserved, be
        self.done, self.box, self.thread = threading.Event(), {}, None


def _work(advisor, request: dict, box: dict, done: threading.Event, timer, t0: float) -> None:
    """The side worker. It has the advisor and a copy of the question, nothing else: no trade records, no exchange, no files."""
    try:
        box["ans"] = advisor.ask(request)
    except BaseException as e:  # noqa: BLE001   (whatever the advisor does, the worker ends quietly and says so)
        box["err"] = e
    finally:
        box["took"] = timer() - t0
        done.set()


class DecisionLayer:
    def __init__(self, cfg: AIConfig, folder: Path, advisor, tick_of, min_hold_hours: float, clock=time.time, timer=time.monotonic, *,
                 reader=None, safety=None, exit_fee_rate=None, funding_state=None):
        """reader: stop_check.StopReader or None (then nothing is ever actionable). safety(): dict(halted, block) of this moment, or None.
        exit_fee_rate: the estimated fee rate of a closing order. funding_state(): dict(checked_until (ms), error) of the bot's funding
        bookkeeping. All four are read-only views; none can change a trade."""
        if cfg.mode not in AI_MODES or cfg.mode == "off":
            raise ValueError(f"the decision layer is only built in mock mode, not {cfg.mode!r}")
        if getattr(advisor, "name", None) != "mock":
            raise ValueError("only the mock advisor exists in this version: real AI calls are not enabled")
        self.cfg, self.advisor, self.tick_of, self.min_hold_hours = cfg, advisor, tick_of, float(min_hold_hours)
        self.clock, self.timer = clock, timer
        self.reader, self.safety, self.exit_fee_rate, self.funding_state = reader, safety, exit_fee_rate, funding_state
        self.log = Log(Path(folder) / DECISION_FILE, Path(folder) / DECISION_DAMAGED_FILE)
        self.notes: list[str] = list(self.log.notes)
        self.last: dict | None = None
        self.error = ""
        self.deferred = ""                               # why the last question was held back (nothing is recorded for that; it stays owed)
        self.flights: dict[str, _Flight] = {}            # trigger -> the question that is with the advisor now
        self.stuck: list[threading.Thread] = []          # abandoned workers that are still alive
        for rec in [r for r in self.log.logged.values() if r.get("kind") == "ask"]:
            did = f"{rec['trigger']}:D{rec['attempt']}"
            if did not in self.log.logged:                      # asked, and then the program ended: the answer (if any) is lost
                lost = self._blank(rec["trigger"], rec["attempt"], dict(id=rec["trade"], key=rec.get("key")), [], rec["time"], rec.get("stop"))
                paid = float(rec.get("reserved") or 0.0)            # what the lost call cost is not known: its reservation stays charged
                lost.update(outcome=FAILED, code="interrupted", reserved=paid, charged=paid,
                            why="the program ended after the question was sent and before the answer was recorded")
                self.log.append(lost)

    # ------------------------------------------------------------------ what the log says
    def attempts(self, trigger: str) -> list[dict]:
        out = []
        for n in range(1, MAX_ATTEMPTS + 1):
            rec = self.log.logged.get(f"{trigger}:D{n}")
            if rec is None:
                break
            out.append(rec)
        return out

    def next_attempt(self, trigger: str) -> int | None:
        """Which attempt is still owed for this trigger: 1, 2, or None (decided, rejected, skipped, or both attempts used)."""
        done = self.attempts(trigger)
        if not done:
            return 1
        if done[-1]["outcome"] == FAILED and len(done) < MAX_ATTEMPTS:
            return len(done) + 1
        return None

    def spent(self, day: str) -> float:
        """What the day has cost, from the log alone: the charge of every recorded result, and the reservation of every question
        that has no result yet. A question can therefore never be free because its answer went missing."""
        total, logged = 0.0, self.log.logged
        for r in logged.values():
            if str(r.get("time", ""))[:10] != day:
                continue
            if r.get("kind") == "decision":
                total += float(r["charged"] if r.get("charged") is not None else r.get("cost") or 0.0)
            elif r.get("kind") == "ask" and f"{r['trigger']}:D{r['attempt']}" not in logged:
                total += float(r.get("reserved") or 0.0)
        return total

    def paused_until(self):
        """After `pause_after_failures` technical failures in a row: the time until which no question is sent. From the log alone."""
        run = []
        for r in self.log.logged.values():
            if r.get("kind") != "decision" or r.get("code") in ("interrupted", "budget"):
                continue                                     # the program ending, or no question sent, says nothing about the advisor
            run = run + [r] if r.get("outcome") == FAILED and r.get("code") in TECHNICAL else []
        if len(run) < self.cfg.pause_after_failures:
            return None
        return pd.Timestamp(run[-1].get("answered_at") or run[-1]["time"]) + pd.Timedelta(minutes=self.cfg.pause_minutes)

    def waiting_for(self, trade_id: str) -> str | None:
        """The trigger of the question about this trade that is with the advisor now, if any."""
        return next((k for k, f in self.flights.items() if f.trade["id"] == trade_id), None)

    def _alive_stuck(self) -> int:
        self.stuck = [t for t in self.stuck if t.is_alive()]
        return len(self.stuck)

    def _safety(self) -> dict:
        """dict(halted, block). No safety view, or one that breaks, counts as blocked AND halted: nothing is asked, nothing is actionable."""
        if self.safety is None:
            return dict(halted=False, block="no safety view is connected")
        try:
            s = self.safety()
            return dict(halted=bool(s["halted"]), block=str(s["block"]))
        except Exception as e:  # noqa: BLE001
            return dict(halted=True, block=f"the safety state cannot be read ({type(e).__name__})")

    # ------------------------------------------------------------------ breakeven with costs
    def breakeven_of(self, trade: dict, now) -> dict:
        funding, why = trade.get("funding"), ""
        try:
            st = self.funding_state() if self.funding_state is not None else None
            if st is None:
                why = "the bot's funding bookkeeping is not connected"
            elif st.get("error"):
                why = "the last funding read failed"
            elif st.get("checked_until") is None:
                why = "funding has not been read yet"
            elif pd.Timestamp(now).timestamp() * 1000 - float(st["checked_until"]) > self.cfg.funding_max_age_seconds * 1000:
                why = "the last funding read is too old"
        except Exception as e:  # noqa: BLE001
            why = f"the funding state cannot be read ({type(e).__name__})"
        be = breakeven(direction=trade.get("dir"), entry_price=trade.get("entry_price"), qty=trade.get("qty_filled"), qty_open=trade.get("qty"),
                       entry_fee=trade.get("entry_fee"), exit_fee_rate=self.exit_fee_rate, slippage=self.cfg.breakeven_slippage,
                       funding=None if why else funding, tick=self.tick_of(trade["coin"]))
        if not be["ok"] and be["code"] == "funding_unknown" and why:
            be["why"] = f"the funding paid so far is not known: {why}"
        return be

    # ------------------------------------------------------------------ one question
    @staticmethod
    def _base(src: dict, when: str) -> dict:
        return dict(trigger=src["trigger"], attempt=src["attempt"], trade=src["trade"], key=src.get("key"), time=when, mode="mock")

    def _blank(self, trigger, attempt, trade, reasons, when, stop) -> dict:
        src = dict(trigger=trigger, attempt=attempt, trade=trade["id"], key=trade.get("key"))
        return dict(self._base(src, when), id=f"{trigger}:D{attempt}", kind="decision", outcome=SKIPPED, code="", why="", decision=None, stop_price=None,
                    model_reason="", raw=None, tokens_in=0, tokens_out=0, cost=0.0, reserved=0.0, charged=0.0,
                    trigger_reasons=[r.get("type") for r in reasons], stop_kept=stop, executed=False,
                    actionable=False, actionable_code="", actionable_why="", stop_seen=None, valid_until=None, valid_until_wall=None,
                    would_do="nothing: the confirmed stop stays as it is")

    def submit(self, *, trigger: str, attempt: int, trade: dict, reasons: list, picture: dict, now, stop, price, hours_held: float) -> dict | None:
        """Hand one question to the side worker. Returns the decision record when this attempt is already settled (recorded earlier, or
        refused for the budget); None when the question is now with the advisor, or was held back (see `deferred`; it stays owed)."""
        did, when = f"{trigger}:D{attempt}", _iso(now)
        if did in self.log.logged:
            return self.log.logged[did]                         # already recorded (also across restarts): not asked, not written again
        if trigger in self.flights:
            return None
        if isinstance(attempt, bool) or attempt not in range(1, MAX_ATTEMPTS + 1) or self.next_attempt(trigger) != attempt:
            raise ValueError(f"{trigger}: attempt {attempt!r} is not owed. A trigger gets at most {MAX_ATTEMPTS} attempts, in order")
        self.deferred = ""
        safe = self._safety()
        if safe["halted"]:
            self.deferred = f"trading is halted: no question is sent ({safe['block'] or 'halt'})"
        elif (until := self.paused_until()) is not None and pd.Timestamp(when) < until:
            self.deferred = f"paused until {until.isoformat()} after {self.cfg.pause_after_failures} technical failures in a row"
        elif self._alive_stuck() >= self.cfg.max_stuck_workers:
            self.deferred = f"{len(self.stuck)} timed-out worker(s) have still not come back: no new question is sent"
        elif len(self.flights) >= self.cfg.max_in_flight or self.waiting_for(trade["id"]) is not None:
            self.deferred = "the advisor is busy with other questions"
        if self.deferred:
            return None
        rec = self._blank(trigger, attempt, trade, reasons, when, stop)
        reserve = max(self.cfg.reserve_per_call_usd, self.cfg.mock_cost_per_call)
        if self.spent(when[:10]) + reserve > self.cfg.daily_budget_usd:
            rec.update(code="budget", why=f"today's budget of {self.cfg.daily_budget_usd:g} USD is used up; no question was sent")
            return self._write(rec)
        tick, be = self.tick_of(trade["coin"]), self.breakeven_of(trade, now)
        request = dict(trigger=trigger, attempt=attempt, trade=trade["id"], sent_at=when, reasons=reasons, picture=picture, stop=stop,
                       tick=None if tick is None else str(tick), min_hold_hours=self.min_hold_hours, breakeven=be, answer_format=dc.FORMAT)
        request = json.loads(json.dumps(request, default=str))                 # a copy of its own: the worker shares nothing with the loop
        ask = dict(self._base(rec, when), id=f"{trigger}:A{attempt}", kind="ask", stop=stop, reserved=reserve)
        if not self.log.append(ask):                            # on disk BEFORE the advisor hears of it
            rec.update(outcome=FAILED, code="interrupted", why="this question was already sent once and its answer was never recorded",
                       reserved=float(self.log.logged[ask["id"]].get("reserved") or 0.0))
            rec["charged"] = rec["reserved"]
            return self._write(rec)
        fl = _Flight(trigger, attempt, trade, reasons, stop, tick, when, self.clock(), self.timer(), reserve, be)
        fl.thread = threading.Thread(target=_work, args=(self.advisor, request, fl.box, fl.done, self.timer, fl.t0), daemon=True,
                                     name=f"advisor-{trigger}-{attempt}")
        self.flights[trigger] = fl
        try:
            fl.thread.start()
        except Exception as e:  # noqa: BLE001   (no worker could be started: a technical failure of this attempt)
            fl.box.update(err=e, took=0.0)
            fl.done.set()
        if self.cfg.inline_wait_seconds > 0:
            fl.done.wait(self.cfg.inline_wait_seconds)          # a quick answer is taken in this cycle; never longer than this
        return None

    def collect(self, trigger: str, *, now, trade: dict | None, trade_open: bool, stop_now, price_now, hours_held: float) -> dict | None:
        """Look for the answer to a question that is with the advisor. None = still waiting (inside the time limit). Otherwise the
        result is WRITTEN FIRST and then returned. `trade` is the trade as it is NOW (None = it is gone); `stop_now` its confirmed stop."""
        fl = self.flights.get(trigger)
        if fl is None:
            return (self.attempts(trigger) or [None])[-1]       # nothing is with the advisor: whatever was last recorded for this trigger
        rec = self._blank(trigger, fl.attempt, fl.trade, fl.reasons, fl.when, fl.stop)
        rec.update(reserved=fl.reserved, charged=fl.reserved, answered_at=_iso(now), breakeven=fl.breakeven)
        limit = self.cfg.timeout_seconds
        if not fl.done.is_set():
            waited = self.timer() - fl.t0
            if waited <= limit:
                return None
            rec.update(outcome=FAILED, code="timeout", why=f"no answer after {waited:.1f} seconds (limit {limit:g}); the worker was abandoned "
                                                           "and whatever it may still answer is not used")
            out = self._write(rec)
            self.stuck.append(fl.thread)
            del self.flights[trigger]
            return out
        box = dict(fl.box)                                      # the worker is finished: nothing writes to it any more
        try:
            if "err" in box:
                raise box["err"]
            ans, took = box.get("ans"), float(box.get("took") or 0.0)
            if not isinstance(ans, dict):
                raise TypeError("the advisor returned no answer")
            rec.update(tokens_in=int(ans.get("tokens_in") or 0), tokens_out=int(ans.get("tokens_out") or 0), cost=float(ans.get("cost") or 0.0))
            rec["charged"] = rec["cost"]                        # the answer came back with its cost: the reservation is replaced
            if took > limit:
                raise TimeoutError(f"the answer took {took:.1f} seconds; the limit is {limit:g}")
            text = ans.get("text")
        except BaseException as e:  # noqa: BLE001   (any advisor problem: keep the stop, carry on)
            rec.update(outcome=FAILED, code="timeout" if isinstance(e, TimeoutError) else "advisor_error", why=redact(f"{type(e).__name__}: {e}")[:200])
            return self._settle(trigger, rec)
        safe = self._safety()
        if safe["halted"]:                                      # a halt came while the advisor was thinking: its answer is not looked at
            rec.update(outcome=REJECTED, code="halted", why=f"the answer was thrown away: {safe['block'] or 'trading is halted'}", stop_kept=stop_now,
                       raw=text[:2000] if isinstance(text, str) else repr(text)[:200])
            return self._settle(trigger, rec)
        subject = trade if trade is not None else fl.trade
        v = dc.check(text, trigger=trigger, direction=subject["dir"], sent_at=fl.sent, now=self.clock(), trade_open=bool(trade_open and trade is not None),
                     stop_at_request=fl.stop, stop_now=stop_now, price_now=price_now, hours_held=hours_held, tick=fl.tick,
                     min_hold_hours=self.min_hold_hours, max_age=self.cfg.max_answer_age_seconds, min_gap=self.cfg.min_stop_gap,
                     max_reason=self.cfg.max_reason_chars)
        rec.update(outcome=ACCEPTED if v["accepted"] else REJECTED, code=v["code"], why=v["why"], decision=v["decision"], stop_price=v["stop_price"],
                   model_reason=v["reason"][: self.cfg.max_reason_chars], stop_kept=stop_now, raw=text[:2000] if isinstance(text, str) else repr(text)[:200])
        if v["accepted"] and v["decision"] in (dc.UPDATE, dc.EXIT):
            rec["would_do"] = (f"would move the stop from {fl.stop:g} to {v['stop_price']:g} (recorded only, not done)" if v["decision"] == dc.UPDATE
                               else "would close the trade (recorded only, not done)")
            rec.update(self._actionable(subject, fl.stop))
        return self._settle(trigger, rec)

    def _actionable(self, trade: dict, stop_at_request) -> dict:
        """Could this accepted decision be acted on at this moment? Only a mark in the record. It ends at most 5 seconds after the stop
        read was started, and whoever may one day act must read the exchange again itself."""
        def no(code, why, j=None):
            return dict(actionable=False, actionable_code=code, actionable_why=why, stop_seen=(j or {}).get("seen"), stop_read_age=(j or {}).get("age"))

        block = self._safety()["block"]
        if block:
            return no("safety_block", block)
        read = self.reader.read() if self.reader is not None else None
        j = sc.judge(read, trade=trade, stop_at_request=stop_at_request, now=self.timer(), max_age=self.cfg.stop_fresh_seconds)
        if not j["ok"]:
            return no(j["code"], j["why"], j)
        block = self._safety()["block"]                         # again: a halt may have come during the read
        if block:
            return no("safety_block", block, j)
        until = read["started_wall"] + min(self.cfg.actionable_seconds, sc.MAX_SECONDS)
        if self.clock() >= until:
            return no("mark_expired", "the stop read is already too old to mark anything actionable", j)
        return dict(actionable=True, actionable_code="", actionable_why="", stop_seen=j["seen"], stop_read_age=j["age"],
                    valid_until=_iso(pd.Timestamp(until, unit="s", tz="UTC")), valid_until_wall=until)

    def _settle(self, trigger: str, rec: dict) -> dict:
        out = self._write(rec)                                  # the result is on disk before the question is forgotten
        self.flights.pop(trigger, None)
        return out

    def evaluate(self, *, trigger: str, attempt: int, trade: dict, reasons: list, picture: dict, now, stop, price, hours_held: float, recheck=None):
        """Hand over one question and take its answer if it is there within `inline_wait_seconds`. `stop` is the stop confirmed on Binance
        right now (None = none), `price` the current demo price (None = not known). `recheck()` may give (trade still open, confirmed stop,
        demo price) as they are when the answer has arrived. Returns the decision record, or None when the answer is still awaited or the
        question was held back. Whatever the outcome, the caller does NOTHING to the trade with it."""
        rec = self.submit(trigger=trigger, attempt=attempt, trade=trade, reasons=reasons, picture=picture, now=now, stop=stop, price=price,
                          hours_held=hours_held)
        if rec is not None or trigger not in self.flights:
            return rec
        still_open, stop_now, price_now = recheck() if recheck is not None else (True, stop, price)
        return self.collect(trigger, now=now, trade=trade, trade_open=still_open, stop_now=stop_now, price_now=price_now, hours_held=hours_held)

    def _write(self, rec: dict) -> dict:
        self.log.append(rec)
        rec = self.log.logged[rec["id"]]
        self.last = dict(id=rec["id"], time=rec["time"], key=rec["key"], outcome=rec["outcome"], code=rec["code"], decision=rec["decision"],
                         would_do=rec["would_do"], actionable=bool(rec.get("actionable")), executed=False)
        if rec["outcome"] in (REJECTED, FAILED):
            log.warning("advisor answer %s %s (%s): %s. The confirmed stop is kept.", rec["id"], rec["outcome"], rec["code"], rec["why"])
        return rec

    def view(self) -> dict:
        now = pd.Timestamp.now(tz="UTC")
        until = self.paused_until()
        return dict(mode="mock", records_only=True, real_ai_calls=False, budget_usd=self.cfg.daily_budget_usd, spent_today_usd=round(self.spent(_iso(now)[:10]), 6),
                    last_decision=self.last, notes=list(self.notes), error=self.error, waiting_for_answers=len(self.flights),
                    stuck_workers=self._alive_stuck(), held_back=self.deferred, paused_until=until.isoformat() if until is not None and now < until else None)
