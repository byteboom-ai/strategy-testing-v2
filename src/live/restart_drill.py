"""Restart-recovery drill (Binance DEMO only): does the EXISTING recovery code find a running position and its protection again?

Three separate program runs (scripts/restart_drill.py), so the "restart" is a real one - a new process that knows nothing but the files:
  open     one tiny BTCUSDT long with stop-loss + take-profit (same executor code as the strategies), confirmed on the exchange, then the
           program ENDS and leaves the position open (this is the "program stopped" moment);
  recover  a fresh executor loads its files and runs the real recovery (resolve_unfinished_orders + reconcile_and_repair), twice (two
           restarts in a row), with every order-sending call BLOCKED: if recovery needs to send anything, that is reported as a failure;
  close    cancels the protection, closes the position, checks the account is flat.

Isolation: its own folder (state/demo_exec_drill/), its own strategy id (99, so its client order ids can never collide with a strategy's
or the first test trades'), its own Book. It never imports a strategy or the engine, and the recovery phase checks that the paper state,
the strategy execution records and the incident records are byte-for-byte unchanged.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pandas as pd

from . import first_trade
from .executor import DemoExecutor
from .orders import ExecutionDisabled, OrderClient
from .safety import parse_exchange_state

DRILL_SID, DRILL_COIN, DRILL_KEY, DRILL_FOLDER = 99, "BTC", "99:BTC", "demo_exec_drill"
SYMBOL = "BTCUSDT"


def drill_folder(state_dir: Path) -> Path:
    return Path(state_dir) / DRILL_FOLDER


def build(settings, rules, guard, write_blocked: bool = False, transport=None, sleep=None):
    """A fresh executor on the drill folder (it loads whatever the files say - that IS the restart).
    write_blocked=True: the order client refuses every write; the attempts are collected in the returned list."""
    from ..config import ExecConfig as _Cfg

    attempts: list = []

    def blocked(kind, params):
        attempts.append((kind, params.get("symbol"), params.get("clientOrderId") or params.get("newClientOrderId") or params.get("clientAlgoId")))
        raise ExecutionDisabled("restart drill: the recovery phase is write-protected")

    def factory(gate):
        return OrderClient(settings, blocked if write_blocked else gate, transport=transport)

    kw = {} if sleep is None else dict(sleep=sleep)
    ex = DemoExecutor(drill_folder(settings.state_dir), _Cfg(), rules, factory, settings.state_dir, guard, **kw)
    return ex, attempts


# ---------------------------------------------------------------------- read-only looks at the exchange
def exchange_view(ex: DemoExecutor) -> dict:
    """Positions, conditional orders and open orders as Binance Demo shows them now (GET only)."""
    rows = ex.client._signed("futures", "/fapi/v3/positionRisk")
    algo = ex.client._signed("futures", "/fapi/v1/openAlgoOrders")
    oo = ex.client._signed("futures", "/fapi/v1/openOrders")
    return dict(rows=rows, algo=algo, open_orders=oo,
                positions=[(r["symbol"], r.get("positionSide"), float(r["positionAmt"])) for r in rows if float(r["positionAmt"]) != 0],
                state=parse_exchange_state(rows, algo, oo))


def preflight(ex: DemoExecutor, guard) -> list[str]:
    """Reasons the drill must NOT start (empty = clean): anything open on the account, a halt, a leftover drill leg."""
    out = []
    v = exchange_view(ex)
    if v["positions"]:
        out.append(f"account is not flat: {v['positions']}")
    if v["algo"]:
        out.append(f"{len(v['algo'])} conditional order(s) already exist")
    if v["open_orders"]:
        out.append(f"{len(v['open_orders'])} open order(s) already exist")
    if guard.halted():
        out.append("trading is halted: " + str(guard.halted().get("reason")))
    if DRILL_KEY in ex.legs:
        out.append(f"a drill leg already exists ({ex.legs[DRILL_KEY]['state']})")
    return out


# ---------------------------------------------------------------------- fingerprints of everything the drill must not touch
def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()[:16] if p.exists() else "absent"


def protected_files(state_dir: Path) -> dict:
    state_dir = Path(state_dir)
    names = [state_dir / "live_state.json", state_dir / "demo_exec" / "exec_legs.json", state_dir / "demo_exec" / "exec_journal.json",
             state_dir / "demo_exec" / "exec_book.json", state_dir / "demo_exec" / "corrections.json", state_dir / "ARMED.json"]
    return {p.relative_to(state_dir).as_posix(): _sha(p) for p in names}


def _journal_view(ex: DemoExecutor) -> list:
    return [(r.get("client_id"), r.get("status"), (r.get("response") or {}).get("algoId")) for r in ex.journal.records]


# ---------------------------------------------------------------------- phase 1: open
def open_phase(ex: DemoExecutor, guard, price: float, now: pd.Timestamp, sleep, say=print) -> dict:
    """Entry + SL/TP (same code as the strategies), both protective orders confirmed on Binance, then STOP (position stays open)."""
    pl = first_trade.plan(ex, price)
    p = dict(key=DRILL_KEY, sid=DRILL_SID, name="Restart drill", coin=DRILL_COIN, dir=1, side="long", entry_price=price,
             notional=pl["notional"], sl=pl["sl"], tp=pl["tp"], carry=False, manual=True, entry_time=now.isoformat(),
             entry_key=f"{DRILL_SID}:{DRILL_COIN}:1:{now.floor('1h').isoformat()}")
    out = dict(plan=pl)
    say(f"1. entry: BUY LONG {pl['qty']} {SYMBOL} (~{pl['notional']} USDT), stop {pl['sl']} / target {pl['tp']} from the real fill")
    try:
        opened = ex.open_leg(p, now)
    except BaseException as e:  # noqa: BLE001  (anything at all after the order may have gone out: close it, then re-raise)
        leg = ex.legs.get(DRILL_KEY)
        if leg is not None:
            ex._emergency_close(leg, pd.Timestamp.now(tz="UTC"), f"{type(e).__name__} during the drill entry")
        raise
    leg = ex.legs.get(DRILL_KEY)
    out["opened"] = bool(opened and leg and leg["state"] == "OPEN")
    if not out["opened"]:
        out.update(aborted=True, closed=DRILL_KEY not in ex.legs)
        say("   entry did NOT complete safely:", (leg or {}).get("state", "no leg left"), "| halted:", bool(guard.halted()))
        return out
    try:
        out["verify"] = first_trade.verify_on_exchange(ex, leg, sleep)
    except BaseException:  # noqa: BLE001
        ex._emergency_close(leg, pd.Timestamp.now(tz="UTC"), "drill: verification interrupted")
        raise
    if not out["verify"]["ok"]:
        say("   NOT CONFIRMED on Binance Demo:", out["verify"]["problems"], "-> emergency close and halt")
        ex._abort_leg(leg, pd.Timestamp.now(tz="UTC"), "drill: position/SL/TP not confirmed on exchange (" + "; ".join(out["verify"]["problems"]) + ")")
        out.update(aborted=True, closed=DRILL_KEY not in ex.legs)
        return out
    v = out["verify"]
    say(f"   CONFIRMED on Binance Demo: position {v['position_qty']} BTC LONG; stop {v['sl']['status']} (algoId {v['sl']['algo_id']}), "
        f"target {v['tp']['status']} (algoId {v['tp']['algo_id']})")
    out["leg"] = {k: leg[k] for k in ("key", "state", "qty", "entry_price", "sl_price", "tp_price", "ids", "protect", "entry_order_id")}
    out["protected_files"] = protected_files(ex.state_dir)
    return out


# ---------------------------------------------------------------------- phase 2: recover (twice), writes blocked
def _check(checks: list, name: str, ok: bool, detail: str = "") -> bool:
    checks.append(dict(name=name, ok=bool(ok), detail=detail))
    return bool(ok)


def recover_once(settings, rules, guard, now, transport=None, sleep=None) -> dict:
    """One simulated restart: build a NEW executor from the files, run the real recovery, and check everything."""
    checks: list = []
    files_before = protected_files(settings.state_dir)
    halted_before = bool(guard.halted())
    ex, attempts = build(settings, rules, guard, write_blocked=True, transport=transport, sleep=sleep)
    leg0 = json.loads(json.dumps(ex.legs.get(DRILL_KEY))) if DRILL_KEY in ex.legs else None
    journal0, nlegs0, book0 = _journal_view(ex), len(ex.legs), sorted(ex.book.positions)
    out = dict(checks=checks, attempts=attempts)
    if not _check(checks, "the restarted program finds its position record on disk", leg0 is not None and leg0["state"] == "OPEN",
                  f"leg state {leg0 and leg0['state']}"):
        out["ok"] = False
        return out
    ex.resolve_unfinished_orders(now)                                   # (1) settle anything half-sent (nothing expected)
    view = exchange_view(ex)
    rec = ex.reconcile_and_repair(view["state"], now)                  # (2) compare with Binance and repair what is safe
    bad = [f.text for f in rec.findings if f.severity in ("warn", "halt")]
    _check(checks, "recovery check against Binance: no warning, nothing to repair", rec.ok and not bad, "; ".join(bad) or "no findings")
    qty = float(leg0["qty"])
    mine = [(s, side, q) for s, side, q in view["positions"]]
    _check(checks, "Binance shows exactly this one position, same size", mine == [(SYMBOL, "LONG", qty)], f"exchange {mine}, record {qty}")
    algo = {a.get("clientAlgoId"): a for a in view["algo"]}
    sid_, tid_ = leg0["ids"]["S"], leg0["ids"]["T"]
    _check(checks, "exactly one stop-loss and one take-profit are active on Binance (no duplicates, nothing else)",
           sorted(algo) == sorted([sid_, tid_]) and len(view["algo"]) == 2, f"conditional orders on exchange: {sorted(algo)}")
    jr = {r["client_id"]: r for r in ex.journal.records}
    same_ids = all(str((jr.get(c, {}).get("response") or {}).get("algoId")) == str(algo.get(c, {}).get("algoId")) for c in (sid_, tid_))
    _check(checks, "the protective orders are the very same ones placed before the restart (same algoIds)", same_ids and bool(algo),
           f"SL {algo.get(sid_, {}).get('algoId')}, TP {algo.get(tid_, {}).get('algoId')}")
    trig_ok = (float(algo.get(sid_, {}).get("triggerPrice", 0)) == float(leg0["sl_price"])
               and float(algo.get(tid_, {}).get("triggerPrice", 0)) == float(leg0["tp_price"]))
    _check(checks, "stop and target prices are unchanged", trig_ok, f"SL {leg0['sl_price']}, TP {leg0['tp_price']}")
    _check(checks, "no open (non-conditional) orders on the account", not view["open_orders"], f"{len(view['open_orders'])} open")
    # (3) the same signal presented again after the restart must not open a second position
    p = dict(leg0["book_pos"])
    again = ex.open_leg(p, now)
    _check(checks, "the same entry signal presented again does NOT open a second position", again is True and len(ex.legs) == nlegs0
           and _journal_view(ex) == journal0, f"legs {len(ex.legs)} (was {nlegs0}), journal records {len(ex.journal.records)} (was {len(journal0)})")
    _check(checks, "recovery sent (or tried to send) NO order", not attempts, f"{len(attempts)} attempt(s): {attempts}")
    _check(checks, "order journal unchanged (no new or altered order records)", _journal_view(ex) == journal0, f"{len(ex.journal.records)} records")
    leg1 = ex.legs.get(DRILL_KEY) or {}
    _check(checks, "position record unchanged (still OPEN, same size, both protections still NEW)",
           leg1.get("state") == "OPEN" and leg1.get("qty") == leg0["qty"] and leg1.get("protect") == leg0["protect"], f"{leg1.get('state')} {leg1.get('protect')}")
    _check(checks, "the strategy Book is untouched (no position added or removed)", sorted(ex.book.positions) == book0 == [], f"book positions: {sorted(ex.book.positions)}")
    files_after = protected_files(settings.state_dir)
    _check(checks, "paper state, strategy execution records and incident records unchanged (file fingerprints)", files_after == files_before,
           "; ".join(f"{k}: {files_before[k]} -> {files_after[k]}" for k in files_after if files_after[k] != files_before[k]) or "all identical")
    _check(checks, "trading is not halted by the recovery", not guard.halted() and not halted_before, str(guard.halted() or "not halted"))
    out["ok"] = all(c["ok"] for c in checks)
    out["findings"] = [dict(kind=f.kind, severity=f.severity, text=f.text) for f in rec.findings]
    return out


def recover_phase(settings, rules, guard, now, transport=None, sleep=None, say=print) -> dict:
    rounds = []
    for i in (1, 2):                                                    # restart #1, then restart #2 straight after
        r = recover_once(settings, rules, guard, now, transport=transport, sleep=sleep)
        say(f"-- simulated restart #{i}: {'ALL CHECKS PASSED' if r['ok'] else 'FAILED'}")
        for c in r["checks"]:
            say(f"   [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}  ({c['detail']})")
        rounds.append(r)
    return dict(ok=all(r["ok"] for r in rounds), rounds=rounds)


# ---------------------------------------------------------------------- phase 3: close
def close_phase(ex: DemoExecutor, now: pd.Timestamp, say=print) -> dict:
    out = dict(had_leg=DRILL_KEY in ex.legs)
    if not out["had_leg"]:
        say("   no drill leg on file: nothing to close here (check `status` for what is on the exchange)")
        return out
    say("closing: cancel stop and target, then market exit")
    ex.close_leg(dict(key=DRILL_KEY, reason="test"), now)
    out["closed"] = DRILL_KEY not in ex.legs
    out["trade"] = ex.trades[-1] if ex.trades else None
    if out["trade"]:
        t = out["trade"]
        say(f"   closed at {t['exit_price']}: gross {t['gross_pnl']}, fees {t['fees']}, net {t['net_pnl']} ({t['pnl_source']})")
    return out
