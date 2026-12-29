"""Phase 6: may a trade stay open past the normal 24-hour limit? Only period by period, and only on a fresh decision of the REAL advisor.

The normal rule is unchanged: a trade is closed at the limit. This file can only ever answer "it may stay a little longer", and it
answers that for ONE period at a time (config [hold] period_hours) when ALL of this holds at the moment the period is granted:

  * Python is allowed to act on decisions at all: [ai] execute = true and the advisor is the real one (settings.AIConfig.acts).
    With execute = false nothing is asked, nothing is granted, and a trade that was extended earlier is closed at its next check;
  * the real advisor was asked for this very review, shortly before the limit, and its checked answer says keep it (HOLD or a
    tighter stop). A mock answer, a failed, rejected, old or missing answer, or an EXIT grants nothing;
  * the trade's price return from its real fill price is at least [hold] min_profit, at a fresh demo price;
  * its stop is confirmed on Binance and is at or beyond breakeven with costs (so the trade cannot end in a loss by its stop);
  * trading is not halted and the last comparison with Binance is clean and recent;
  * this machine's clock agrees with Binance's;
  * the absolute maximum ([hold] absolute_max_hours) is not reached. A period never reaches past it.

While a trade is extended it is closed AT ONCE when the profit falls below the minimum, the stop is no longer confirmed at or beyond
breakeven, trading is halted, the period ends without a new grant, or the absolute maximum is reached. A trade that was refused or
closed can never be extended again: the refusal is written to the log, and the log is read again after a restart.

An extension changes nothing about the stop-loss, the emergency stop, the loss limit or reconciliation. It only postpones ONE rule
(the time limit), and anything unknown or broken in here means: not extended, close at the limit as always.

Records: hold.jsonl, append-only, fixed ids:  <trade>:G<n> period n granted   <trade>:DENY refused for good   <trade>:END why it was closed
"""
from __future__ import annotations

import logging
from pathlib import Path

import pandas as pd

from . import decisions as dc
from .settings import HoldConfig
from .tracking import Log
from .triggers import confirmed_stop

log = logging.getLogger("live.manage")
HOLD_FILE, HOLD_DAMAGED_FILE = "hold.jsonl", "hold.damaged.txt"
REVIEW = "hold_review"


def _ts(v) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


class HoldPolicy:
    def __init__(self, cfg: HoldConfig, folder: Path, *, normal_limit_hours: float, trades, decider, safety, clock_ok):
        """trades(): the open trades (copies). decider: advisor.DecisionLayer (read only: its log and its breakeven sum).
        safety(): dict(halted, block). clock_ok(): dict(ok, why)."""
        self.cfg, self.normal = cfg, float(normal_limit_hours)
        self.trades, self.decider, self.safety, self.clock_ok = trades, decider, safety, clock_ok
        self.log = Log(Path(folder) / HOLD_FILE, Path(folder) / HOLD_DAMAGED_FILE)
        self.notes: dict[str, str] = {}                      # trade -> why the pending review has not been granted (so far)
        self.last: dict | None = None

    # ------------------------------------------------------------------ what the log proves
    def grants(self, tid: str) -> list[dict]:
        out, n = [], 1
        while (r := self.log.logged.get(f"{tid}:G{n}")) is not None:
            out.append(r)
            n += 1
        return out

    def denied(self, tid: str) -> bool:
        return f"{tid}:DENY" in self.log.logged or f"{tid}:END" in self.log.logged

    def _limit(self, tid: str, base: pd.Timestamp) -> pd.Timestamp:
        """The moment this trade must be closed as things stand: the normal limit, or the end of its last granted period."""
        g = self.grants(tid)
        return _ts(g[-1]["until"]) if g else base + pd.Timedelta(hours=self.normal)

    def _hard(self, base: pd.Timestamp) -> pd.Timestamp:
        return base + pd.Timedelta(hours=self.cfg.absolute_max_hours)

    def acting(self) -> bool:
        """May this policy postpone anything? Only when extensions are switched on AND Python acts on decisions ([ai] execute = true,
        real advisor). Anything else, or a decision layer that cannot be read: no."""
        try:
            return bool(self.cfg.extension_enabled) and self.decider.cfg.acts is True
        except Exception:  # noqa: BLE001
            return False

    def _write(self, rec: dict) -> None:
        if self.log.append(rec):
            self.last = dict(id=rec["id"], time=rec["time"], key=rec.get("key"), kind=rec["kind"], text=rec.get("text"))
            log.info("holding time %s: %s", rec["id"], rec.get("text"))

    # ------------------------------------------------------------------ asking (called by the trigger manager)
    def review_due(self, t: dict, now, price=None) -> dict | None:
        """Is it time to ask the advisor whether this trade may stay for one more period? -> the facts of that review, or None.
        A trade whose observed profit is below the minimum is not asked about: no answer could extend it, so the question would only cost."""
        if not self.acting() or not t.get("entry_time") or self.denied(t["id"]):
            return None                                       # (not acting: no answer could extend anything, so nothing is asked)
        if price is not None and price > 0 and t["dir"] * (float(price) / t["entry_price"] - 1) < self.cfg.min_profit:
            self.notes[t["id"]] = f"the advisor was not asked: the profit is below the {self.cfg.min_profit * 100:g}% an extension requires"
            return None
        now, base = _ts(now), _ts(t["entry_time"])
        limit, hard = self._limit(t["id"], base), self._hard(base)
        if limit >= hard or not limit - pd.Timedelta(minutes=self.cfg.review_lead_minutes) <= now < limit:
            return None
        return dict(n=len(self.grants(t["id"])) + 1, limit=limit.isoformat(), period_hours=self.cfg.period_hours,
                    would_extend_to=min(limit + pd.Timedelta(hours=self.cfg.period_hours), hard).isoformat(), absolute_limit=hard.isoformat())

    def facts(self, t: dict, reasons: list, now) -> dict | None:
        """The holding-time part of a question to the advisor."""
        if not t.get("entry_time"):
            return None
        base = _ts(t["entry_time"])
        on = self.acting() and not self.denied(t["id"])
        return dict(normal_limit_hours=self.normal, hours_since_entry=round((_ts(now) - base).total_seconds() / 3600, 3),
                    closes_at=self._limit(t["id"], base).isoformat(), extension_possible=bool(on), review=bool(on and any(r.get("type") == REVIEW for r in reasons)),
                    period_hours=self.cfg.period_hours, absolute_limit_hours=self.cfg.absolute_max_hours, extensions_so_far=len(self.grants(t["id"])),
                    min_profit_to_stay=self.cfg.min_profit)

    # ------------------------------------------------------------------ granting (called every cycle, after the decisions were recorded)
    def consider(self, now, prices, prices_ok: bool) -> None:
        """Grant the next period to every trade whose review was answered "keep it" and that passes every condition NOW. Never raises."""
        if not self.acting():
            return
        try:
            for t in self.trades():
                self._consider(t, _ts(now), prices.get(t["coin"]) if prices_ok else None)
        except Exception as e:  # noqa: BLE001   (nothing granted; the normal limit applies)
            log.exception("holding-time review failed (%s): no extension is granted", type(e).__name__)

    def _decision(self, tid: str, n: int) -> dict | None:
        """The newest recorded decision whose question carried review n of this trade."""
        rid, found = f"{tid}:HOLD:{n}", None
        for r in self.decider.log.logged.values():
            if r.get("kind") == "decision" and r.get("trade") == tid and rid in (r.get("reason_ids") or []):
                found = r
        return found

    def _consider(self, t: dict, now: pd.Timestamp, px) -> None:
        tid = t["id"]
        if not t.get("entry_time") or self.denied(tid):
            return
        base = _ts(t["entry_time"])
        limit, hard, n = self._limit(tid, base), self._hard(base), len(self.grants(tid)) + 1
        if now >= limit or limit >= hard or f"{tid}:G{n}" in self.log.logged:
            return
        rec = self._decision(tid, n)
        if rec is None:
            return
        why = self._why_not(t, rec, now, px)
        if why:
            self.notes[tid] = why
            return
        until = min(limit + pd.Timedelta(hours=self.cfg.period_hours), hard)
        be = self.decider.breakeven_of(t, now)
        self.notes.pop(tid, None)
        self._write(dict(id=f"{tid}:G{n}", kind="grant", trade=tid, key=t["key"], time=now.isoformat(), n=n, decision_id=rec["id"], mode=rec.get("mode"),
                         model=rec.get("model"), advisor_decision=rec.get("decision"), advisor_reason=rec.get("model_reason"),
                         limit_before=limit.isoformat(), until=until.isoformat(), absolute_limit=hard.isoformat(), price=float(px),
                         profit=round(t["dir"] * (float(px) / t["entry_price"] - 1), 6), stop=confirmed_stop(t), breakeven=be.get("price"),
                         text=f"{t['key']} may stay until {until.isoformat()} (period {n}): the advisor said {rec.get('decision')}: {rec.get('model_reason')}"))

    def _why_not(self, t: dict, rec: dict, now: pd.Timestamp, px) -> str:
        d = t["dir"]
        if not self.acting():
            return "[ai] execute is false (or the advisor is not the real one): decisions are only recorded and extend nothing"
        if rec.get("mode") != "real":
            return f"the decision was made by the {rec.get('mode')} advisor; only the real advisor can extend a trade"
        if rec.get("outcome") != "accepted":
            return f"the advisor's answer was {rec.get('outcome')} ({rec.get('code')}): {rec.get('why')}"
        if rec.get("decision") not in (dc.HOLD, dc.UPDATE):
            return f"the advisor said {rec.get('decision')}, not keep"
        age = (now - _ts(rec.get("answered_at") or rec["time"])).total_seconds() / 60
        if not 0 <= age <= self.cfg.decision_max_age_minutes:
            return f"the advisor's decision is {age:.0f} minutes old (limit {self.cfg.decision_max_age_minutes:g})"
        s = self.safety()
        if s["halted"] or s["block"]:
            return f"safety: {s['block'] or 'trading is halted'}"
        c = self.clock_ok()
        if not c["ok"]:
            return c["why"]
        if px is None or not px > 0:
            return "there is no fresh demo price"
        profit = d * (float(px) / t["entry_price"] - 1)
        if profit < self.cfg.min_profit:
            return f"the profit is {profit * 100:.2f}%; at least {self.cfg.min_profit * 100:g}% is required"
        stop = confirmed_stop(t)
        if stop is None:
            return "the trade has no confirmed stop on Binance at this moment"
        be = self.decider.breakeven_of(t, now)
        if not be.get("ok"):
            return f"the breakeven price with costs is not known ({be.get('why') or be.get('code')})"
        if d * (float(stop) - float(be["price"])) < 0:
            return f"the confirmed stop {float(stop):g} is on the losing side of breakeven with costs ({be['price']:g})"
        return ""

    # ------------------------------------------------------------------ the limit itself (called by the execution book at and after the normal limit)
    def verdict(self, pos: dict, now, px) -> tuple[bool, str]:
        """-> (may stay, the exit reason if not). "time" = closed at the normal limit; "hold_end" = an extended trade is closed."""
        now = _ts(now)
        t = next((x for x in self.trades() if x["key"] == pos.get("key")), None)
        if t is None or not t.get("entry_time"):
            return False, "time"
        tid, base = t["id"], _ts(t["entry_time"])
        given = self.grants(tid)
        reason = "hold_end" if given else "time"

        def close(code, text):
            self._write(dict(id=f"{tid}:{'DENY' if not given else 'END'}", kind="denied" if not given else "ended", trade=tid, key=t["key"], time=now.isoformat(),
                             code=code, periods_granted=len(given), hours_since_entry=round((now - base).total_seconds() / 3600, 2),
                             text=f"{t['key']} is closed ({'normal limit' if not given else 'end of its extension'}): {text}"))
            return False, reason

        if f"{tid}:DENY" in self.log.logged or f"{tid}:END" in self.log.logged:
            return False, reason
        if not self.cfg.extension_enabled:
            return close("extension_off", "extensions are switched off")
        if not self.acting():
            return close("not_acting", "[ai] execute is false (or the advisor is not the real one): decisions are only recorded, "
                                       "so the time limit is not postponed")
        if not given:
            return close("not_granted", "no extension was granted before the limit: " + (self.notes.get(tid) or "the real advisor gave no usable decision to keep it"))
        if now >= self._hard(base):
            return close("absolute_max", f"the absolute maximum of {self.cfg.absolute_max_hours:g} hours is reached")
        if now >= _ts(given[-1]["until"]):
            return close("period_over", "its period ended and no new one was granted: " + (self.notes.get(tid) or "the real advisor gave no usable decision to keep it"))
        s = self.safety()
        if s["halted"]:
            return close("halted", "trading is halted; an extension does not outlast a halt")
        if px is not None and px > 0:
            profit = t["dir"] * (float(px) / t["entry_price"] - 1)
            if profit < self.cfg.min_profit:
                return close("profit_lost", f"the profit fell to {profit * 100:.2f}%, below the {self.cfg.min_profit * 100:g}% an extended trade must keep")
        stop = confirmed_stop(t)
        if stop is None:
            return close("stop_unconfirmed", "its stop is not confirmed on Binance")
        be = self.decider.breakeven_of(t, now)
        if not be.get("ok"):
            return close("breakeven_unknown", f"breakeven with costs is not known ({be.get('why') or be.get('code')})")
        if t["dir"] * (float(stop) - float(be["price"])) < 0:
            return close("stop_below_breakeven", f"its stop {float(stop):g} is no longer at or beyond breakeven with costs ({be['price']:g})")
        return True, ""

    def view(self) -> dict:
        return dict(enabled=self.cfg.extension_enabled, acting=self.acting(), normal_limit_hours=self.normal, period_hours=self.cfg.period_hours,
                    absolute_max_hours=self.cfg.absolute_max_hours, min_profit=self.cfg.min_profit, last=self.last, waiting=dict(self.notes),
                    extended=[dict(trade=r["trade"], key=r.get("key"), until=r["until"], period=r["n"]) for r in self.log.logged.values()
                              if r.get("kind") == "grant" and f"{r['trade']}:G{r['n'] + 1}" not in self.log.logged and not self.denied(r["trade"])])
