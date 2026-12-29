"""Demo order execution: turns the Book's decisions into real orders on the Binance DEMO futures account.

DISABLED BY DEFAULT. Orders can only be sent when ALL of these hold: EXECUTION_MODE=demo, BINANCE_TRADING_MODE=demo, the demo
hosts, an arm file (state/ARMED.json, created by `scripts/arm_execution.py`) naming the allowed symbols and size caps, and (for
entries) no halt. Exits, cancels and protection are NOT blocked by a halt: a halt must never leave a position unmanaged.

Per leg (one strategy x coin):  write-ahead journal -> MARKET entry -> read the fill -> SL + TP placed from the REAL fill price,
as conditional orders with the filled quantity -> later: cancel SL/TP, MARKET exit (4h/24h/signal rules come from the Book;
an exchange-side SL/TP that fired is detected and recorded). Duplicate protection: deterministic client ids + a journal that is
written BEFORE every send and refuses an id it has seen; after an unknown outcome the order is looked up by its client id,
never blindly re-sent. All state is in files in its own folder (separate from the paper state).
"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

import pandas as pd

from .book import Book
from .execution import Journal, SymbolRules, _fmt, client_ids
from .orders import ALGO, ORDER, TRADES, ExecutionDisabled, InvalidOrder, OrderClient
from .demo import DemoError
from .safety import SafetyGuard, flatten_plan, reconcile  # noqa: F401
from .tradedb import DB_FILE, TradeDB
from .fsutil import replace_with_retry

log = logging.getLogger("live.executor")

ARM_FILE = "ARMED.json"
MARGIN_BUFFER = 1.05
MAX_MARK_DEVIATION = 0.01
RETRY_BACKOFF = (15, 30, 60, 120, 300)     # seconds between exit retries (the last value repeats): controlled, never a tight loop
TOL = 1e-9
UNKNOWN_KINDS = ("timeout", "disconnected", "server", "unexpected")
ABSENT_CODES = (-2013, -2011)
TRIGGERED = {"TRIGGERED", "FINISHED", "EXECUTED", "FILLED"}
OPEN = {"NEW", "WORKING", "ACTIVE"}


FILL_SANITY = 0.25          # a fill price further than this from the price we expected is not believed


class EntryFillUnknown(RuntimeError):
    """The entry order filled but its real fill price could not be established (never guess, never use 0)."""


class ProtectionFailed(RuntimeError):
    """A protective order could not be placed or could not be confirmed active."""


def _valid_px(px, ref=None) -> bool:
    """A usable price: a finite positive number, and (when we know roughly what to expect) not absurdly far from it."""
    try:
        px = float(px)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(px) or px <= 0:
        return False
    return not (ref and ref > 0 and abs(px / ref - 1) > FILL_SANITY)


def _iso(t) -> str:
    return pd.Timestamp(t).tz_convert("UTC").isoformat()


def _write(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1, default=str), encoding="utf-8")
    replace_with_retry(tmp, path)


# ====================================================================== arming
@dataclass
class ArmState:
    symbols: list
    max_order_notional: float
    max_total_notional: float
    baseline_equity: float
    capital_per_strategy: float
    armed_at: str


def load_arm(state_dir: Path) -> ArmState | None:
    try:
        d = json.loads((Path(state_dir) / ARM_FILE).read_text(encoding="utf-8"))
        return ArmState(**d)
    except Exception:  # noqa: BLE001  (missing or damaged = not armed)
        return None


def write_arm(state_dir: Path, arm: ArmState) -> None:
    _write(Path(state_dir) / ARM_FILE, asdict(arm))


def disarm(state_dir: Path) -> bool:
    p = Path(state_dir) / ARM_FILE
    if p.exists():
        p.unlink()
        return True
    return False


def _slim(body) -> dict:
    keep = ("orderId", "algoId", "clientOrderId", "clientAlgoId", "status", "algoStatus", "avgPrice", "executedQty", "cumQuote",
            "triggerPrice", "actualOrderId", "actualPrice")
    return {k: body[k] for k in keep if isinstance(body, dict) and k in body}


def apply_corrections(trades: list[dict], folder: Path) -> list[dict]:
    try:
        fixes = json.loads((Path(folder) / "corrections.json").read_text(encoding="utf-8")).get("corrections", [])
    except Exception:  # noqa: BLE001
        fixes = []
    out = []
    for t in trades:
        for c in fixes:
            m = c.get("match", {})
            if m and all(t.get(k) == v for k, v in m.items()):
                t = {**t, **c.get("set", {}), "corrected_from_exchange": True, "correction_note": c.get("note", "")}
                break
        out.append(t)
    return out


# a demo account takes a few seconds to show a change, so a reading started this soon after an order is not trusted
SETTLE_SECONDS = 5.0


class DemoExecutor:
    def __init__(self, folder: Path, cfg, rules: dict[str, SymbolRules], client_factory, state_dir: Path,
                 safety: SafetyGuard | None = None, marks=None, sleep=time.sleep, name: str = "exec"):
        self.folder, self.state_dir, self.cfg, self.rules = Path(folder), Path(state_dir), cfg, rules
        self.safety, self.marks, self.sleep = safety, marks, sleep
        self.journal = Journal(self.folder / f"{name}_journal.json", mode="demo-orders")
        self.legs_path = self.folder / f"{name}_legs.json"
        self.legs: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.last_write = 0.0                      # when the last order change was sent (wall clock)
        self._load()
        self.db = TradeDB(self.folder / DB_FILE)  # permanent copy for reading and sharing; never read by the bot
        self.db.write(self.effective_trades(), self.journal.records, safety.events() if safety else ())
        self.journal.on_change = lambda r: self.db.write(orders=[r])
        if safety is not None:
            safety.on_event = lambda e: self.db.write(events=[e])
        self.client: OrderClient = client_factory(self.gate)
        arm = load_arm(self.state_dir)
        capital = arm.capital_per_strategy if arm else 0.0
        # the execution book always waits for FRESH signals (decision: no entry for signals that were already on at start)
        self.book = Book(cfg, self.folder / f"{name}_book.json", capital, enter_existing=False, broker=_Hooks(self))

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            d = json.loads(self.legs_path.read_text(encoding="utf-8"))
            self.legs, self.trades = d.get("legs", {}), d.get("trades", [])
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001  (never replace a damaged execution record silently)
            os.replace(self.legs_path, self.legs_path.with_suffix(".damaged"))
            log.error("execution legs file unreadable; moved to .damaged")
            if self.safety:
                self.safety.halt("execution state file unreadable (moved aside)", "system")

    def _save(self) -> None:
        _write(self.legs_path, dict(legs=self.legs, trades=self.trades[-300:]))

    # ------------------------------------------------------------------ gate (called by the order client before every write)
    def gate(self, kind: str, params: dict) -> None:
        arm = load_arm(self.state_dir)
        if arm is None:
            raise ExecutionDisabled("not armed")
        if params.get("symbol") not in arm.symbols:
            raise ExecutionDisabled(f"{params.get('symbol')} is not an armed symbol")
        if kind == "entry" and self.safety is not None and self.safety.halted():
            raise ExecutionDisabled("trading is halted: no new entries")

    def reading_is_current(self, ex: dict) -> bool:
        """False if this exchange reading may be older than our own last order: comparing it would report false mismatches."""
        started = ex.get("read_started")
        return started is None or started >= self.last_write + SETTLE_SECONDS

    # ------------------------------------------------------------------ helpers
    def _order_result(self, ok: bool) -> None:
        if self.safety is not None:
            self.safety.record_order_result(ok)

    def _halt(self, reason: str, source: str = "execution") -> None:
        if self.safety is not None:
            self.safety.halt(reason, source)

    def _rec(self, now, kind, leg, request, status, **extra) -> dict:
        return dict(time=_iso(now), client_id=request.get("newClientOrderId") or request.get("clientAlgoId"), kind=kind,
                    strategy=leg["name"], sid=leg["sid"], coin=leg["coin"], position_key=leg["key"], request=request,
                    status=status, **extra)

    def _now(self):
        return pd.Timestamp.now(tz="UTC")

    def available_margin(self) -> float | None:
        try:
            acct = self.client._signed("futures", "/fapi/v2/account")
            for a in acct.get("assets") or []:       # USDT row only: USDC/BTC balances cannot margin USDT contracts
                if a.get("asset") == "USDT":
                    return float(a.get("availableBalance"))
            return float(acct.get("availableBalance"))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _leg_qty(leg) -> Decimal:
        """What is still open of this leg (smaller than its entry size after a partial exit)."""
        return Decimal(str(leg.get("remaining") or leg["qty"]))

    def _others_qty(self, leg) -> float:
        """Size that OTHER legs on the same symbol and side account for (they share one exchange position)."""
        return sum(float(self._leg_qty(g)) for k, g in self.legs.items() if k != leg["key"] and g.get("qty") and g["symbol"] == leg["symbol"]
                   and g["pside"] == leg["pside"] and g["state"] in ("OPEN", "CLOSING"))

    def total_open_notional(self) -> float:
        return sum(float(self._leg_qty(g)) * g["entry_price"] for g in self.legs.values() if g.get("qty") and g.get("entry_price"))

    # ------------------------------------------------------------------ the one send routine (write-ahead already done by caller)
    def _send(self, cid, method, path, params, resolver):
        self.journal.update(cid, status="SENT", sent_at=_iso(self._now()))
        try:
            try:
                body = self.client.request(method, path, params)
            finally:
                self.last_write = time.time()
        except ExecutionDisabled as e:
            self.journal.update(cid, status="BLOCKED", error=str(e))
            return "blocked", None
        except InvalidOrder as e:                                          # refused by our own validation: it was never sent
            self.journal.update(cid, status="REJECTED", error=f"not sent: {str(e)[:160]}")
            return "rejected", None
        except DemoError as e:
            if e.kind in UNKNOWN_KINDS or e.code == -4116:             # outcome unknown (or "id already used")
                return self._resolve(cid, resolver)
            self._order_result(False)
            self.journal.update(cid, status="REJECTED", error=e.message, code=e.code)
            return "rejected", None
        except Exception as e:  # noqa: BLE001  (anything unexpected: the outcome is unknown, so look the order up, never re-send)
            log.error("unexpected error while sending %s (%s)", cid, type(e).__name__)
            return self._resolve(cid, resolver)
        self._order_result(True)
        self.journal.update(cid, status="ACK", response=_slim(body))
        return "ok", body

    def _resolve(self, cid, resolver):
        """Unknown outcome: look the order up by its client id. Never re-send blindly."""
        for _ in range(3):
            try:
                body = resolver()
                self.journal.update(cid, status="ACK", response=_slim(body), resolved_by_lookup=True)
                return "ok", body
            except DemoError as e:
                if e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower()):
                    self.journal.update(cid, status="NOT_PLACED", error="confirmed absent on the exchange")
                    return "not_placed", None
                self.sleep(1.0)
        self.journal.update(cid, status="UNKNOWN", error="could not confirm; not re-sent")
        self._halt(f"order {cid}: outcome unknown and could not be looked up", "unknown-order")
        return "unresolved", None

    def _order_resolver(self, sym, cid):
        return lambda: self.client.request("GET", ORDER, {"symbol": sym, "origClientOrderId": cid})

    def _algo_resolver(self, cid):
        return lambda: self.client.request("GET", ALGO, {"clientAlgoId": cid})

    # ------------------------------------------------------------------ entry
    def open_leg(self, p: dict, now) -> bool:
        key, ids = p["key"], client_ids(p["entry_key"])
        old = self.legs.get(key)
        if old is not None and old.get("ids", {}).get("E") == ids["E"]:
            return self._adopt(p, old)                                  # this very entry already exists: never open it twice
        if self.journal.get(ids["E"]) is not None:
            return False                                                # id seen before (rejected / not placed): never re-send
        sym = f"{p['coin']}USDT"
        leg = dict(key=key, sid=p["sid"], name=p["name"], coin=p["coin"], symbol=sym, dir=int(p["dir"]), ids=ids, state="PLANNED",
                   pside="LONG" if p["dir"] > 0 else "SHORT", close_side="SELL" if p["dir"] > 0 else "BUY", ref_price=float(p["entry_price"]),
                   sl_dist=abs(p["entry_price"] - p["sl"]) if p.get("sl") else None,
                   tp_dist=abs(p["tp"] - p["entry_price"]) if p.get("tp") else None, entry_time=_iso(now),
                   protect=dict(S="NONE", T="NONE"), exit_attempts=0, exit_orders=[], fails=0, next_try=None, book_pos=dict(p), manual=bool(p.get("manual")))
        if p.get("carry"):
            self.journal.add(self._rec(now, "entry", leg, {"newClientOrderId": ids["E"]}, "DEFERRED", reason="Funding Carry runs last"))
            return False
        plan = self._plan(p, sym)
        if plan["blocked"]:
            self.journal.add(self._rec(now, "entry", leg, {"newClientOrderId": ids["E"], "symbol": sym}, "BLOCKED",
                                       reason="; ".join(plan["blocked"]), checks=plan["checks"]))
            return False
        params = dict(symbol=sym, side="BUY" if p["dir"] > 0 else "SELL", positionSide=leg["pside"], type="MARKET",
                      quantity=plan["qty"], newOrderRespType="RESULT", newClientOrderId=ids["E"])
        if not self.journal.add(self._rec(now, "entry", leg, params, "PLANNED", checks=plan["checks"])):   # write-ahead
            return False
        self.legs[key] = leg
        self._save()
        outcome, body = self._send(ids["E"], "POST", ORDER, params, self._order_resolver(sym, ids["E"]))
        if outcome == "unresolved":
            leg["state"] = "UNKNOWN"
            self._save()
            return True                                                 # keep it: recovery will resolve it and halt blocks new entries
        if outcome == "ok" and not self._filled(body):
            outcome, body = self._settle_entry(leg, body)
            if outcome == "unresolved":
                leg["state"] = "UNKNOWN"
                self._save()
                return True
        if outcome != "ok" or not self._filled(body):
            leg["state"] = "NOT_PLACED"
            self._save()
            self.legs.pop(key, None)
            self._save()
            return False
        # From here the position EXISTS on the exchange. Whatever goes wrong next (fill price unknown, SL/TP refused or not confirmed,
        # any exception), the position is closed at once, verified flat, and trading is halted. It never stays unprotected.
        try:
            if str(body.get("status", "")).upper() == "PARTIALLY_FILLED":
                body = self._await_final(leg, body)
            self._complete_entry(leg, body, now)
            self._apply_to_book(p, leg)
        except Exception as e:  # noqa: BLE001
            log.error("%s: entry protection sequence failed (%s)", key, type(e).__name__)
            self._emergency_close(leg, now, f"{type(e).__name__}: {str(e)[:140]}")
            return False
        return True

    def _await_final(self, leg, body):
        """A market order answered 'partially filled': look again until it is final, so the protective orders get the REAL quantity."""
        for _ in range(4):
            if str(body.get("status", "")).upper() in ("FILLED", "EXPIRED", "CANCELED", "REJECTED"):
                break
            self.sleep(0.5)
            try:
                body = self.client.request("GET", ORDER, {"symbol": leg["symbol"], "origClientOrderId": leg["ids"]["E"]})
            except DemoError:
                continue
        self.journal.update(leg["ids"]["E"], response=_slim(body))
        return body

    def _settle_entry(self, leg, body):
        """A market order answered but is not (yet) filled: look again. Never treat 'maybe filled' as 'not placed'."""
        cid, sym = leg["ids"]["E"], leg["symbol"]
        for _ in range(3):
            if str(body.get("status", "")).upper() in ("REJECTED", "EXPIRED", "CANCELED") and float(body.get("executedQty", 0) or 0) == 0:
                self.journal.update(cid, status="REJECTED", error=f"exchange status {body.get('status')}")
                return "rejected", None
            self.sleep(0.5)
            try:
                body = self.client.request("GET", ORDER, {"symbol": sym, "origClientOrderId": cid})
            except DemoError:
                continue
            if self._filled(body):
                self.journal.update(cid, status="ACK", response=_slim(body))
                return "ok", body
        self.journal.update(cid, status="UNKNOWN", error="not confirmed filled")
        self._halt(f"order {cid}: not confirmed filled or rejected", "unknown-order")
        return "unresolved", None

    @staticmethod
    def _filled(body) -> bool:
        try:        # (a market order that filled part of its size and was then cancelled/expired still created a position)
            return float(body.get("executedQty", 0)) > 0 and str(body.get("status", "")).upper() in ("FILLED", "PARTIALLY_FILLED", "EXPIRED", "CANCELED")
        except (TypeError, ValueError):
            return False

    def _plan(self, p, sym) -> dict:
        arm = load_arm(self.state_dir)
        r, checks, blocked = self.rules.get(sym), {}, []
        if arm is None:
            return dict(blocked=["not armed"], checks={})
        if sym not in arm.symbols:
            blocked.append(f"{sym} not in armed symbols")
        if r is None:
            return dict(blocked=blocked + ["symbol not tradable on the demo exchange"], checks=checks)
        price = float(p["entry_price"])
        qty = r.qty_down(p["notional"] / price)
        notional = float(qty) * price
        checks.update(notional=round(notional, 2), qty=_fmt(qty))
        if qty < r.min_qty or Decimal(repr(notional)) < r.min_notional:
            blocked.append("below the symbol's minimum size")
        if notional > arm.max_order_notional:
            blocked.append(f"notional {notional:.2f} above the per-order cap {arm.max_order_notional:.2f}")
        if self.total_open_notional() + notional > arm.max_total_notional:
            blocked.append("would exceed the total exposure cap")
        marks = self.marks() if callable(self.marks) else (self.marks or {})
        mk = marks.get(sym)
        if mk and abs(price / mk - 1) > MAX_MARK_DEVIATION:
            blocked.append("price differs from the exchange mark price by more than 1%")
        avail = self.available_margin()
        need = notional * MARGIN_BUFFER
        checks.update(margin_needed=round(need, 2), margin_available=avail)
        if avail is None:
            blocked.append("available margin could not be read")
        elif avail < need:
            blocked.append(f"insufficient margin ({avail:.2f} available, {need:.2f} needed)")
        return dict(blocked=blocked, checks=checks, qty=_fmt(qty))

    def _complete_entry(self, leg, body, now) -> None:
        """Entry filled: record the REAL quantity and price (never 0 or a guess), place SL + TP, confirm both are active.
        Raises (EntryFillUnknown / ProtectionFailed) when any of that cannot be established: the caller then closes the position."""
        qty = Decimal(str(body["executedQty"]))
        leg.update(state="OPEN", qty=_fmt(qty), entry_order_id=body.get("orderId"), entry_time=_iso(now), entry_price=0.0)
        self._save()                                                      # the leg exists with its real size even if the price is unknown
        qty, avg, src, fills = self._entry_fill(leg, body, qty)
        d = leg["dir"]
        r = self.rules[leg["symbol"]]
        leg.update(qty=_fmt(qty), entry_price=avg, entry_fee=None if not fills else round(fills["commission"], 8),
                   entry_slippage_usd=round(d * (avg - leg["ref_price"]) * float(qty), 4))
        if leg.get("sl_dist"):
            leg["sl_price"] = _fmt(r.price_round(avg - d * leg["sl_dist"]))
            leg["tp_price"] = _fmt(r.price_round(avg + d * leg["tp_dist"]))
        self.journal.update(leg["ids"]["E"], status="FILLED", fill=dict(qty=_fmt(qty), avg_price=avg, price_source=src,
                                                                         fee=leg["entry_fee"]))
        self._save()
        if not leg.get("sl_price") or not (float(leg["sl_price"]) > 0 and float(leg["tp_price"]) > 0):
            raise ProtectionFailed("stop/target prices could not be computed from the fill")
        for which in "ST":
            if not self._protect(leg, which):
                raise ProtectionFailed(("stop-loss" if which == "S" else "take-profit") + " could not be placed")
        self._confirm_protection(leg)

    def _entry_fill(self, leg, body, qty: Decimal):
        """(quantity, average price, where the price came from, fills). The market-order answer may carry no price at all (the real
        demo does not): then the price comes from Binance's own trade records for the order. A missing or absurd price is an error."""
        ref = leg["ref_price"]
        avg, src = None, None
        px = body.get("avgPrice")
        if _valid_px(px, ref):
            avg, src = float(px), "order response"
        elif float(body.get("cumQuote") or 0) > 0 and _valid_px(float(body["cumQuote"]) / float(qty), ref):
            avg, src = float(body["cumQuote"]) / float(qty), "order response (cumQuote)"
        fills = self._fills(leg["symbol"], body.get("orderId"), float(qty))
        if fills and fills["qty"] > qty:                                   # the trade records show more than the answer did
            qty = fills["qty"]
        if avg is None and fills and _valid_px(fills["avg"], ref):
            avg, src = fills["avg"], "userTrades"
        if avg is None:                                                    # last resort: ask for the order itself
            try:
                o = self.client.request("GET", ORDER, {"symbol": leg["symbol"], "origClientOrderId": leg["ids"]["E"]})
                if _valid_px(o.get("avgPrice"), ref):
                    avg, src = float(o["avgPrice"]), "order lookup"
            except DemoError:
                pass
        if avg is None:
            raise EntryFillUnknown("entry filled but its fill price could not be established from Binance")
        return qty, avg, src, fills

    def _confirm_protection(self, leg) -> None:
        """Both protective orders must be confirmed ACTIVE on the exchange (the demo can take a moment to show a new order)."""
        for which, name in (("S", "stop-loss"), ("T", "take-profit")):
            for attempt in range(5):
                if attempt:
                    self.sleep(1.0)
                st, _ = self._algo_state(leg, which)
                if st == "open":
                    break
            else:
                raise ProtectionFailed(f"{name} not confirmed active on the exchange")

    def _apply_to_book(self, p, leg) -> None:
        p.update(entry_price=leg["entry_price"], qty=float(leg["qty"]), notional=round(float(leg["qty"]) * leg["entry_price"], 4),
                 sl=float(leg["sl_price"]), tp=float(leg["tp_price"]))
        leg["book_pos"] = dict(p)
        self._save()

    def _adopt(self, p, leg) -> bool:
        if leg["state"] in ("NOT_PLACED", "CLOSED"):
            return False
        if leg.get("entry_price"):
            p.update(entry_price=leg["entry_price"], qty=float(leg["qty"]), entry_time=leg["entry_time"],
                     notional=round(float(leg["qty"]) * leg["entry_price"], 4))
            if leg.get("sl_price"):
                p.update(sl=float(leg["sl_price"]), tp=float(leg["tp_price"]))
        return True

    # ------------------------------------------------------------------ protection (SL / TP)
    def _protect(self, leg, which: str) -> bool:
        cid = leg["ids"][which]
        typ = "STOP_MARKET" if which == "S" else "TAKE_PROFIT_MARKET"
        price = leg["sl_price"] if which == "S" else leg["tp_price"]
        params = dict(algoType="CONDITIONAL", symbol=leg["symbol"], side=leg["close_side"], positionSide=leg["pside"], type=typ,
                      quantity=leg["qty"], triggerPrice=price, workingType="MARK_PRICE", clientAlgoId=cid)
        if self.journal.get(cid) is None:
            self.journal.add(self._rec(self._now(), "stop_loss" if which == "S" else "take_profit", leg, params, "PLANNED"))
        for _ in range(3):
            outcome, body = self._send(cid, "POST", ALGO, params, self._algo_resolver(cid))
            if outcome == "ok":
                leg["protect"][which] = "NEW"
                self._save()
                return True
            if outcome in ("rejected", "blocked", "unresolved"):
                break
            self.sleep(0.5)                                              # confirmed not placed: same id may be tried again
        leg["protect"][which] = "MISSING"
        self._save()
        log.error("%s order for %s could not be placed", "stop-loss" if which == "S" else "take-profit", leg["key"])
        return False

    def _abort_leg(self, leg, now, why: str) -> bool:
        return self._emergency_close(leg, now, why)

    def _emergency_close(self, leg, now, why: str) -> bool:
        """The position exists but cannot be kept safely: halt new entries, cancel any protection, close at market, then VERIFY on the
        exchange that the position is flat. Returns True only when flat is confirmed. If the close fails the leg stays CLOSING and is
        retried every cycle (exits are never abandoned); the halt stays on."""
        key, sym, pside, eid = leg["key"], leg["symbol"], leg["pside"], leg["ids"]["E"]
        self._halt(f"{key}: {why}; emergency close", "protection")
        leg["state"], leg["book_reason"] = "CLOSING", "protection_failed"
        self._save()
        for _ in range(3):
            if key not in self.legs:
                break
            try:
                self._exit_leg(leg, now)
            except Exception as e:  # noqa: BLE001
                log.error("%s: emergency close attempt failed (%s)", key, type(e).__name__)
                leg["exit_attempts"] = leg.get("exit_attempts", 0) + 1
                self._save()
        flat = self._verify_flat(sym, pside, exclude=key)
        rec = self._rec(now, "emergency_close", leg, {"newClientOrderId": f"V-{eid}"}, "FLAT" if flat else "NOT_FLAT", why=why)
        if not self.journal.add(rec):
            self.journal.update(f"V-{eid}", status="FLAT" if flat else "NOT_FLAT", why=why)
        if not flat:
            self._halt(f"{key}: position NOT confirmed flat after emergency close - check the exchange", "exit-failed")
            log.error("%s: not confirmed flat after emergency close", key)
        return flat

    def _position_qty(self, sym, pside) -> float | None:
        try:
            rows = self.client._signed("futures", "/fapi/v3/positionRisk")
            return sum(abs(float(r["positionAmt"])) for r in rows if r.get("symbol") == sym and r.get("positionSide") == pside)
        except Exception:  # noqa: BLE001
            return None

    def _verify_flat(self, sym, pside, exclude: str | None = None, tries: int = 8) -> bool:
        """True when the exchange shows no more size on this symbol/side than our OTHER open legs explain (the demo is slow to update)."""
        others = sum(float(self._leg_qty(g)) for k, g in self.legs.items() if k != exclude and g.get("qty") and g["symbol"] == sym
                     and g["pside"] == pside and g["state"] in ("OPEN", "CLOSING"))
        for i in range(tries):
            if i:
                self.sleep(1.5)
            q = self._position_qty(sym, pside)
            if q is not None and q <= others + 1e-9:
                return True
        return False

    # ------------------------------------------------------------------ exit
    def close_leg(self, rec: dict, now) -> None:
        leg = self.legs.get(rec["key"])
        if not leg or leg["state"] in ("CLOSED", "NOT_PLACED", "UNKNOWN"):
            return
        leg["state"], leg["book_reason"] = "CLOSING", rec["reason"]
        self._save()
        self._exit_leg(leg, now)

    def _algo_state(self, leg, which) -> tuple[str, dict]:
        """'open' | 'triggered' | 'cancelled' | 'absent' | 'unknown' for one protective order."""
        if leg["protect"].get(which) in ("NONE", "MISSING"):
            return "absent", {}
        try:
            body = self.client.request("GET", ALGO, {"clientAlgoId": leg["ids"][which]})
        except DemoError as e:
            return ("absent", {}) if e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower()) else ("unknown", {})
        st = str(body.get("algoStatus") or body.get("status") or "").upper()
        return ("open" if st in OPEN else "triggered" if st in TRIGGERED else "cancelled"), body

    def _cancel(self, leg, which) -> str:
        cid = leg["ids"][which]
        params = dict(symbol=leg["symbol"], clientAlgoId=cid)
        cc = f"CANCEL-{cid}"
        if self.journal.get(cc) is None:
            self.journal.add(self._rec(self._now(), "cancel_protective", leg, params, "PLANNED") | dict(client_id=cc))
        try:
            try:
                self.client.request("DELETE", ALGO, params)
            finally:
                self.last_write = time.time()
            leg["protect"][which] = "CANCELLED"
            self.journal.update(cc, status="ACK")
            self._save()
            return "cancelled"
        except ExecutionDisabled:
            return "unknown"
        except DemoError:
            st, _ = self._algo_state(leg, which)                        # already gone? or triggered while we were cancelling?
            if st in ("triggered", "cancelled", "absent"):
                self.journal.update(cc, status="ACK", note=f"was {st}")
                if st != "triggered":
                    leg["protect"][which] = "CANCELLED"
                self._save()
                return st if st == "triggered" else "cancelled"
            return "unknown"

    # ------------------------------------------------------------------ exit (cancel protection -> exit -> VERIFY flat -> record)
    def _exit_leg(self, leg, now) -> None:
        """One exit attempt. Safe to repeat: it first finds out what the earlier attempts did (Binance order lookups + the real position),
        sends only what is still open, keeps the position protected whenever the exit did not finish, and records the trade only after
        Binance shows the position flat. It never closes more than THIS leg's own remaining size (other legs share the position)."""
        key, sym, pside = leg["key"], leg["symbol"], leg["pside"]
        leg.setdefault("exit_orders", [])
        executed, pending, unknown = self._exit_orders_status(leg)
        if unknown:
            return self._exit_trouble(leg, now, "an earlier exit order could not be looked up, so it may have filled; nothing new was sent")
        if pending:
            return self._exit_wait(leg, now, "an earlier exit order is still working")
        pos = self._position_qty(sym, pside)
        if pos is None:
            return self._exit_trouble(leg, now, "the position could not be read from Binance; nothing was sent")
        ours = max(pos - self._others_qty(leg), 0.0)                       # what Binance shows for THIS leg
        st = {w: self._algo_state(leg, w) for w in "ST"}
        fired = [w for w in "ST" if st[w][0] == "triggered"]
        if fired and executed <= 0:
            if ours > TOL:                                                  # the exchange's own order is executing: never add ours on top
                return self._exit_wait(leg, now, "a protective order has fired and the position is not flat yet")
            w = fired[0]
            other = "T" if w == "S" else "S"
            if st[other][0] == "open":
                self._cancel(leg, other)
            body = st[w][1]
            px = float(body.get("actualPrice") or body.get("avgPrice") or body.get("triggerPrice") or 0) or float(leg["sl_price" if w == "S" else "tp_price"])
            return self._finish(leg, px, body.get("actualOrderId"), "sl" if w == "S" else "tp", "exchange order", now)
        if ours <= TOL:
            if executed > 0:                                                # our exit filled and Binance shows nothing left: done
                for w in "ST":
                    if st[w][0] in ("open", "unknown"):
                        self._cancel(leg, w)                                 # leftover protection must not stay behind
                return self._complete_exit(leg, now)
            leg["state"] = "UNEXPLAINED"
            self._save()
            self._halt(f"{key}: position is gone from the exchange and no order of ours or protective order explains it", "reconcile")
            if self.safety is not None:
                self.safety.critical(key, f"{key}: position gone without an explanation - check the exchange")
            return
        remaining_rec = Decimal(str(leg["qty"])) - executed
        leg["remaining"] = _fmt(max(remaining_rec, Decimal(0)))
        ours_dec = Decimal(str(round(ours, 8)))
        if remaining_rec <= 0:                                              # our exit orders say it is all sold, Binance still shows size
            return self._exit_trouble(leg, now, f"Binance still shows {ours:g} after the exit orders filled in full; nothing new was sent")
        remaining = min(remaining_rec, ours_dec)                             # never more than this leg's own size on Binance
        if ours_dec > remaining_rec:
            log.error("%s: Binance shows %s but this leg has only %s left: closing only the leg's own size", key, ours_dec, remaining_rec)
        for w in "ST":                                                      # protection off first, so it cannot also fire during our close
            if st[w][0] in ("open", "unknown"):
                res = self._cancel(leg, w)
                if res == "triggered":
                    return self._exit_wait(leg, now, "a protective order fired while it was being cancelled")
                if res == "unknown":
                    return self._exit_trouble(leg, now, "could not cancel the protective order")
        n = leg["exit_attempts"] + 1
        xid = leg["ids"]["X"] if n == 1 else leg["ids"]["X"].replace("X-", f"X{n}-", 1)
        params = dict(symbol=sym, side=leg["close_side"], positionSide=pside, type="MARKET", quantity=_fmt(remaining),
                      newOrderRespType="RESULT", newClientOrderId=xid)
        leg["exit_attempts"] = n
        rec = dict(xid=xid, status="SENT", executed="0", order_id=None)
        leg["exit_orders"].append(rec)                                      # write-ahead: a restart finds this id and looks it up
        self._save()
        if self.journal.get(xid) is None:
            self.journal.add(self._rec(now, "exit", leg, params, "PLANNED", reason=leg.get("book_reason", "")))
        outcome, body = self._send(xid, "POST", ORDER, params, self._order_resolver(sym, xid))
        if outcome == "ok":
            self._note_exit_order(leg, rec, body)
            if Decimal(rec["executed"]) > 0:
                if self._verify_flat(sym, pside, exclude=key):                # recorded only once Binance shows nothing left
                    return self._complete_exit(leg, now)
                leg["remaining"] = _fmt(max(Decimal(str(leg["qty"])) - self._executed(leg), Decimal(0)))
                return self._exit_trouble(leg, now, "the exit order filled (maybe in part) but Binance does not show the position flat")
            if rec["status"] == "OPEN":
                return self._exit_wait(leg, now, "the exit order is accepted but not filled yet")
        elif outcome != "unresolved":
            rec["status"] = "ABSENT"                                        # refused / blocked / confirmed not placed: nothing to look up
        self._save()
        return self._exit_trouble(leg, now, f"exit order {outcome}")

    def _executed(self, leg) -> Decimal:
        return sum((Decimal(r["executed"]) for r in leg.get("exit_orders", []) if r["status"] == "FINAL"), Decimal(0))

    def _note_exit_order(self, leg, rec: dict, body: dict) -> None:
        st = str(body.get("status", "")).upper()
        try:
            ex = Decimal(str(body.get("executedQty") or 0))
        except Exception:  # noqa: BLE001
            ex = Decimal(0)
        rec.update(order_id=body.get("orderId") or rec.get("order_id"), executed=_fmt(ex) if ex > 0 else "0")
        px = body.get("avgPrice")
        if not _valid_px(px) and ex > 0 and float(body.get("cumQuote") or 0) > 0:
            px = float(body["cumQuote"]) / float(ex)
        rec["px"] = float(px) if _valid_px(px) else rec.get("px")            # only a fallback price: the fills decide when they can be read
        if st in ("FILLED", "EXPIRED", "CANCELED", "REJECTED"):
            rec["status"] = "FINAL"
            self.journal.update(rec["xid"], status="FILLED" if ex > 0 else "NOT_FILLED", response=_slim(body))
        else:
            rec["status"] = "OPEN"

    def _exit_orders_status(self, leg) -> tuple[Decimal, bool, bool]:
        """What our earlier exit orders of this leg did, from Binance (by client id): (quantity sold, one still working, one unknown)."""
        executed, pending, unknown = Decimal(0), False, False
        for rec in leg.get("exit_orders", []):
            if rec["status"] == "ABSENT":
                continue
            if rec["status"] != "FINAL":
                try:
                    body = self.client.request("GET", ORDER, {"symbol": leg["symbol"], "origClientOrderId": rec["xid"]})
                except DemoError as e:
                    if e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower()):
                        rec["status"] = "ABSENT"
                        self.journal.update(rec["xid"], status="NOT_PLACED", error="confirmed absent on the exchange")
                    else:
                        unknown = True
                    continue
                except Exception:  # noqa: BLE001
                    unknown = True
                    continue
                self._note_exit_order(leg, rec, body)
            if rec["status"] == "FINAL":
                executed += Decimal(rec["executed"])
            else:
                pending = True
        self._save()
        return executed, pending, unknown

    def _complete_exit(self, leg, now) -> None:
        ids = [r["order_id"] for r in leg["exit_orders"] if r.get("order_id") and Decimal(r["executed"]) > 0]
        done = [r for r in leg["exit_orders"] if Decimal(r["executed"]) > 0]
        px = None
        if done and all(r.get("px") for r in done):                           # volume-weighted answer price (used only if the fills are unreadable)
            px = sum(float(r["executed"]) * r["px"] for r in done) / sum(float(r["executed"]) for r in done)
        self._finish(leg, px, ids, leg.get("book_reason", "exit"), "bot market order", now)

    def _schedule(self, leg, now, seconds: float) -> None:
        leg["next_try"] = _iso(pd.Timestamp(now) + pd.Timedelta(seconds=seconds))
        self._save()

    def _exit_wait(self, leg, now, why: str) -> None:
        """Not a failure: look again soon, send nothing."""
        log.warning("%s: exit waiting (%s)", leg["key"], why)
        self._schedule(leg, now, RETRY_BACKOFF[0])

    def _exit_trouble(self, leg, now, why: str) -> None:
        """The exit did not finish. Keep trading halted, put the protection back (fresh client ids) if Binance shows size of this leg
        still open, raise a critical alert, and try again later on a controlled schedule. Never gives up."""
        key = leg["key"]
        leg["fails"] = leg.get("fails", 0) + 1
        pos = self._position_qty(leg["symbol"], leg["pside"])
        if pos is None:
            prot = "Binance could not be read, so protection was NOT touched"
        else:
            ours = max(pos - self._others_qty(leg), 0.0)
            if ours <= TOL:
                prot = "Binance shows no size for this leg"
            else:
                left = Decimal(str(leg["qty"])) - self._executed(leg)
                if left <= 0:                                               # our exit orders say everything was sold: this is most likely a
                    prot = "exit orders report a full fill, so the Binance position read may lag; no protection was placed on it"   # stale read
                else:
                    qty = min(left, Decimal(str(round(ours, 8))))
                    ok = False
                    try:
                        ok = self._ensure_protection(leg, qty)
                    except Exception as e:  # noqa: BLE001
                        log.error("%s: restoring protection failed (%s)", key, type(e).__name__)
                    prot = (f"stop-loss and take-profit are active again for {_fmt(qty)} (fresh ids)" if ok
                            else "PROTECTION COULD NOT BE RESTORED - the position may be unprotected")
        delay = RETRY_BACKOFF[min(leg["fails"] - 1, len(RETRY_BACKOFF) - 1)]
        text = f"CRITICAL {key}: exit not completed ({why}). {prot}. Trading halted; retrying in {delay}s."
        leg["alert"] = text
        log.error(text)
        self._halt(text, "exit-failed")
        if self.safety is not None:
            self.safety.critical(key, text)
        self._schedule(leg, now, delay)

    # ------------------------------------------------------------------ protection restored with FRESH client ids
    @staticmethod
    def _same_qty(a, b) -> bool:
        try:
            return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal("1e-9")
        except Exception:  # noqa: BLE001
            return False

    def _ensure_protection(self, leg, qty: Decimal) -> bool:
        """Both protective orders active for exactly `qty` (what is still open of this leg). Never creates a second one while the first
        may still exist; a wrongly sized one is replaced (it could otherwise close another strategy's share of the position)."""
        ok = True
        for w in "ST":
            pend = (leg.get("restoring") or {}).get(w)
            if pend:                                                          # a restore whose answer was lost: adopt it if it exists
                try:
                    body = self.client.request("GET", ALGO, {"clientAlgoId": pend})
                    if str(body.get("algoStatus") or body.get("status") or "").upper() in OPEN:
                        leg.setdefault("old_ids", []).append(leg["ids"][w])
                        leg["ids"][w], leg["protect"][w] = pend, "NEW"
                        leg["restoring"].pop(w, None)
                        self._save()
                    else:
                        leg["restoring"].pop(w, None)
                except DemoError as e:
                    if e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower()):
                        leg["restoring"].pop(w, None)
                    else:
                        ok = False
                        continue
            st, body = self._algo_state(leg, w)
            if st == "open":
                if self._same_qty(body.get("quantity"), qty):
                    continue
                if self._cancel(leg, w) != "cancelled":                      # wrong size (after a partial exit): replace it
                    ok = False
                    continue
            elif st == "triggered":
                return False                                                # it fired: the exit logic records that on its next pass
            elif st == "unknown":
                ok = False                                                  # cannot tell whether it exists: never add a second one
                continue
            if not self._restore(leg, w, qty):
                ok = False
        if ok:
            for w in "ST":
                for attempt in range(5):
                    if attempt:
                        self.sleep(1.0)
                    if self._algo_state(leg, w)[0] == "open":
                        break
                else:
                    ok = False
        return ok

    def _restore(self, leg, which: str, qty: Decimal) -> bool:
        gen = leg.setdefault("protect_gen", {"S": 0, "T": 0})
        gen[which] += 1
        cid = f"{which}{gen[which]}-{leg['ids']['E'][2:]}"                  # S2-99-BTC-L-26122207 ...: a fresh id, never a reused one
        typ = "STOP_MARKET" if which == "S" else "TAKE_PROFIT_MARKET"
        params = dict(algoType="CONDITIONAL", symbol=leg["symbol"], side=leg["close_side"], positionSide=leg["pside"], type=typ,
                      quantity=_fmt(qty), triggerPrice=leg["sl_price" if which == "S" else "tp_price"], workingType="MARK_PRICE", clientAlgoId=cid)
        leg.setdefault("restoring", {})[which] = cid                         # write-ahead
        self._save()
        self.journal.add(self._rec(self._now(), "stop_loss" if which == "S" else "take_profit", leg, params, "PLANNED",
                                   reason="restored after an exit that did not finish"))
        outcome, body = self._send(cid, "POST", ALGO, params, self._algo_resolver(cid))
        if outcome == "ok":
            leg.setdefault("old_ids", []).append(leg["ids"][which])
            leg["ids"][which], leg["protect"][which] = cid, "NEW"
            leg["restoring"].pop(which, None)
            self._save()
            return True
        if outcome != "unresolved":
            leg["restoring"].pop(which, None)
            leg["protect"][which] = "MISSING"
        self._save()
        return False

    def retry_pending(self, now) -> None:
        """Legs whose exit did not complete: try again on the schedule (exits are never abandoned)."""
        for leg in [g for g in self.legs.values() if g["state"] == "CLOSING"]:
            nt = leg.get("next_try")
            if nt and pd.Timestamp(now) < pd.Timestamp(nt):
                continue
            self._exit_leg(leg, now)

    def _fills(self, sym, order_id, expect_qty: float | None = None, tries: int = 4):
        """Binance's own trade records for one order: total quantity, volume-weighted price, fees (USDT) and realized P&L.
        The demo can be slow to show them, so look a few times until the quantity is complete. None when there are none."""
        if not order_id:
            return None
        best = None
        for attempt in range(tries):
            if attempt:
                self.sleep(1.0)
            try:
                rows = self.client.request("GET", TRADES, {"symbol": sym, "orderId": order_id})
            except Exception:  # noqa: BLE001  (API error: try again, then fall back)
                continue
            rows = [r for r in rows if isinstance(r, dict)]
            try:
                qty = sum((Decimal(str(r["qty"])) for r in rows), Decimal(0))
                if not rows or qty <= 0:
                    continue
                quote = sum(float(r["price"]) * float(r["qty"]) for r in rows)
                best = dict(qty=qty, avg=quote / float(qty), n=len(rows),
                            commission=sum(float(r.get("commission", 0)) for r in rows if r.get("commissionAsset", "USDT") == "USDT"),
                            realized=sum(float(r.get("realizedPnl", 0)) for r in rows),
                            other_fee_asset=any(r.get("commissionAsset", "USDT") != "USDT" for r in rows))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            if expect_qty is None or float(qty) + 1e-12 >= expect_qty:
                break
        if best is not None:
            best["complete"] = expect_qty is None or float(best["qty"]) + 1e-12 >= expect_qty
        return best

    def _fills_many(self, sym, order_ids, expect_qty: float):
        """The fills of several exit orders (a partial exit followed by the rest) added together."""
        parts = [f for f in (self._fills(sym, i, None) for i in order_ids) if f]
        if not parts:
            return None
        qty = sum((f["qty"] for f in parts), Decimal(0))
        return dict(qty=qty, avg=sum(f["avg"] * float(f["qty"]) for f in parts) / float(qty), n=sum(f["n"] for f in parts),
                    commission=sum(f["commission"] for f in parts), realized=sum(f["realized"] for f in parts),
                    other_fee_asset=any(f["other_fee_asset"] for f in parts), complete=float(qty) + 1e-12 >= expect_qty)

    def _finish(self, leg, exit_price, exit_order_id, reason, by, now) -> None:
        """The leg is closed on the exchange: record the trade from Binance's own fills (price, fees, P&L). When the fills cannot be read
        the figures are estimated and labelled so; when even prices are unknown they are left EMPTY, never 0."""
        d, qty = leg["dir"], float(leg["qty"])
        ids = [i for i in (exit_order_id if isinstance(exit_order_id, list) else [exit_order_id]) if i]
        fe, fx = self._fills(leg["symbol"], leg.get("entry_order_id"), qty), self._fills_many(leg["symbol"], ids, qty)
        ref = leg.get("entry_price") or leg["ref_price"]
        entry_px = leg["entry_price"] if _valid_px(leg.get("entry_price"), leg["ref_price"]) else (fe["avg"] if fe and _valid_px(fe["avg"], ref) else None)
        exit_px = fx["avg"] if fx and _valid_px(fx["avg"], ref) else (float(exit_price) if _valid_px(exit_price, ref) else None)
        gross = fees = net = None
        if fe is not None and fx is not None:
            gross, fees = fx["realized"] + fe["realized"], fe["commission"] + fx["commission"]
            src = "fills" if fe["complete"] and fx["complete"] else "fills (incomplete)"
        elif entry_px and exit_px:
            gross, fees, src = d * (exit_px - entry_px) * qty, qty * (entry_px + exit_px) * self.cfg.fee_rate, "estimated"
        else:
            src = "unavailable"
            log.error("%s: closed on the exchange but no fill price could be read; trade recorded without P&L", leg["key"])
        if gross is not None:
            net = gross - fees
        assumed = None if not entry_px else 2 * qty * entry_px * (self.cfg.fee_rate + self.cfg.slippage)
        slip = None if not entry_px else round(d * (entry_px - leg["ref_price"]) * qty, 4)
        held = (pd.Timestamp(now) - pd.Timestamp(leg["entry_time"])).total_seconds() / 3600
        r4 = lambda v: None if v is None else round(v, 4)   # noqa: E731
        trade = dict(time=_iso(now), key=leg["key"], strategy=leg["name"], coin=leg["coin"], side="long" if d > 0 else "short",
                     qty=leg["qty"], entry_price=entry_px, exit_price=exit_px, gross_pnl=r4(gross), fees=r4(fees), net_pnl=r4(net),
                     reason=reason, closed_by=by, hold_hours=round(held, 2), pnl_source=src, entry_slippage_usd=slip,
                     assumed_cost=r4(assumed), entry_order_id=leg.get("entry_order_id"), exit_order_id=(ids[-1] if ids else None), exit_order_ids=ids)
        self.trades.append(trade)
        leg["state"] = "CLOSED"
        self.legs.pop(leg["key"], None)
        if self.safety is not None:
            self.safety.clear_critical(leg["key"])
        self._save()
        self.db.write(trades=[trade])
        if leg["key"] in self.book.positions:                            # exchange did it first: bring the book in line
            self.book.external_close(leg["key"], pd.Timestamp(now), exit_px or entry_px or leg["ref_price"], reason)
        log.info("closed %s: %s net %s (%s)", leg["key"], reason, trade["net_pnl"], src)

    # ------------------------------------------------------------------ recovery / reconciliation
    def resolve_unfinished_orders(self, now) -> None:
        """After a restart: any order recorded as planned/sent/unknown is looked up by client id and settled."""
        for rec in [r for r in self.journal.records if r["status"] in ("PLANNED", "SENT", "UNKNOWN") and r["kind"] in
                    ("entry", "stop_loss", "take_profit", "exit")]:
            cid, req, key = rec["client_id"], rec["request"], rec.get("position_key")
            algo = rec["kind"] in ("stop_loss", "take_profit")
            res = self._algo_resolver(cid) if algo else self._order_resolver(req["symbol"], cid)
            try:
                body = res()
            except DemoError as e:
                if e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower()):
                    self.journal.update(cid, status="NOT_PLACED", error="confirmed absent after restart")
                    if rec["kind"] == "entry":
                        self.legs.pop(key, None)
                        if key in self.book.positions:
                            self.book.positions.pop(key)
                            self.book.save()
                        self._save()
                continue
            self.journal.update(cid, status="ACK", response=_slim(body), resolved_by_lookup=True)
            leg = self.legs.get(key)
            if rec["kind"] == "entry" and leg and leg["state"] in ("PLANNED", "UNKNOWN") and self._filled(body):
                try:
                    self._complete_entry(leg, body, now)
                    if key in self.book.positions:
                        self._apply_to_book(self.book.positions[key], leg)
                except Exception as e:  # noqa: BLE001  (same rule as a fresh entry: never leave it unprotected)
                    self._emergency_close(leg, now, f"{type(e).__name__}: {str(e)[:140]}")
        self._save()

    def reconcile_and_repair(self, ex: dict, now) -> object:
        """Compare our legs with the exchange; repair what is safe (missing protection, exits done by the exchange); halt on the rest."""
        # book position with no leg (or a leg with no book position) is repaired first
        for key in [k for k in self.book.positions if k not in self.legs and not self.book.positions[k].get("carry")]:  # noqa
            self.book.positions.pop(key)
            self.book.event("phantom", f"{key}: book position without an order record dropped", now)
        for key, leg in self.legs.items():
            if leg["state"] in ("OPEN",) and key not in self.book.positions and leg.get("book_pos") and not leg.get("manual"):
                self.book.positions[key] = dict(leg["book_pos"])
        self.book.save()
        view = {k: dict(symbol=g["symbol"], pside=g["pside"], qty=_fmt(self._leg_qty(g)), ids=g["ids"]) for k, g in self.legs.items()
                if g["state"] in ("OPEN", "CLOSING") and g.get("qty")}
        rec = reconcile(view, ex, expect_on_exchange=True, now=now)
        for f in rec.findings:
            if f.kind == "missing_protection":
                leg = self.legs.get(f.data["leg"])
                if leg and leg["state"] == "OPEN":
                    self._protect(leg, f.data["which"])
            elif f.kind == "missing_position":
                for leg in [g for g in self.legs.values() if (g["symbol"], g["pside"]) == (f.data["symbol"], f.data["pside"])
                            and g["state"] == "OPEN"]:
                    s = {w: self._algo_state(leg, w) for w in "ST"}
                    fired = [w for w in "ST" if s[w][0] == "triggered"]
                    if fired:
                        w = fired[0]
                        other = "T" if w == "S" else "S"
                        if s[other][0] == "open":
                            self._cancel(leg, other)                         # the sibling must not stay behind on the exchange
                        body = s[w][1]
                        px = float(body.get("actualPrice") or body.get("avgPrice") or body.get("triggerPrice") or 0) or \
                            float(leg["sl_price" if w == "S" else "tp_price"])
                        self._finish(leg, px, body.get("actualOrderId"), "sl" if w == "S" else "tp", "exchange order (found on recovery)", now)
                    else:
                        leg["state"] = "UNEXPLAINED"
                        self._save()
                        self._halt(f"{leg['key']}: position is gone from the exchange and no protective order fired", "reconcile")
        if self.safety is not None:
            self.safety.check_reconciliation(rec)
        return rec

    # ------------------------------------------------------------------ cycle
    def step(self, now, sigs, px, c1h, prices_ok=True) -> None:
        arm = load_arm(self.state_dir)
        self.book.capital = arm.capital_per_strategy if arm else 0.0     # not armed -> size 0 -> nothing can open
        self.retry_pending(now)
        self.book.step(now, sigs, px, c1h, prices_ok=prices_ok)

    # ------------------------------------------------------------------ dashboard
    def open_rows(self, prices: dict) -> list[dict]:
        rows = []
        for leg in self.legs.values():
            if leg["state"] not in ("OPEN", "CLOSING") or not leg.get("entry_price"):
                continue
            cur, d, q = prices.get(leg["coin"]), leg["dir"], float(leg["qty"])
            pnl = None if cur is None else d * (cur - leg["entry_price"]) * q
            held = (self._now() - pd.Timestamp(leg["entry_time"])).total_seconds() / 3600
            rows.append(dict(strategy=leg["name"], coin=leg["coin"], side="long" if d > 0 else "short", entry_price=leg["entry_price"],
                             current_price=cur, pnl_usd=None if pnl is None else round(pnl, 2),
                             pnl_pct=None if cur is None else round(100 * d * (cur / leg["entry_price"] - 1), 3),
                             held_hours=round(held, 2), entry_time=leg["entry_time"], qty=leg["qty"],
                             protected=leg["protect"]["S"] == "NEW" and leg["protect"]["T"] == "NEW", closing=leg["state"] == "CLOSING",
                             alert=leg.get("alert")))
        return sorted(rows, key=lambda r: r["entry_time"], reverse=True)

    def effective_trades(self) -> list[dict]:
        """The trade records with exchange-verified corrections laid over them at READ time. The original records (state/demo_exec/
        exec_legs.json) are never rewritten: corrections live in their own file, state/demo_exec/corrections.json, with the reason."""
        return apply_corrections(self.trades, self.folder)

    def recent_trades(self, n=25) -> list[dict]:
        return list(reversed(self.effective_trades()[-n:]))

    def summary(self) -> dict:
        kinds: dict[str, int] = {}
        for r in self.journal.records:
            kinds[r["status"]] = kinds.get(r["status"], 0) + 1
        return dict(mode="demo", journaled=len(self.journal.records), by_status=kinds, open_legs=len(self.legs), trades=len(self.trades),
                    duplicates_refused=self.journal.duplicates_refused, armed=load_arm(self.state_dir) is not None)


class _Hooks:
    """What the Book calls. The executor decides what actually happens on the exchange."""

    def __init__(self, ex: DemoExecutor):
        self.ex = ex

    def on_open(self, p, now):
        return self.ex.open_leg(p, now)

    def on_close(self, rec, now):
        self.ex.close_leg(rec, now)


def maybe_build_executor(settings, rules, safety, marks=None, transport=None, folder: Path | None = None) -> DemoExecutor | None:
    """The executor exists only when execution is explicitly on AND armed. Otherwise None (execution disabled, the default)."""
    if settings.execution_mode != "demo" or not settings.keys_configured:
        return None
    if load_arm(settings.state_dir) is None:
        return None
    from ..config import ExecConfig

    def factory(gate):
        return OrderClient(settings, gate, transport=transport)

    return DemoExecutor(folder or settings.state_dir / "demo_exec", ExecConfig(), rules, factory, settings.state_dir, safety, marks=marks)
