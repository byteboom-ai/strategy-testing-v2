"""Replacement-protection drill (Binance DEMO only): does Binance accept NEW stop-loss / take-profit orders (fresh client ids) after the
original ones were cancelled, and does our recovery code handle old and new ids correctly?

This is the one exchange behaviour the exit-recovery flow depends on and that was only ever tested against the fake exchange.

One tiny BTCUSDT long (strategy id 98, own folder state/demo_exec_replace_drill/, own SafetyGuard in that folder - the production HALT.json
and safety_alerts.json are never read for decisions or written) goes through, in ONE run:
  1 open        entry + original SL/TP (same executor code as strategies), confirmed on Binance
  2 replace     cancel both originals, then the REAL ``_ensure_protection`` puts them back with fresh client ids (full size)
  3 reconcile   a fresh executor built from the files runs the real recovery with every write blocked (old + new ids)
  4 resize      the REAL ``_ensure_protection`` for a smaller size (replace wrong-size orders), then back to full size
  5 failure     original-style failure path: cancel, stop trigger on the WRONG side, the REAL ``_exit_trouble`` -> expect a refusal, a critical
                alert, a halt in the drill's own guard, no market order; then the trigger is corrected and protection restored
  6 close       the real exit flow (cancel by current ids, market exit, verify flat, record from fills)
Everything runs inside try/finally: whatever happens, the drill position is closed again and the account is checked flat.

Every write the drill makes goes through a Tape: it records each attempt and refuses any kind a step does not allow (steps 2-5 may only
cancel / place stop / place take-profit; never a market entry or exit).
"""
from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pandas as pd

from . import first_trade
from . import restart_drill as rd
from .executor import DemoExecutor
from .orders import ALGO, ExecutionDisabled, OrderClient
from .safety import SafetyGuard

SID, COIN, KEY, FOLDER = 98, "BTC", "98:BTC", "demo_exec_replace_drill"
SYMBOL = "BTCUSDT"
FRESH_ID = re.compile(r"^[ST]\d+-98-BTC-L-\d{8}$")
PROTECTION_ONLY = {"cancel", "stop", "take_profit"}


def drill_folder(state_dir: Path) -> Path:
    return Path(state_dir) / FOLDER


def make_guard(settings) -> SafetyGuard:
    """The drill's OWN safety guard (its halt / alerts live inside the drill folder, never in state/HALT.json)."""
    d = drill_folder(settings.state_dir) / "safety"
    d.mkdir(parents=True, exist_ok=True)
    return SafetyGuard(d, loss_limit=settings.loss_limit)


class Tape:
    """Records every write the drill attempts and refuses the kinds the current step does not allow."""

    def __init__(self):
        self.writes: list = []
        self.refused: list = []
        self.allowed: set | None = None          # None = everything the executor gate allows

    def mark(self) -> int:
        return len(self.writes)

    def since(self, n: int) -> list:
        return self.writes[n:]

    def kinds_since(self, n: int) -> list:
        return [w[0] for w in self.writes[n:]]


def build(settings, rules, guard, tape: Tape, write_blocked: bool = False, transport=None, sleep=None):
    from ..config import ExecConfig as _Cfg

    def factory(gate):
        def wrapped(kind, params):
            cid = params.get("newClientOrderId") or params.get("clientAlgoId")
            tape.writes.append((kind, cid, params.get("quantity"), params.get("triggerPrice")))
            if write_blocked:
                tape.refused.append((kind, cid))
                raise ExecutionDisabled("replacement drill: this phase is write-protected")
            if tape.allowed is not None and kind not in tape.allowed:
                tape.refused.append((kind, cid))
                raise ExecutionDisabled(f"replacement drill: {kind} is not allowed in this step")
            gate(kind, params)
        return OrderClient(settings, wrapped, transport=transport)

    kw = {} if sleep is None else dict(sleep=sleep)
    return DemoExecutor(drill_folder(settings.state_dir), _Cfg(), rules, factory, settings.state_dir, guard, **kw)


# ---------------------------------------------------------------------- files that must not change
def protected_files(state_dir: Path) -> dict:
    out = rd.protected_files(state_dir)
    state_dir = Path(state_dir)
    for n in ("HALT.json", "safety_alerts.json"):
        out[n] = rd._sha(state_dir / n)
    return out


# ---------------------------------------------------------------------- pre-flight / plan
def preflight(ex: DemoExecutor, guard: SafetyGuard, prod_guard: SafetyGuard, now: pd.Timestamp) -> list[str]:
    out = []
    v = rd.exchange_view(ex)
    if v["positions"]:
        out.append(f"account is not flat: {v['positions']}")
    if v["algo"]:
        out.append(f"{len(v['algo'])} conditional order(s) already exist")
    if v["open_orders"]:
        out.append(f"{len(v['open_orders'])} open order(s) already exist")
    if prod_guard.halted():
        out.append("production trading is halted: " + str(prod_guard.halted().get("reason")))
    if guard.halted():
        out.append("the drill's own guard is halted (a previous drill run): " + str(guard.halted().get("reason")))
    if guard.alerts():
        out.append("the drill's own guard has an uncleared alert: " + "; ".join(guard.alerts()))
    if KEY in ex.legs:
        out.append(f"a drill leg already exists ({ex.legs[KEY]['state']}); run `cleanup`")
    eid = f"E-{SID}-{COIN}-L-{now.strftime('%y%m%d%H')}"
    if ex.journal.get(eid) is not None:
        out.append(f"the entry id {eid} was already used in this clock hour; wait for the next hour")
    return out


def plan(ex: DemoExecutor, price: float, wrong_side_pct: float = 0.02) -> dict:
    pl = first_trade.plan(ex, price)
    r = ex.rules[SYMBOL]
    half = r.qty_down(float(Decimal(pl["qty"]) / 2))
    pl.update(half_qty=str(half), wrong_side_stop=round(price * (1 + wrong_side_pct), 1),
              market_orders=2, protective_orders_placed="2 original + 2 (full) + 2 (half) + 2 (full again) + 1-2 (failure step) = 9-10",
              protective_orders_cancelled="up to 8")
    return pl


# ---------------------------------------------------------------------- the drill
class ReplacementDrill:
    def __init__(self, ex: DemoExecutor, guard: SafetyGuard, tape: Tape, settings, rules, transport=None, sleep=None, say=print):
        self.ex, self.guard, self.tape, self.settings, self.rules = ex, guard, tape, settings, rules
        self.transport, self.sleep, self.say = transport, sleep or (lambda s: None), say
        self.checks: list[dict] = []
        self.result: dict = {}
        self.flat = False
        self.fired = False                               # the protective order itself closed the position (wrong-side stop was accepted)

    # ------------------------------------------------------------------ helpers
    @property
    def leg(self) -> dict:
        return self.ex.legs[KEY]

    def chk(self, step: str, name: str, ok, detail: str = "") -> bool:
        self.checks.append(dict(step=step, name=name, ok=bool(ok), detail=str(detail)))
        self.say(f"   [{'PASS' if ok else 'FAIL'}] {name}  ({detail})")
        return bool(ok)

    def algo(self, cid: str) -> dict | None:
        try:
            return self.ex.client.request("GET", ALGO, {"clientAlgoId": cid})
        except Exception:  # noqa: BLE001
            return None

    def status(self, cid: str) -> str:
        b = self.algo(cid)
        return "ABSENT" if b is None else str(b.get("algoStatus") or b.get("status") or "?").upper()

    def poll(self, fn, tries: int = 6, wait: float = 2.0):
        r = fn()
        for _ in range(tries - 1):
            if r:
                break
            self.sleep(wait)
            r = fn()
        return r

    def position(self) -> float | None:
        return self.ex._position_qty(SYMBOL, "LONG")

    # ------------------------------------------------------------------ step 1: open
    def open(self, price: float, now: pd.Timestamp) -> bool:
        ex = self.ex
        pl = first_trade.plan(ex, price)
        p = dict(key=KEY, sid=SID, name="Replacement drill", coin=COIN, dir=1, side="long", entry_price=price, notional=pl["notional"],
                 sl=pl["sl"], tp=pl["tp"], carry=False, manual=True, entry_time=now.isoformat(),
                 entry_key=f"{SID}:{COIN}:1:{now.floor('1h').isoformat()}")
        self.say(f"1. open: BUY LONG {pl['qty']} {SYMBOL} (~{pl['notional']} USDT) with the original stop {pl['sl']} / target {pl['tp']}")
        self.tape.allowed = None
        opened = ex.open_leg(p, now)
        leg = ex.legs.get(KEY)
        if not (opened and leg and leg["state"] == "OPEN"):
            self.chk("open", "entry completed safely", False, (leg or {}).get("state", "no leg left"))
            return False
        v = first_trade.verify_on_exchange(ex, leg, self.sleep)
        self.chk("open", "position and both original protective orders confirmed active on Binance", v["ok"],
                 f"position {v['position_qty']}; stop {v['sl']['status']} algoId {v['sl']['algo_id']}; target {v['tp']['status']} algoId {v['tp']['algo_id']}")
        self.result["original_ids"] = dict(S=leg["ids"]["S"], T=leg["ids"]["T"])
        self.full = Decimal(str(leg["qty"]))
        return v["ok"]

    # ------------------------------------------------------------------ verification of "what protection is on Binance now"
    def verify_protection(self, step: str, label: str, old_ids: dict, qty: Decimal) -> bool:
        ex, leg = self.ex, self.leg
        new = dict(S=leg["ids"]["S"], T=leg["ids"]["T"])
        ok = True
        ok &= self.chk(step, f"{label}: fresh client ids are new and well-formed", all(new[w] != old_ids[w] and FRESH_ID.match(new[w]) for w in "ST"),
                       f"S {old_ids['S']} -> {new['S']}; T {old_ids['T']} -> {new['T']}")
        trig = dict(S=float(leg["sl_price"]), T=float(leg["tp_price"]))
        for w, name in (("S", "stop-loss"), ("T", "take-profit")):
            body = self.poll(lambda: (lambda b: b if b and str(b.get("algoStatus") or b.get("status") or "").upper() == "NEW" else None)(self.algo(new[w]))) or {}
            ok &= self.chk(step, f"{label}: replacement {name} is active (NEW) on Binance", body, f"{new[w]} status {self.status(new[w])} algoId {body.get('algoId')}")
            q = body.get("quantity")
            ok &= self.chk(step, f"{label}: replacement {name} quantity equals the intended remaining size", q is not None and self.ex._same_qty(q, qty),
                           f"order quantity {q}, intended {qty}")
            tp = body.get("triggerPrice")
            ok &= self.chk(step, f"{label}: replacement {name} trigger price unchanged", tp is not None and abs(float(tp) - trig[w]) < 1e-6, f"{tp} vs {trig[w]}")
        pos = self.poll(lambda: (lambda p: p if p is not None and abs(p - float(self.full)) < 1e-9 else None)(self.position()))
        ok &= self.chk(step, f"{label}: the position itself is unchanged", pos is not None, f"Binance shows {self.position()}, expected {self.full}")
        for w in "ST":
            st = self.status(old_ids[w])
            ok &= self.chk(step, f"{label}: the old {w} id is no longer active", st != "NEW", f"{old_ids[w]} status {st}")
        listed = self.poll(lambda: (lambda v: sorted(a.get("clientAlgoId") for a in v["algo"]) == sorted(new.values()) or None)(rd.exchange_view(ex)))
        ok &= self.chk(step, f"{label}: Binance lists exactly the two new conditional orders, nothing else", listed,
                       f"listed {sorted(a.get('clientAlgoId') for a in rd.exchange_view(ex)['algo'])}")
        ok &= self.chk(step, f"{label}: our record shows both NEW, old ids kept in history, no restore pending",
                       leg["protect"] == dict(S="NEW", T="NEW") and set(old_ids.values()) <= set(leg.get("old_ids", [])) and not leg.get("restoring"),
                       f"protect {leg['protect']}, old_ids {leg.get('old_ids')}, restoring {leg.get('restoring')}")
        jr = {r["client_id"]: r for r in ex.journal.records}
        ok &= self.chk(step, f"{label}: journal holds an acknowledged record for each new id", all(jr.get(new[w], {}).get("status") == "ACK" for w in "ST"),
                       {new[w]: jr.get(new[w], {}).get("status") for w in "ST"})
        return bool(ok)

    # ------------------------------------------------------------------ step 2: cancel originals, restore full size with fresh ids
    def replace_full(self) -> bool:
        ex, leg = self.ex, self.leg
        self.say("2. replace (full size): cancel both original protective orders, then the real restore path with fresh ids")
        old = dict(S=leg["ids"]["S"], T=leg["ids"]["T"])
        self.tape.allowed = PROTECTION_ONLY
        n0 = self.tape.mark()
        res = {w: ex._cancel(leg, w) for w in "ST"}
        c = self.chk("replace", "both original protective orders cancelled", all(v == "cancelled" for v in res.values()), res)
        ok = ex._ensure_protection(leg, self.full)
        c &= self.chk("replace", "restore reports success", ok, f"writes: {self.tape.kinds_since(n0)}")
        c &= self.chk("replace", "no market entry or exit order was sent", not ({"entry", "exit"} & set(self.tape.kinds_since(n0))), self.tape.kinds_since(n0))
        c &= self.verify_protection("replace", "full size", old, self.full)
        return bool(c)

    # ------------------------------------------------------------------ step 3: reconcile as a fresh process would
    def reconcile_fresh(self, step: str, label: str, old_ids: dict) -> bool:
        self.say(f"3. reconcile ({label}): a fresh executor built from the files, every write blocked")
        tape = Tape()
        before = protected_files(self.settings.state_dir)
        e2 = build(self.settings, self.rules, self.guard, tape, write_blocked=True, transport=self.transport, sleep=self.sleep)
        leg = e2.legs.get(KEY)
        ok = self.chk(step, f"{label}: restarted executor loads the drill leg with the NEW ids",
                      leg is not None and leg["state"] in ("OPEN", "CLOSING") and FRESH_ID.match(leg["ids"]["S"]) and FRESH_ID.match(leg["ids"]["T"]),
                      f"{leg and leg['state']} {leg and leg['ids']}")
        if not leg:
            return False
        e2.resolve_unfinished_orders(self.ex._now())
        view = rd.exchange_view(e2)
        rec = e2.reconcile_and_repair(view["state"], self.ex._now())
        bad = [(f.kind, f.text) for f in rec.findings if f.severity in ("warn", "halt")]
        ok &= self.chk(step, f"{label}: reconciliation finds no warning (old cancelled ids are not reported, new ids are recognised)", rec.ok and not bad, bad or "no findings")
        ok &= self.chk(step, f"{label}: reconciliation sent nothing and tried to send nothing", not tape.writes, tape.writes)
        ok &= self.chk(step, f"{label}: the new ids are the ones Binance lists", sorted(a.get("clientAlgoId") for a in view["algo"]) == sorted([leg["ids"]["S"], leg["ids"]["T"]]),
                       sorted(a.get("clientAlgoId") for a in view["algo"]))
        ok &= self.chk(step, f"{label}: the old ids are not on Binance's active list", not ({a.get("clientAlgoId") for a in view["algo"]} & set(old_ids.values())), old_ids)
        ok &= self.chk(step, f"{label}: paper state, strategy records and production halt/alerts unchanged", protected_files(self.settings.state_dir) == before,
                       "protected files identical")
        return bool(ok)

    # ------------------------------------------------------------------ step 4: smaller size, then full size again
    def resize(self) -> bool:
        ex, leg = self.ex, self.leg
        half = self.rules[SYMBOL].qty_down(float(self.full / 2))
        self.say(f"4. resize: protection for {half} (smaller than the position), then back to {self.full}")
        ok = True
        for label, qty in (("smaller size", half), ("full size again", self.full)):
            old = dict(S=leg["ids"]["S"], T=leg["ids"]["T"])
            self.tape.allowed = PROTECTION_ONLY
            n0 = self.tape.mark()
            good = ex._ensure_protection(leg, qty)
            ok &= self.chk("resize", f"{label}: restore reports success", good, f"writes: {self.tape.kinds_since(n0)}")
            ok &= self.chk("resize", f"{label}: no market entry or exit order was sent", not ({"entry", "exit"} & set(self.tape.kinds_since(n0))), self.tape.kinds_since(n0))
            ok &= self.verify_protection("resize", label, old, qty)
        ok &= self.reconcile_fresh("resize", "after resize", old)
        return bool(ok)

    # ------------------------------------------------------------------ step 5: failed replacement
    def failure(self, wrong_stop: float) -> bool:
        ex, leg, guard = self.ex, self.leg, self.guard
        self.say(f"5. failed replacement: stop trigger deliberately on the wrong side ({wrong_stop}); the real failure handler runs")
        good_sl = leg["sl_price"]
        old = dict(S=leg["ids"]["S"], T=leg["ids"]["T"])
        self.tape.allowed = PROTECTION_ONLY
        n0 = self.tape.mark()
        res = {w: ex._cancel(leg, w) for w in "ST"}
        ok = self.chk("failure", "both protective orders cancelled (as the exit flow does before selling)", all(v == "cancelled" for v in res.values()), res)
        leg["state"], leg["sl_price"] = "CLOSING", wrong_stop
        ex._save()
        ex._exit_trouble(leg, self.ex._now(), "drill: simulated exit failure")
        kinds = self.tape.kinds_since(n0)
        ok &= self.chk("failure", "no market entry or exit order was sent by the failure handler", not ({"entry", "exit"} & set(kinds)), kinds)
        pos = self.position()
        if pos is not None and pos <= 1e-9:                                    # Binance ACCEPTED the wrong-side stop and it fired at once
            self.fired = True
            self.chk("failure", "NOTE: Binance accepted the wrong-side stop and it closed the position (protection-fired path)", True, f"position now {pos}")
            leg["sl_price"] = good_sl
            return bool(ok)
        s_state = self.status(leg["ids"]["S"])
        rejected = leg["protect"].get("S") == "MISSING"
        if not rejected:                                                       # accepted but still waiting: do not leave a wrong-side stop behind
            self.chk("failure", "NOTE: Binance accepted the wrong-side stop without firing it", True, f"status {s_state}; it is cancelled before going on")
            ex._cancel(leg, "S")
        else:
            ok &= self.chk("failure", "the replacement stop was REFUSED and recorded as MISSING", True, f"protect {leg['protect']}")
            al = guard.alerts().get(KEY, {}).get("text", "")
            ok &= self.chk("failure", "critical alert raised: protection could not be restored", "PROTECTION COULD NOT BE RESTORED" in al and "CRITICAL" in al, al[:160])
            h = guard.halted() or {}
            self.result["failure_evidence"] = dict(alert=al, halt=h)
            ok &= self.chk("failure", "the drill's own halt is active (source exit-failed)", h.get("source") == "exit-failed", h)
            ok &= self.chk("failure", "a retry is scheduled and the failure counted", bool(leg.get("next_try")) and leg.get("fails") == 1, f"next_try {leg.get('next_try')}, fails {leg.get('fails')}")
            ok &= self.chk("failure", "the dashboard row carries the alert", "CRITICAL" in str(ex.open_rows({SYMBOL: 0})[0].get("alert") if ex.open_rows({SYMBOL: 0}) else ""),
                           "open_rows alert")
        ok &= self.chk("failure", "the position is still open (nothing closed it)", (self.position() or 0) > 0, self.position())
        # --- recover: correct trigger, the next retry's restore
        leg["sl_price"] = good_sl
        ex._save()
        n1 = self.tape.mark()
        good = ex._ensure_protection(leg, self.full)
        ok &= self.chk("failure", "with the correct trigger the same code restores protection", good, f"writes: {self.tape.kinds_since(n1)}")
        ok &= self.chk("failure", "restore sent no market entry or exit order", not ({"entry", "exit"} & set(self.tape.kinds_since(n1))), self.tape.kinds_since(n1))
        ok &= self.verify_protection("failure", "after the failed attempt", old, self.full)
        return bool(ok)

    # ------------------------------------------------------------------ step 6 / cleanup
    def close(self, now: pd.Timestamp) -> bool:
        ex = self.ex
        self.say("6. close: the real exit flow")
        self.tape.allowed = None
        n0 = self.tape.mark()
        if KEY not in ex.legs:
            self.chk("close", "no drill leg left", True, "")
            return True
        ex.close_leg(dict(key=KEY, reason="test"), now)
        done = KEY not in ex.legs
        if not done:                                                           # one more pass (the demo is slow to show a flat position)
            self.sleep(3.0)
            ex._exit_leg(ex.legs[KEY], ex._now())
            done = KEY not in ex.legs
        ok = self.chk("close", "drill leg closed and recorded", done, f"writes: {self.tape.kinds_since(n0)}")
        if ex.trades and ex.trades[-1].get("key") == KEY:
            t = ex.trades[-1]
            self.result["trade"] = dict(entry=t["entry_price"], exit=t["exit_price"], gross=t["gross_pnl"], fees=t["fees"], net=t["net_pnl"],
                                        source=t["pnl_source"], reason=t["reason"], closed_by=t["closed_by"])
        return bool(ok)

    def final_flat(self) -> bool:
        st = first_trade.final_status(self.ex)
        self.result["final"] = st
        self.flat = not st["open_positions"] and st["open_orders"] == 0 and st["conditional_orders"] == 0
        return self.chk("final", "account is flat: no position, no open order, no conditional order", self.flat, st)

    # ------------------------------------------------------------------ the whole run
    def run(self, price: float, wrong_stop: float, now: pd.Timestamp) -> dict:
        before = protected_files(self.settings.state_dir)
        crashed = None
        try:
            if self.open(price, now):
                old0 = dict(self.result["original_ids"])
                self.replace_full()
                if not self.fired:
                    self.reconcile_fresh("reconcile", "after full-size replacement", old0)
                    self.resize()
                    self.failure(wrong_stop)
        except BaseException as e:  # noqa: BLE001  (Ctrl+C included: the position is closed in the cleanup below, then this is re-raised)
            crashed = e
            self.chk("run", "unexpected error during the drill", False, f"{type(e).__name__}: {str(e)[:200]}")
        finally:
            try:
                self.close(pd.Timestamp.now(tz="UTC"))
                if KEY in self.ex.legs:                                        # normal exit did not work: emergency close (market, own leg only)
                    self.say("   normal close did not finish: emergency close")
                    self.ex._emergency_close(self.ex.legs[KEY], pd.Timestamp.now(tz="UTC"), "replacement drill cleanup")
                self.final_flat()
            except BaseException as e2:  # noqa: BLE001
                self.chk("cleanup", "cleanup finished", False, f"{type(e2).__name__}: {str(e2)[:200]}; CHECK THE ACCOUNT BY HAND (status command)")
            if self.flat:
                self.result["cleanup_guard"] = self._clear_drill_guard()
        after = protected_files(self.settings.state_dir)
        self.chk("final", "paper state, strategy records, incident records, ARMED.json, production HALT/alerts untouched", before == after,
                 "; ".join(f"{k}: {before[k]} -> {after[k]}" for k in after if before[k] != after[k]) or "all identical")
        self.result.update(ok=all(c["ok"] for c in self.checks) and crashed is None, checks=self.checks, fired=self.fired,
                           writes=[w[0] for w in self.tape.writes], refused=self.tape.refused)
        if crashed is not None and not isinstance(crashed, Exception):
            raise crashed
        return self.result

    def _clear_drill_guard(self) -> dict:
        """The drill's own guard only: leave the evidence in its event log, then clear its halt and alerts so a later drill can start."""
        g = self.guard
        info = dict(halt=g.halted(), alerts=g.alerts())
        g.clear_critical(KEY)
        g.resume("replacement drill finished")
        return info


def status(ex: DemoExecutor, guard: SafetyGuard) -> dict:
    v = rd.exchange_view(ex)
    leg = ex.legs.get(KEY)
    return dict(leg=None if not leg else {k: leg.get(k) for k in ("state", "qty", "entry_price", "sl_price", "tp_price", "protect", "ids", "old_ids", "alert")},
                positions=v["positions"], conditional=[(a.get("clientAlgoId"), a.get("algoId"), a.get("triggerPrice")) for a in v["algo"]],
                open_orders=len(v["open_orders"]), drill_halt=guard.halted(), drill_alerts=guard.alerts())


def cleanup(ex: DemoExecutor, now: pd.Timestamp, say=print) -> dict:
    """Close a leftover drill leg (after a killed run). Needs the same explicit approval flag as the other order-sending commands."""
    if KEY not in ex.legs:
        say("   no drill leg on file")
        return dict(had_leg=False)
    ex.close_leg(dict(key=KEY, reason="test"), now)
    return dict(had_leg=True, closed=KEY not in ex.legs)


