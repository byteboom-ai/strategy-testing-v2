"""Emergency stop, loss protection and restart recovery checks for demo execution.

No orders are sent from here. A HALT only stops NEW entries (exits, stop-losses and the 4-24h rules keep working). The halt lives in
one file (state_v2/HALT.json) that is re-read every cycle, so:  the command-line tool works even if the dashboard hangs, a halt
survives restarts, and only a deliberate `resume` command clears it (the day's loss baseline is kept; dropping it is a separate option). Two exceptions clear themselves once the problem is gone:
a reconciliation halt (after several clean comparisons in a row) and a connection halt (after the account has been reachable
again for a while). Loss-limit, margin, order-error, unknown-order, exit-failed, protection, unexplained, start-up, system and manual halts
always need a person ("unexplained": the executor found a trade of ours that is gone from the exchange, or smaller there, with no order
that explains it). When one of those is raised while a self-clearing halt is in place, it REPLACES that halt (the earlier reason is kept inside
it): otherwise the earlier halt would clear itself later and take the reason that needs a person with it.

Automatic halts: daily loss >= limit (default 2% of futures equity), reconciliation finding that needs a human, repeated order
errors, the demo FUTURES account unreadable for too long (a working spot connection does not count), free margin too low.
"""
from __future__ import annotations

import json
import re
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd
from src.live.fsutil import replace_with_retry

log = logging.getLogger("live.safety")

HALT_FILE = "HALT.json"
STATE_FILE = "safety_state.json"
EVENT_FILE = "safety_events.json"
_ID_TAIL = r"\d{0,3}-\d{1,2}-[A-Z0-9]{2,10}-[LS]-\d{8}-V2$"   # Version 2's marker at the end: Version 1's ids do not match
OUR_ID = re.compile("^[ESX]" + _ID_TAIL)         # E entry, S stop-loss, X exit; later ones carry a counter (exit retry X2-, restored stop S2-)
PROTECTIVE_ID = re.compile("^S" + _ID_TAIL)
ALERT_FILE = "safety_alerts.json"
CLEAN_CHECKS_TO_RESUME = 3      # reconciliation halt: this many clean comparisons in a row (each a separate exchange reading)
AUTO_RESUME_AFTER_S = 120.0     # ... and at least this long after the halt; a connection halt: reachable again for this long
CONNECTED_GAP_S = 120.0         # the last good reading is at most this old = the account is reachable now
SELF_CLEARING = ("reconcile", "connection")      # halts that clear themselves once their cause is gone. Every other halt needs a person


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    replace_with_retry(tmp, path)


def _read(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception:  # noqa: BLE001  (a damaged file must not silently clear a halt: callers treat it as halted)
        return None


class SafetyGuard:
    def __init__(self, state_dir: Path, loss_limit: float = 0.02, max_order_errors: int = 3, max_disconnect_s: float = 600.0,
                 min_free_margin_ratio: float = 0.05, clock=None):
        self.dir = Path(state_dir)
        self.loss_limit, self.max_order_errors = loss_limit, max_order_errors
        self.max_disconnect_s, self.min_free = max_disconnect_s, min_free_margin_ratio
        self.clock = clock or _now
        self.order_errors = 0
        self.started = self.clock()
        self.loss_today: float | None = None
        self.on_event = None                         # called with each safety event (after it is on disk)
        self._clean, self._clean_seen = 0, None      # clean comparisons since a reconciliation halt
        self._conn_ok_since = None                   # since when the account is reachable again after a connection halt

    # ------------------------------------------------------------------ halt file
    @property
    def halt_path(self) -> Path:
        return self.dir / HALT_FILE

    def halted(self) -> dict | None:
        """The halt record, or None. A halt file that cannot be read counts as halted (fail safe)."""
        if not self.halt_path.exists():
            return None
        h = _read(self.halt_path, None)
        return h if isinstance(h, dict) else dict(reason="halt file unreadable (treated as halted)", source="system", time=None)

    def halt(self, reason: str, source: str = "auto") -> bool:
        """Create the halt (the FIRST reason is kept). One exception: a halt that needs a person replaces one that clears itself, and keeps
        the earlier reason inside it. Without that, a close-all or a stop-loss alarm raised during a reconciliation or connection halt
        would be cleared automatically a little later. Returns True if this call created the halt or made it one that needs a person."""
        if self.halt_path.exists():
            h = _read(self.halt_path, None)
            if not isinstance(h, dict) or h.get("source") not in SELF_CLEARING or source in SELF_CLEARING:
                return False
            earlier = dict(reason=h.get("reason"), source=h.get("source"), time=h.get("time"))
            _write(self.halt_path, dict(reason=reason, source=source, time=self.clock().isoformat(), earlier=earlier))
            self._event("halt", f"{source}: {reason} (needs a person; it replaces the '{earlier['source']}' halt, which could have cleared itself)")
            log.error("TRADING HALTED (%s, replaces the self-clearing '%s' halt): %s", source, earlier["source"], reason)
            return True
        _write(self.halt_path, dict(reason=reason, source=source, time=self.clock().isoformat()))
        self._event("halt", f"{source}: {reason}")
        log.error("TRADING HALTED (%s): %s", source, reason)
        return True

    # ------------------------------------------------------------------ critical alerts (a position that needs attention NOW)
    def critical(self, key: str, text: str) -> None:
        """Raise (or refresh) a critical alert for one position and make sure trading is halted. Shown on the dashboard until cleared."""
        self.halt(text, "exit-failed")                                    # no-op when a halt that needs a person exists (the first reason is kept)
        al = _read(self.dir / ALERT_FILE, {}) or {}
        if (al.get(key) or {}).get("text") != text:
            al[key] = dict(text=text, time=self.clock().isoformat())
            _write(self.dir / ALERT_FILE, al)
            self._event("CRITICAL", f"{key}: {text}")
        log.critical("CRITICAL %s: %s", key, text)

    def clear_critical(self, key: str) -> None:
        al = _read(self.dir / ALERT_FILE, {}) or {}
        if key in al:
            al.pop(key)
            _write(self.dir / ALERT_FILE, al)
            self._event("alert-cleared", f"{key}: resolved (the halt itself stays until a person resumes)")

    def alerts(self) -> dict:
        return _read(self.dir / ALERT_FILE, {}) or {}

    def resume(self, by: str = "manual", reset_loss_baseline: bool = False) -> bool:
        """Clear the halt. Today's loss baseline is KEPT: the daily limit counts the whole day's loss, so after a loss-limit halt the next
        equity reading halts again unless the account has recovered. reset_loss_baseline=True is the separate, deliberate step that
        accepts today's loss: the next reading becomes the new baseline, and that is written into the safety events."""
        had = self.halt_path.exists()
        if had:
            self.halt_path.unlink()
        self.order_errors = 0
        self._event("resume", f"{by}: halt cleared")
        if reset_loss_baseline:
            st = _read(self.dir / STATE_FILE, {}) or {}
            old = st.pop("start_equity", None)
            st["resets"] = [*(st.get("resets") or []), dict(time=self.clock().isoformat(), by=by, old_start_equity=old)]
            _write(self.dir / STATE_FILE, st)
            self._event("loss-baseline-reset", f"{by}: today's loss baseline ({'none' if old is None else format(old, ',.2f')}) was dropped on request; "
                                               "the next equity reading becomes the new baseline")
            log.warning("daily loss baseline reset by %s (was %s)", by, old)
        return had

    def _auto_resume(self, why: str) -> None:
        """Clear a halt whose cause is gone. Unlike a manual resume, the order-error streak is kept."""
        if self.alerts():                                                   # a position still needs attention: a person decides
            return
        if self.halt_path.exists():
            self.halt_path.unlink()
            self._event("resume", f"auto: {why}")
            log.warning("trading resumed automatically: %s", why)
        self._clean, self._conn_ok_since = 0, None

    def _halt_age_s(self, h: dict) -> float:
        try:
            return (self.clock() - pd.Timestamp(h["time"])).total_seconds()
        except Exception:  # noqa: BLE001  (no usable time: treat as just halted)
            return 0.0

    def note(self, kind: str, text: str) -> None:
        """Write something into the safety events that a person should be able to find later. It halts nothing."""
        self._event(kind, text)

    def _event(self, kind: str, text: str) -> None:
        ev = _read(self.dir / EVENT_FILE, []) or []
        ev.append(dict(time=self.clock().isoformat(), kind=kind, text=text))
        _write(self.dir / EVENT_FILE, ev[-300:])
        if self.on_event:
            self.on_event(ev[-1])

    def events(self) -> list:
        return _read(self.dir / EVENT_FILE, []) or []

    # ------------------------------------------------------------------ automatic checks (each can only halt, never trade)
    def check_equity(self, equity: float | None) -> None:
        """Daily loss protection: halt when equity falls `loss_limit` below the first reading of the UTC day."""
        if equity is None or equity <= 0:
            self.loss_today = None
            return
        today = self.clock().strftime("%Y-%m-%d")
        sp = self.dir / STATE_FILE
        st = _read(sp, {}) or {}
        if st.get("day") != today:                                         # a new day: a new baseline, and yesterday's resets are history
            st = dict(day=today, start_equity=float(equity), first_equity=float(equity))
            _write(sp, st)
        elif not st.get("start_equity"):                                   # after a deliberate reset: the day's first reading is kept beside it
            st.update(start_equity=float(equity), first_equity=st.get("first_equity") or float(equity))
            _write(sp, st)
        start = float(st["start_equity"])
        self.loss_today = (start - equity) / start
        if self.loss_today >= self.loss_limit - 1e-12:
            self.halt(f"daily loss {self.loss_today:.2%} reached the {self.loss_limit:.0%} limit "
                      f"(equity {equity:,.2f} vs {start:,.2f} at start of day)", "loss-limit")

    def check_margin(self, available: float | None, equity: float | None) -> None:
        if available is None or not equity or equity <= 0:
            return
        if available / equity < self.min_free:
            self.halt(f"free margin {available:,.2f} is below {self.min_free:.0%} of equity {equity:,.2f}", "margin")

    def check_connection(self, last_ok_ts: float | None) -> None:
        """last_ok_ts: when the futures balance, positions and orders were last read in full (None = never since this start)."""
        ref = last_ok_ts if last_ok_ts else self.started.timestamp()
        gap = self.clock().timestamp() - ref
        if gap > self.max_disconnect_s:
            self.halt(f"demo futures account (balance, positions, orders) not readable for {gap / 60:.0f} min", "connection")
        h = self.halted()
        if not h or h.get("source") != "connection" or gap > CONNECTED_GAP_S:
            self._conn_ok_since = None
            return
        now = self.clock()
        self._conn_ok_since = self._conn_ok_since or now
        if (now - self._conn_ok_since).total_seconds() >= AUTO_RESUME_AFTER_S:
            self._auto_resume(f"demo futures account readable again for {AUTO_RESUME_AFTER_S / 60:.0f} min")

    def record_order_result(self, ok: bool) -> None:
        self.order_errors = 0 if ok else self.order_errors + 1
        if self.order_errors >= self.max_order_errors:
            self.halt(f"{self.order_errors} order errors in a row", "order-errors")

    def check_reconciliation(self, rec: "Reconciliation") -> None:
        if rec.halt:
            self._clean = 0
            self.halt("reconciliation: " + "; ".join(f.text for f in rec.findings if f.severity == "halt")[:300], "reconcile")
            return
        if any(f.kind == "stop_settling" for f in rec.findings):             # part of the comparison was skipped: it proves nothing
            self._clean = 0
            return
        h = self.halted()
        if not h or h.get("source") != "reconcile":
            self._clean = 0
            return
        if rec.checked_at and rec.checked_at == self._clean_seen:           # the same comparison reported twice counts once
            return
        self._clean_seen = rec.checked_at
        self._clean += 1
        if self._clean >= CLEAN_CHECKS_TO_RESUME and self._halt_age_s(h) >= AUTO_RESUME_AFTER_S:
            self._auto_resume(f"exchange matched our records in {self._clean} checks in a row")

    # ------------------------------------------------------------------ for the dashboard
    def view(self, rec: "Reconciliation | None" = None) -> dict:
        st = _read(self.dir / STATE_FILE, {}) or {}
        return dict(enabled=True, halted=self.halted(), loss_limit_pct=self.loss_limit * 100, baseline_resets_today=len(st.get("resets") or []),
                    first_equity_today=st.get("first_equity"), start_equity=st.get("start_equity"), loss_today_pct=None if self.loss_today is None else round(self.loss_today * 100, 3),
                    alerts=self.alerts(), reconcile=None if rec is None else rec.view())


# ====================================================================== restart recovery: ledger vs exchange
@dataclass
class Finding:
    kind: str
    severity: str            # "info" | "warn" | "halt"
    text: str
    action: str = ""         # what the executor would do (the executor, not this module, carries it out)
    data: dict = field(default_factory=dict)     # machine-readable details (position key, which protective order ...)


@dataclass
class Reconciliation:
    findings: list = field(default_factory=list)
    mode: str = ""
    checked_at: str = ""

    @property
    def halt(self) -> bool:
        return any(f.severity == "halt" for f in self.findings)

    @property
    def ok(self) -> bool:
        return not any(f.severity in ("warn", "halt") for f in self.findings)

    def view(self) -> dict:
        return dict(ok=self.ok, halt=self.halt, mode=self.mode, checked_at=self.checked_at,
                    findings=[dict(kind=f.kind, severity=f.severity, text=f.text, action=f.action) for f in self.findings])


def reconcile(legs: dict, ex: dict, expect_on_exchange: bool, tolerance_steps: dict | None = None, now=None,
              known_ids: set | None = None, unsettled: set | None = None) -> Reconciliation:
    """Compare the program's own legs with the exchange.

    legs: position key -> dict(symbol, pside, qty still open (str/float), ids{E,S,X}, also = further stop ids it owns, and optionally
          sl = the stop price on record and moving = True while its stop is being moved or put back: then quantity and price are not compared);
    ex: dict(positions {(symbol, pside): qty}, algo [dict(clientAlgoId, symbol, positionSide)], open_orders [..]).
    unsettled: (symbol, pside) sides where one of our stops has just fired, so this reading and our records are from different moments.
    expect_on_exchange=False (dry run): the legs are hypothetical, so they are NOT compared; only unexpected exchange state is reported.
    known_ids: every client id in our own records. An order that is not V2's, or that looks like V2's but was never recorded, halts trading.
    """
    r = Reconciliation(mode="live comparison" if expect_on_exchange else "dry run: nothing is expected on the exchange",
                       checked_at=(now or _now()).isoformat())
    pos = {k: float(v) for k, v in ex.get("positions", {}).items() if abs(float(v)) > 0}
    algo = {a.get("clientAlgoId"): a for a in ex.get("algo", []) if a.get("clientAlgoId")}
    algo_other = [a for a in ex.get("algo", []) if not a.get("clientAlgoId")]
    sev_pos = "halt" if expect_on_exchange else "warn"
    unsettled = unsettled or set()
    if expect_on_exchange:
        want: dict[tuple, float] = {}
        for key, lg in legs.items():
            k = (lg["symbol"], lg["pside"])
            want[k] = want.get(k, 0.0) + float(lg["qty"])
        tol = tolerance_steps or {}
        for k in sorted(unsettled):
            r.findings.append(Finding("stop_settling", "warn", f"{k[0]} {k[1]}: a stop-loss has just fired; compared again at the next reading",
                                      "none: wait for the next reading"))
        for k in sorted((set(want) | set(pos)) - unsettled):
            w, h = want.get(k, 0.0), pos.get(k, 0.0)
            k_ = k
            if w and not h:
                r.findings.append(Finding("missing_position", "warn", f"{k[0]} {k[1]}: expected {w:g} but the exchange has none "
                                          "(closed on the exchange while we were away?)", "look up the fills and record the exit",
                                          {"symbol": k_[0], "pside": k_[1]}))
            elif h and not w:
                r.findings.append(Finding("orphan_position", "halt", f"{k[0]} {k[1]}: exchange holds {h:g} that this program did not open",
                                          "none: a human decides (never auto-closed)"))
            elif abs(w - h) > tol.get(k[0], 1e-9):
                r.findings.append(Finding("quantity_mismatch", "halt", f"{k[0]} {k[1]}: expected {w:g}, exchange has {h:g}",
                                          "none: a human decides"))
        for key, lg in legs.items():
            side, sid = (lg["symbol"], lg["pside"]), lg["ids"]["S"]
            if side not in pos or side in unsettled or float(lg["qty"]) <= 0:
                continue
            if sid not in algo:
                r.findings.append(Finding("missing_protection", "warn", f"{key} {lg['symbol']}: stop-loss order {sid} is not open",
                                          "find out what it did; replace it only if it never fired", {"leg": key}))
                continue
            if lg.get("moving"):
                continue
            q, tp = _num_or_none(algo[sid].get("quantity")), _num_or_none(algo[sid].get("triggerPrice"))
            if q is not None and abs(q - float(lg["qty"])) > 1e-9:           # too much could sell another strategy's share; too little leaves a part open
                r.findings.append(Finding("wrong_protection_size", "warn", f"{key} {lg['symbol']}: its stop-loss {sid} is for {q:g} but {float(lg['qty']):g} is open",
                                          "replace it by one of the right size (cancel first)", {"leg": key}))
            sl = _num_or_none(lg.get("sl"))
            if tp is not None and sl is not None and abs(tp - sl) > 1e-9 * max(abs(sl), 1.0):
                r.findings.append(Finding("wrong_protection_price", "halt", f"{key} {lg['symbol']}: its stop-loss {sid} is at {tp:g} on Binance but "
                                          f"{sl:g} in the records", "none: a human decides", {"leg": key}))
        mine = {i for lg in legs.values() for i in (lg["ids"]["S"], *(lg.get("also") or ()))}
        for cid, a in algo.items():
            if PROTECTIVE_ID.match(cid) and cid not in mine and (known_ids is None or cid in known_ids):
                r.findings.append(Finding("orphan_protection", "warn", f"stop-loss order {cid} belongs to no open trade",
                                          "cancel it (own orders only)", {"cid": cid, "symbol": a.get("symbol"), "pside": a.get("positionSide")}))
    else:
        for (sym, side), q in sorted(pos.items()):
            r.findings.append(Finding("unexpected_position", sev_pos, f"{sym} {side}: exchange holds {q:g} (dry run places no orders)"))
        for cid in algo:
            if OUR_ID.match(cid):
                r.findings.append(Finding("unexpected_order", "warn", f"conditional order {cid} is open (dry run places no orders)"))
    def foreign(cid):
        return not OUR_ID.match(cid or "") or (known_ids is not None and cid not in known_ids)

    others = [c for c in algo if foreign(c)]
    if others or algo_other:
        r.findings.append(Finding("foreign_orders", "halt" if expect_on_exchange else "info",
                                  f"{len(others) + len(algo_other)} conditional order(s) not created by this program: {', '.join(others[:5]) or 'no id'}",
                                  "none: a human decides (never cancelled)"))
    for o in ex.get("open_orders", []):
        bad = expect_on_exchange and foreign(o.get("clientOrderId"))
        r.findings.append(Finding("foreign_orders" if bad else "open_order", "halt" if bad else "warn" if expect_on_exchange else "info",
                                  f"open order {o.get('clientOrderId', '?')} on {o.get('symbol', '?')}" + (" was not created by this program" if bad else "")))
    return r


def _num_or_none(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f > 0 else None


def parse_exchange_state(position_risk: list, algo_orders: list, open_orders: list) -> dict:
    """Tolerant parse of Binance responses (hedge mode: one row per symbol and positionSide)."""
    pos, unreal, unknown = {}, 0.0, False
    for p in position_risk or []:
        try:
            q = abs(float(p.get("positionAmt", 0)))
        except (TypeError, ValueError):
            continue
        if q > 0:
            pos[(p.get("symbol"), p.get("positionSide", "BOTH"))] = q
            if (p.get("marginAsset") or "USDT") == "USDT":       # the open profit or loss of this position, as Binance states it
                try:
                    unreal += float(p["unRealizedProfit"])
                except (KeyError, TypeError, ValueError):
                    unknown = True
    algo = [dict(clientAlgoId=a.get("clientAlgoId"), symbol=a.get("symbol"), positionSide=a.get("positionSide"), quantity=a.get("quantity"),
                 triggerPrice=a.get("triggerPrice")) for a in algo_orders or []]
    oo = [dict(clientOrderId=o.get("clientOrderId"), symbol=o.get("symbol")) for o in open_orders or []]
    # unrealized: the open profit and loss of ALL USDT positions together, or None when Binance did not state it for one of them. The balance
    # answer cannot give this: its figure (crossUnPnl) leaves out every ISOLATED position, and V2 trades isolated.
    return dict(positions=pos, algo=algo, open_orders=oo, unrealized=None if unknown else unreal)


def flatten_plan(ex: dict) -> list[dict]:
    """The orders an emergency 'close everything' WOULD need (plan only; this version has no order-sending code)."""
    plan = []
    for a in ex.get("algo", []):
        cid = a.get("clientAlgoId") or ""
        if OUR_ID.match(cid):
            plan.append(dict(action="cancel_conditional", symbol=a.get("symbol"), clientAlgoId=cid))
    for (sym, side), q in sorted(ex.get("positions", {}).items()):
        plan.append(dict(action="close_position_market", symbol=sym, side="SELL" if side == "LONG" else "BUY", positionSide=side,
                         quantity=q))
    return plan
