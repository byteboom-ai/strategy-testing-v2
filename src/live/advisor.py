"""Phases 4 to 6: ask an advisor about a trigger, check its answer, write down the result. THIS FILE ONLY RECORDS.

The advisor is the mock below (fixed rules, mode "mock") or real Claude (claude_advisor.py, mode "real"). Which one is fixed at the
start by the config; the two are never swapped, and a failing real advisor is never replaced by the mock. Every record says which
mode made it.

An accepted UPDATE_STOP_LOSS or EXIT is written to decisions.jsonl with executed = false. This file has no executor, no order client
and no way to change anything on the exchange. With [ai] execute = false that is the end of it. With execute = true the id of the
decision is put in `outbox`, and ai_actions.py (which checks everything again, on the exchange) may act on it; what it did is in
actions.jsonl. The decision record itself is never rewritten.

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

Phase 6:
  * That stop read is made by the side worker, straight after the answer arrives. The loop never waits for Binance here.
  * Ages are measured with the stopwatch (time.monotonic) as well as the wall clock; the stricter of the two counts. A mark made
    before a restart is dead: its stopwatch deadline lives in memory only.
  * Before a question is sent: the per-trade daily call limits and the daily budget (with the worst-case cost of that question).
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
from .settings import AIConfig, redact
from .tracking import DECISION_DAMAGED_FILE, DECISION_FILE, Log

log = logging.getLogger("live.manage")
MAX_ATTEMPTS = 2
ACCEPTED, REJECTED, FAILED, SKIPPED = "accepted", "rejected", "failed", "skipped"
TECHNICAL = ("timeout", "advisor_error")           # failures of the advisor itself: these count towards the pause
NOT_BILLED = ("auth", "rate_limit", "bad_request")  # the provider refused the question before working on it: nothing was charged
IMPORTANT = ("milestone", "near_stop", "near_target", "sharp_pullback", "sharp_adverse_move", "hold_review")     # still asked about past the daily target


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


def _work(advisor, request: dict, box: dict, done: threading.Event, timer, t0: float, verify=None) -> None:
    """The side worker. It has the advisor, a copy of the question and (Phase 6) a READ-ONLY look at the open stops, nothing else: no
    trade records, no executor, no files. `verify(answer)` reads the stops from Binance when the answer asks for a change, so that
    read never happens in the loop."""
    try:
        box["ans"] = advisor.ask(request)
        box["took"] = timer() - t0
        if verify is not None:
            box["read"] = verify(box["ans"])
    except BaseException as e:  # noqa: BLE001   (whatever the advisor does, the worker ends quietly and says so)
        box["err"] = e
    finally:
        box.setdefault("took", timer() - t0)
        done.set()


class DecisionLayer:
    def __init__(self, cfg: AIConfig, folder: Path, advisor, tick_of, min_hold_hours: float, clock=time.time, timer=time.monotonic, *,
                 reader=None, safety=None, exit_fee_rate=None, funding_state=None):
        """reader: stop_check.StopReader or None (then nothing is ever actionable). safety(): dict(halted, block) of this moment, or None.
        exit_fee_rate: the estimated fee rate of a closing order. funding_state(): dict(checked_until (ms), error) of the bot's funding
        bookkeeping. All four are read-only views; none can change a trade."""
        if cfg.mode not in ("mock", "real"):
            raise ValueError(f"the decision layer is only built in mock or real mode, not {cfg.mode!r}")
        if getattr(advisor, "name", None) != cfg.mode:
            raise ValueError(f"the config says [ai] mode = {cfg.mode!r} but the advisor is {getattr(advisor, 'name', None)!r}: "
                             "the mock and the real advisor are never swapped")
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
        self.outbox: list[str] = []                      # ids of accepted decisions of THIS run that may be acted on (only when cfg.acts)
        self._marks: dict[str, float] = {}               # decision id -> stopwatch time its "actionable" mark ends. Memory only
        self.actions: dict[str, str] = {}                # decision id -> what was done with it (filled by ai_actions.py; for the history)
        self.hold_of = None                              # (trade, reasons, now) -> the holding-time facts of a question, or None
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
    def _base(self, src: dict, when: str) -> dict:
        return dict(trigger=src["trigger"], attempt=src["attempt"], trade=src["trade"], key=src.get("key"), time=when, mode=self.cfg.mode)

    # ------------------------------------------------------------------ Phase 6: limits and what goes into a question
    def calls(self, trade_id: str, day: str) -> int:
        """How many questions about this trade were SENT on this UTC day (from the log alone, so a restart cannot reset it)."""
        return sum(1 for r in self.log.logged.values() if r.get("kind") == "ask" and r.get("trade") == trade_id and str(r.get("time", ""))[:10] == day)

    def _reserve(self, request: dict) -> float:
        """What is charged to the budget before this question is sent: the configured amount, or the advisor's own worst case if higher."""
        worst = 0.0
        if hasattr(self.advisor, "estimate"):
            try:
                worst = float(self.advisor.estimate(request))
            except Exception:  # noqa: BLE001   (no estimate = no question: an unpriced call must not get past the budget)
                return float("inf")
        return max(self.cfg.reserve_per_call_usd, self.cfg.mock_cost_per_call, worst)

    def history_of(self, trade_id: str) -> list[dict]:
        """The earlier decisions about this trade, oldest first, as the advisor may see them. Copies of what the log holds."""
        rows = [r for r in self.log.logged.values() if r.get("kind") == "decision" and r.get("trade") == trade_id]
        return [dict(time=r.get("time"), why_asked=r.get("trigger_reasons"), outcome=r.get("outcome"), problem=r.get("code") or None,
                     decision=r.get("decision"), stop_price=r.get("stop_price"), reason=r.get("model_reason") or None,
                     done=self.actions.get(r["id"]) or ("recorded only" if r.get("outcome") == ACCEPTED and r.get("decision") != dc.HOLD else None))
                for r in rows[-self.cfg.history_decisions:]] if self.cfg.history_decisions else []

    def _money(self, trade: dict, price) -> dict:
        """An ESTIMATE of the trade's result if it were closed at the observed price. None where a figure is not known."""
        out = dict(note="estimates at the observed demo price; the exit fee is estimated; AI cost is kept apart from trading costs",
                   unrealized_pnl_usd=None, entry_fee_usd=trade.get("entry_fee"), exit_fee_estimate_usd=None, funding_usd=trade.get("funding"),
                   net_pnl_estimate_usd=None, ai_cost_usd=None)
        try:
            out["ai_cost_usd"] = round(sum(float(r.get("charged") or 0.0) for r in self.log.logged.values()
                                           if r.get("kind") == "decision" and r.get("trade") == trade["id"]), 6)
            if price is None or not price > 0:
                return out
            qty, d, entry = float(trade["qty"]), trade["dir"], float(trade["entry_price"])
            out["unrealized_pnl_usd"] = gross = round(d * (float(price) - entry) * qty, 4)
            if self.exit_fee_rate is not None:
                out["exit_fee_estimate_usd"] = round(float(price) * qty * float(self.exit_fee_rate), 4)
            if trade.get("entry_fee") is not None and out["exit_fee_estimate_usd"] is not None:
                out["net_pnl_estimate_usd"] = round(gross - float(trade["entry_fee"]) - out["exit_fee_estimate_usd"] + float(trade.get("funding") or 0.0), 4)
        except Exception:  # noqa: BLE001
            pass
        return out

    def _breakeven_rule(self) -> bool:
        """Is a stop on the losing side of breakeven-with-costs refused? Always when Python acts, and always for the real advisor."""
        return self.cfg.stop_must_clear_breakeven and (self.cfg.execute or self.cfg.mode == "real")

    def _verify(self, ans) -> dict | None:
        """Runs on the side worker: read the open stops from Binance DEMO if (and only if) the answer leads to a change. A HOLD does when
        Python acts: the bot then moves the stop-loss and the take-profit along. Never raises."""
        try:
            wanted = (dc.HOLD, dc.UPDATE, dc.EXIT) if self.cfg.acts else (dc.UPDATE, dc.EXIT)
            if self.reader is None or dc.parse(ans.get("text")).get("decision") not in wanted:
                return None
            return self.reader.read()
        except Exception:  # noqa: BLE001   (an answer that cannot be read needs no stop read; it is rejected anyway)
            return None

    def mark_alive(self, rec: dict) -> bool:
        """Is the "actionable" mark of this record alive NOW, by the stopwatch AND by the wall clock? A record from before a restart
        never is. Alive is still not permission: whoever acts reads the exchange again itself."""
        try:
            until = self._marks.get(rec.get("id"))
            return until is not None and self.timer() < until and sc.mark_alive(rec, self.clock())
        except Exception:  # noqa: BLE001
            return False

    def skip(self, *, trigger: str, attempt: int, trade: dict, reasons: list, now, stop, code: str, why: str) -> dict:
        """Record that this trigger is NOT asked about (for example because it was combined into a newer question)."""
        did = f"{trigger}:D{attempt}"
        if did in self.log.logged:
            return self.log.logged[did]
        rec = self._blank(trigger, attempt, trade, reasons, _iso(now), stop)
        rec.update(code=code, why=why)
        return self._write(rec)

    def _blank(self, trigger, attempt, trade, reasons, when, stop) -> dict:
        src = dict(trigger=trigger, attempt=attempt, trade=trade["id"], key=trade.get("key"))
        return dict(self._base(src, when), id=f"{trigger}:D{attempt}", kind="decision", outcome=SKIPPED, code="", why="", decision=None, stop_price=None,
                    model_reason="", raw=None, tokens_in=0, tokens_out=0, cost=0.0, reserved=0.0, charged=0.0,
                    trigger_reasons=[r.get("type") for r in reasons], reason_ids=[r.get("id") for r in reasons if r.get("id")], stop_kept=stop, executed=False,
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
        sent, kinds = self.calls(trade["id"], when[:10]), {r.get("type") for r in reasons}
        if sent >= self.cfg.max_calls_per_trade_per_day:
            rec.update(code="call_cap", why=f"{sent} questions about this trade were already sent today; the limit is "
                                            f"{self.cfg.max_calls_per_trade_per_day}. No question was sent")
            return self._write(rec)
        if sent >= self.cfg.target_calls_per_trade_per_day and not kinds & set(IMPORTANT):
            rec.update(code="call_target", why=f"{sent} questions about this trade were already sent today (target "
                                               f"{self.cfg.target_calls_per_trade_per_day}); this trigger is not important enough for another")
            return self._write(rec)
        tick, be = self.tick_of(trade["coin"]), self.breakeven_of(trade, now)
        hold = None
        if self.hold_of is not None:
            try:
                hold = self.hold_of(trade, reasons, now)
            except Exception:  # noqa: BLE001   (the question goes out without the holding-time facts; an extension then cannot be granted)
                hold = None
        rules = dict(min_hold_hours=self.min_hold_hours, exit_allowed_now=bool(hours_held >= self.min_hold_hours), current_confirmed_stop=stop,
                     current_take_profit=trade.get("tp"),
                     price_step=None if tick is None else str(tick), min_gap_from_price=self.cfg.min_stop_gap,
                     stop_must_clear_breakeven=self._breakeven_rule(), breakeven_with_costs=be.get("price") if be.get("ok") else None,
                     breakeven_unknown_because=None if be.get("ok") else be.get("why"), max_reason_chars=self.cfg.max_reason_chars,
                     python_acts_on_accepted_decisions=bool(self.cfg.acts))
        request = dict(trigger=trigger, attempt=attempt, trade=trade["id"], sent_at=when, reasons=reasons, picture=picture, stop=stop,
                       tick=None if tick is None else str(tick), min_hold_hours=self.min_hold_hours, breakeven=be, answer_format=dc.FORMAT,
                       rules=rules, estimate=self._money(trade, price), history=self.history_of(trade["id"]), hold=hold)
        request = json.loads(json.dumps(request, default=str))                 # a copy of its own: the worker shares nothing with the loop
        reserve = self._reserve(request)
        if self.spent(when[:10]) + reserve > self.cfg.daily_budget_usd:        # BEFORE the question is sent, with its worst-case cost
            rec.update(code="budget", why=f"today's budget of {self.cfg.daily_budget_usd:g} USD is used up; no question was sent")
            return self._write(rec)
        ask = dict(self._base(rec, when), id=f"{trigger}:A{attempt}", kind="ask", stop=stop, reserved=reserve)
        if not self.log.append(ask):                            # on disk BEFORE the advisor hears of it
            rec.update(outcome=FAILED, code="interrupted", why="this question was already sent once and its answer was never recorded",
                       reserved=float(self.log.logged[ask["id"]].get("reserved") or 0.0))
            rec["charged"] = rec["reserved"]
            return self._write(rec)
        fl = _Flight(trigger, attempt, trade, reasons, stop, tick, when, self.clock(), self.timer(), reserve, be)
        fl.thread = threading.Thread(target=_work, args=(self.advisor, request, fl.box, fl.done, self.timer, fl.t0, self._verify), daemon=True,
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
            if waited <= limit or ("ans" in fl.box and waited <= limit + sc.MAX_SECONDS):     # answered in time; its stop read is still running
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
            rec.update(tokens_in=int(ans.get("tokens_in") or 0), tokens_out=int(ans.get("tokens_out") or 0), cost=float(ans.get("cost") or 0.0),
                       model=str(ans.get("model") or "")[:80] or None, latency=round(took, 3), status=str(ans.get("status") or "ok")[:40])
            rec["charged"] = rec["cost"]                        # the answer came back with its cost: the reservation is replaced
            if took > limit:
                raise TimeoutError(f"the answer took {took:.1f} seconds; the limit is {limit:g}")
            text = ans.get("text")
        except BaseException as e:  # noqa: BLE001   (any advisor problem: keep the stop, carry on)
            kind, paid = str(getattr(e, "kind", "") or "")[:40], getattr(e, "paid", None)
            rec.update(outcome=FAILED, code="timeout" if isinstance(e, TimeoutError) else "advisor_error", why=redact(f"{type(e).__name__}: {e}")[:200],
                       status=kind or ("timeout" if isinstance(e, TimeoutError) else "error"), latency=round(float(box.get("took") or 0.0), 3))
            if isinstance(paid, dict):                          # the provider answered and charged, but there is no usable answer
                rec.update(tokens_in=int(paid.get("tokens_in") or 0), tokens_out=int(paid.get("tokens_out") or 0), cost=float(paid.get("cost") or 0.0),
                           model=str(paid.get("model") or "")[:80] or None)
                rec["charged"] = rec["cost"]
            elif kind in NOT_BILLED:
                rec["charged"] = 0.0
            return self._settle(trigger, rec)
        if isinstance(text, str) and len(text) > self.cfg.max_answer_chars:      # not read at all: nothing useful is that long
            rec.update(outcome=REJECTED, code="too_long", why=f"the answer is {len(text)} characters long; the limit is {self.cfg.max_answer_chars}",
                       stop_kept=stop_now, raw=text[:2000])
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
                     max_reason=self.cfg.max_reason_chars, elapsed=self.timer() - fl.t0)
        if v["decision"] == dc.UPDATE and getattr(self.advisor, "signal_only", False):
            v.update(accepted=False, code="names_a_price", why="Claude gives a signal only (HOLD or EXIT); the bot calculates the prices itself")
        if v["accepted"] and v["decision"] == dc.UPDATE and self._breakeven_rule():
            be = self.breakeven_of(subject, now)                # as it is NOW (funding may have been booked since the question)
            if not be.get("ok"):
                v.update(accepted=False, code="breakeven_unknown", why=f"the breakeven price with costs is not known ({be.get('why') or be.get('code')}); "
                                                                       "no stop is accepted without it")
            elif subject["dir"] * (float(v["stop_price"]) - float(be["price"])) < 0:
                v.update(accepted=False, code="below_breakeven", why=f"{v['stop_price']:g} is better than the current stop but still on the losing "
                                                                     f"side of breakeven with costs ({be['price']:g})")
        note = str(ans.get("note") or "")[:120]
        rec.update(outcome=ACCEPTED if v["accepted"] else REJECTED, code=v["code"], why=v["why"] + (f" ({note})" if note and not v["accepted"] else ""),
                   decision=v["decision"], stop_price=v["stop_price"],
                   model_reason=v["reason"][: self.cfg.max_reason_chars], stop_kept=stop_now, raw=text[:2000] if isinstance(text, str) else repr(text)[:200])
        if v["accepted"] and v["decision"] in (dc.UPDATE, dc.EXIT):
            tail = "if every check at that moment passes (see actions.jsonl)" if self.cfg.acts else "(recorded only, not done)"
            rec["would_do"] = (f"would move the stop from {fl.stop:g} to {v['stop_price']:g} {tail}" if v["decision"] == dc.UPDATE
                               else f"would close the trade {tail}")
            rec["qty_at_request"] = fl.trade.get("qty")
            rec.update(self._actionable(subject, fl.stop, box.get("read"), rec["id"]))
            if self.cfg.acts:                                   # execute on AND the real advisor: never for the mock's fixed rules
                rec["act"] = True
                out = self._settle(trigger, rec)
                self.outbox.append(out["id"])
                return out
        elif v["accepted"] and self.cfg.acts and subject.get("tp") is not None:
            # HOLD: the trade goes on, so the bot moves its stop-loss and take-profit along (ai_actions.py, with every check of a stop move)
            rec.update(act=True, qty_at_request=fl.trade.get("qty"), would_do="the trade goes on; the bot sets the stop-loss 1.5 x ATR and the "
                       "take-profit 3 x ATR from the price of that moment, each only if that is better for the trade (see actions.jsonl)")
            rec.update(self._actionable(subject, fl.stop, box.get("read"), rec["id"]))
            out = self._settle(trigger, rec)
            self.outbox.append(out["id"])
            return out
        return self._settle(trigger, rec)

    def _actionable(self, trade: dict, stop_at_request, read=None, rec_id: str | None = None) -> dict:
        """Could this accepted decision be acted on at this moment? Only a mark in the record. It ends at most 5 seconds after the stop
        read was started, and whoever may one day act must read the exchange again itself."""
        def no(code, why, j=None):
            return dict(actionable=False, actionable_code=code, actionable_why=why, stop_seen=(j or {}).get("seen"), stop_read_age=(j or {}).get("age"))

        block = self._safety()["block"]
        if block:
            return no("safety_block", block)
        j = sc.judge(read, trade=trade, stop_at_request=stop_at_request, now=self.timer(), max_age=self.cfg.stop_fresh_seconds)
        if not j["ok"]:
            return no(j["code"], j["why"], j)
        block = self._safety()["block"]                         # again: a halt may have come during the read
        if block:
            return no("safety_block", block, j)
        life = min(self.cfg.actionable_seconds, sc.MAX_SECONDS)
        until, until_mono = read["started_wall"] + life, read["started"] + life
        if self.clock() >= until or self.timer() >= until_mono:              # by either clock
            return no("mark_expired", "the stop read is already too old to mark anything actionable", j)
        if rec_id is not None:
            self._marks[rec_id] = until_mono
            for k in [k for k, v in self._marks.items() if v < self.timer() - 60]:
                del self._marks[k]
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
        real = self.cfg.mode == "real"
        return dict(mode=self.cfg.mode, records_only=not self.cfg.acts, real_ai_calls=real, model=self.cfg.model if real else None,
                    budget_usd=self.cfg.daily_budget_usd, spent_today_usd=round(self.spent(_iso(now)[:10]), 6),
                    last_decision=self.last, notes=list(self.notes), error=self.error, waiting_for_answers=len(self.flights),
                    stuck_workers=self._alive_stuck(), held_back=self.deferred, paused_until=until.isoformat() if until is not None and now < until else None)
