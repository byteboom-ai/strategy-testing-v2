"""Phase 4: ask a MOCK advisor about a trigger, check its answer, write down the result. RECORDS ONLY.

An accepted UPDATE_STOP_LOSS or EXIT is written to decisions.jsonl as "would do" with executed = false. That is the end of it:
this file has no executor, no order client and no exchange connection, and nothing reads decisions.jsonl to act on it.
No real AI call exists here. The only advisor is the mock below (fixed rules); tests add broken ones.

Every question has a fixed id, so a restart cannot ask or record twice:
    <trigger>:A<n>   written BEFORE the advisor is asked (attempt n)
    <trigger>:D<n>   what became of attempt n
A question without a result means the program ended in between. It is closed as a technical failure, never asked again under the
same attempt number. A technical failure (error, timeout, interrupted) is tried once more after the cooldown, as attempt 2 of the
SAME trigger. A rejected answer (malformed, contradictory, unsafe, old) is never retried.
"""
from __future__ import annotations

import json
import logging
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path

import pandas as pd

from . import decisions as dc
from .settings import AI_MODES, AIConfig, redact
from .tracking import DECISION_DAMAGED_FILE, DECISION_FILE, Log

log = logging.getLogger("live.manage")
MAX_ATTEMPTS = 2
ACCEPTED, REJECTED, FAILED, SKIPPED = "accepted", "rejected", "failed", "skipped"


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
            tick = Decimal(str(q["tick"]))
            target = Decimal(str(entry)) * (1 + d * Decimal(str(best)))
            target = (target / tick).to_integral_value(ROUND_FLOOR if d > 0 else ROUND_CEILING) * tick       # onto the price grid
            if d * (float(target) - float(stop)) > 0:
                return dict(out, decision=dc.UPDATE, stop_price=float(target), reason=f"mock rule: profit milestone {max(reached)} reached")
        weak = [k for k in kinds if k in ("sharp_pullback", "momentum_weakening")]
        if weak and (seen.get("profit") or 0) > 0 and (pos.get("hours_held") or 0) >= q["min_hold_hours"]:
            return dict(out, decision=dc.EXIT, reason=f"mock rule: {weak[0].replace('_', ' ')} while in profit")
        return out


class DecisionLayer:
    def __init__(self, cfg: AIConfig, folder: Path, advisor, tick_of, min_hold_hours: float, clock=time.time, timer=time.monotonic):
        if cfg.mode not in AI_MODES or cfg.mode == "off":
            raise ValueError(f"the decision layer is only built in mock mode, not {cfg.mode!r}")
        if getattr(advisor, "name", None) != "mock":
            raise ValueError("only the mock advisor exists in this version: real AI calls are not enabled")
        self.cfg, self.advisor, self.tick_of, self.min_hold_hours = cfg, advisor, tick_of, float(min_hold_hours)
        self.clock, self.timer = clock, timer
        self.log = Log(Path(folder) / DECISION_FILE, Path(folder) / DECISION_DAMAGED_FILE)
        self.notes: list[str] = list(self.log.notes)
        self.last: dict | None = None
        self.error = ""
        for rec in [r for r in self.log.logged.values() if r.get("kind") == "ask"]:
            did = f"{rec['trigger']}:D{rec['attempt']}"
            if did not in self.log.logged:                      # asked, and then the program ended: the answer (if any) is lost
                self.log.append(dict(self._base(rec, rec["time"]), id=did, kind="decision", outcome=FAILED, code="interrupted",
                                     why="the program ended after the question was sent and before the answer was recorded",
                                     stop_kept=rec.get("stop"), executed=False))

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
        return sum(float(r.get("cost") or 0.0) for r in self.log.logged.values() if r.get("kind") == "decision" and str(r.get("time", ""))[:10] == day)

    # ------------------------------------------------------------------ one question
    @staticmethod
    def _base(src: dict, when: str) -> dict:
        return dict(trigger=src["trigger"], attempt=src["attempt"], trade=src["trade"], key=src.get("key"), time=when, mode="mock")

    def evaluate(self, *, trigger: str, attempt: int, trade: dict, reasons: list, picture: dict, now, stop, price, hours_held: float, recheck=None) -> dict:
        """Ask once and record the result. `stop` is the stop confirmed on Binance right now (None = none), `price` the current demo
        price (None = not known). `recheck()` may give (trade still open, confirmed stop, demo price) as they are when the answer has arrived;
        without it the trade is taken to be unchanged (a mock answers at once). Returns the decision record. Whatever the outcome, the caller
        does NOTHING to the trade with it."""
        did, when = f"{trigger}:D{attempt}", _iso(now)
        if did in self.log.logged:
            return self.log.logged[did]                         # already recorded (also across restarts): not asked, not written again
        src = dict(trigger=trigger, attempt=attempt, trade=trade["id"], key=trade.get("key"))
        rec = dict(self._base(src, when), id=did, kind="decision", outcome=SKIPPED, code="", why="", decision=None, stop_price=None, model_reason="",
                   raw=None, tokens_in=0, tokens_out=0, cost=0.0, trigger_reasons=[r.get("type") for r in reasons], stop_kept=stop, executed=False,
                   would_do="nothing: the confirmed stop stays as it is")
        if self.spent(when[:10]) + self.cfg.mock_cost_per_call > self.cfg.daily_budget_usd:
            rec.update(code="budget", why=f"today's budget of {self.cfg.daily_budget_usd:g} USD is used up; no question was sent")
            return self._write(rec)
        tick = self.tick_of(trade["coin"])
        request = dict(trigger=trigger, attempt=attempt, trade=trade["id"], sent_at=when, reasons=reasons, picture=picture, stop=stop,
                       tick=None if tick is None else str(tick), min_hold_hours=self.min_hold_hours, answer_format=dc.FORMAT)
        if not self.log.append(dict(self._base(src, when), id=f"{trigger}:A{attempt}", kind="ask", stop=stop)):
            rec.update(outcome=FAILED, code="interrupted", why="this question was already sent once and its answer was never recorded")
            return self._write(rec)
        sent, t0 = self.clock(), self.timer()
        try:
            ans = self.advisor.ask(request)
            took = self.timer() - t0
            if not isinstance(ans, dict):
                raise TypeError("the advisor returned no answer")
            rec.update(tokens_in=int(ans.get("tokens_in") or 0), tokens_out=int(ans.get("tokens_out") or 0), cost=float(ans.get("cost") or 0.0))
            if took > self.cfg.timeout_seconds:
                raise TimeoutError(f"the answer took {took:.1f} seconds; the limit is {self.cfg.timeout_seconds:g}")
            text = ans.get("text")
        except Exception as e:  # noqa: BLE001   (any advisor problem: keep the stop, carry on)
            rec.update(outcome=FAILED, code="timeout" if isinstance(e, TimeoutError) else "advisor_error", why=redact(f"{type(e).__name__}: {e}")[:200])
            return self._write(rec)
        still_open, stop_now, price_now = recheck() if recheck is not None else (True, stop, price)
        v = dc.check(text, trigger=trigger, direction=trade["dir"], sent_at=sent, now=self.clock(), trade_open=still_open, stop_at_request=stop,
                     stop_now=stop_now, price_now=price_now, hours_held=hours_held, tick=tick, min_hold_hours=self.min_hold_hours,
                     max_age=self.cfg.max_answer_age_seconds, min_gap=self.cfg.min_stop_gap, max_reason=self.cfg.max_reason_chars)
        rec.update(outcome=ACCEPTED if v["accepted"] else REJECTED, code=v["code"], why=v["why"], decision=v["decision"], stop_price=v["stop_price"],
                   model_reason=v["reason"][: self.cfg.max_reason_chars], stop_kept=stop_now, raw=text[:2000] if isinstance(text, str) else repr(text)[:200])
        if v["accepted"] and v["decision"] == dc.UPDATE:
            rec["would_do"] = f"would move the stop from {stop:g} to {v['stop_price']:g} (recorded only, not done)"
        elif v["accepted"] and v["decision"] == dc.EXIT:
            rec["would_do"] = "would close the trade (recorded only, not done)"
        return self._write(rec)

    def _write(self, rec: dict) -> dict:
        self.log.append(rec)
        rec = self.log.logged[rec["id"]]
        self.last = dict(id=rec["id"], time=rec["time"], key=rec["key"], outcome=rec["outcome"], code=rec["code"], decision=rec["decision"], would_do=rec["would_do"])
        if rec["outcome"] in (REJECTED, FAILED):
            log.warning("advisor answer %s %s (%s): %s. The confirmed stop is kept.", rec["id"], rec["outcome"], rec["code"], rec["why"])
        return rec

    def view(self) -> dict:
        day = _iso(pd.Timestamp.now(tz="UTC"))[:10]
        return dict(mode="mock", records_only=True, real_ai_calls=False, budget_usd=self.cfg.daily_budget_usd, spent_today_usd=round(self.spent(day), 6),
                    last_decision=self.last, notes=list(self.notes), error=self.error)
