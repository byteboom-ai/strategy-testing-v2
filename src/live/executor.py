"""Demo order execution: turns the Book's decisions into real orders on the Binance DEMO futures account.

DISABLED BY DEFAULT. Orders can only be sent when ALL of these hold: V2_EXECUTION_MODE=demo, V2_BINANCE_TRADING_MODE=demo, the demo
hosts, and for a NEW trade also an arm file (state_v2/ARMED.json, created by `scripts/arm_execution.py`) naming the allowed symbols and
size caps, and no halt. Exits, cancels and stop-losses are blocked by neither a halt nor a missing arm file: disarming or halting must never
leave a position unmanaged. Without an armed symbol they are allowed only for a trade that is still open in our own records.

Per leg (one strategy x coin):  write-ahead journal -> MARKET entry -> read the fill -> stop-loss placed from the REAL fill price,
as a conditional order with the filled quantity (there is no take-profit) -> later: cancel the stop, MARKET exit (4h/24h/signal rules come
from the Book; an exchange-side stop that fired is detected and recorded).

Several strategies share ONE Binance position per coin and side, so every leg keeps its own account of quantity:
    still open = entry fill - what its own exit orders sold - what its own stop-loss sold       (each booked exactly once, from Binance)
No order, exit or stop, is ever larger than that, and no stop is placed before it is known what the previous one did.
Duplicate protection: deterministic client ids + a journal that is
written BEFORE every send and refuses an id it has seen; after an unknown outcome the order is looked up by its client id,
never blindly re-sent. All state is in files in its own folder (separate from the paper state).
"""
from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import asdict, dataclass, replace
from decimal import Decimal
from pathlib import Path

import pandas as pd

from .accounting import FUNDING_GRACE_MS, holders_at, order_cost, split_funding, trade_result
from .backup import daily_backup
from .book import Book
from .execution import Journal, SymbolRules, _fmt, client_ids
from .orders import ALGO, FUNDING_RATE, INCOME, ORDER, TRADES, ExecutionDisabled, InvalidOrder, OrderClient
from .demo import DemoError
from .instance import initialized
from .readiness import entry_blocks
from .safety import SafetyGuard, flatten_plan, reconcile  # noqa: F401
from .tradedb import DB_FILE, TradeDB
from .fsutil import replace_with_retry, set_aside
from .venue import refuse_production

log = logging.getLogger("live.executor")

ARM_FILE = "ARMED.json"
MARGIN_BUFFER = 1.05
MAX_MARK_DEVIATION = 0.01
RETRY_BACKOFF = (15, 30, 60, 120, 300)     # seconds between exit retries (the last value repeats): controlled, never a tight loop
TOL = 1e-9
UNKNOWN_KINDS = ("timeout", "disconnected", "server", "unexpected")
ABSENT_CODES = (-2013, -2011)
# conditional-order statuses. Binance does not document them all, so anything not listed here is "unknown", never "cancelled"
TRIGGERED = {"TRIGGERING", "TRIGGERED", "FINISHED", "EXECUTED", "FILLED", "PARTIALLY_FILLED"}
OPEN = {"NEW", "WORKING", "ACTIVE"}
CANCELLED = {"CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}
FINAL = ("FILLED", "EXPIRED", "EXPIRED_IN_MATCH", "CANCELED", "REJECTED")      # a normal order that will not fill any further
DOUBT_ALERT_S = 60.0            # a stop whose result stays unknown for this long is reported to a person
UNCOVERED_ALERT_S = 10.0        # an open trade without an active stop-loss on Binance for this long: critical alert, no new trades
UNCOVERED_CLOSE_S = 60.0        # ... for this long: the last resort. A stop is placed for what Binance shows of the trade; if Binance refuses it,
#                                 the trade is closed at market for its own quantity (see _last_resort)
NEW_POSITION_S = 120.0          # a position this young that Binance does not show is looked for again, not written off
ABSENT_RECHECK_S = 2.0          # "not there" straight after an unclear answer is asked a second time: the demo can show a new order late
STOP_CHECK_S = 20.0             # the stop-loss of every open trade is looked up by its own id this often (finds a stop cancelled by hand)
UNCONFIRMED_WAIT_S = 15.0       # a stop Binance accepted but does not show yet is waited for this long before another one may be placed
UNPROTECTED_RETRY_S = 15        # an exit that did not finish and left the trade without a stop-loss is tried again at least this often
FAST_LOOK_S = 300.0             # for this long after a trade lost its stop-loss it is looked at every few seconds, afterwards every cycle
RETRY_OUTCOMES = ("rate_limited", "not_placed")      # Binance took nothing. That is no refusal: the stop-loss is tried again
CLOCK_SLACK_MS = 300_000        # a time from Binance may differ this much from ours
FUNDING_EVERY_S = 300.0
FUNDING_OVERLAP_MS = 2 * 3_600_000        # payments that show up late are still found
FUNDING_WINDOW_MS = 2 * 86_400_000        # one request covers at most this much time
FUNDING_FINAL_MS = 600_000                # this long after the close no further payment is expected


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


def _ms(t) -> int:
    return int(pd.Timestamp(t).timestamp() * 1000)


def _is_absent(e: DemoError) -> bool:
    return e.kind == "rejected" and (e.code in ABSENT_CODES or "not exist" in e.message.lower())


def _order_id(body: dict):
    """The normal order Binance made of a conditional order when it fired (None = it has not fired)."""
    v = str(body.get("actualOrderId") or "").strip()
    return None if v in ("", "0", "None") else v


def _algo_status(body: dict) -> str:
    st = str(body.get("algoStatus") or body.get("status") or "").upper()
    if _order_id(body) or st in TRIGGERED:                                    # a real order exists: it fired, whatever the status says
        return "triggered"
    return "open" if st in OPEN else "cancelled" if st in CANCELLED else "unknown"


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


def unfinished_trades(folder: Path) -> list[str]:
    """The trades that our records in `folder` say are not finished, for people to read. Records that cannot be read count as one."""
    p = Path(folder) / "exec_legs.json"
    try:
        legs = json.loads(p.read_text(encoding="utf-8")).get("legs", {}) if p.exists() else {}
        return [f"{g['name']} {g['coin']} {'long' if g['dir'] > 0 else 'short'}" for g in legs.values() if g["state"] not in ("CLOSED", "NOT_PLACED")]
    except Exception:  # noqa: BLE001
        return [f"unknown ({p.name} cannot be read)"]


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
                 safety: SafetyGuard | None = None, marks=None, sleep=time.sleep, name: str = "exec", settings_check: bool = False):
        self.folder, self.state_dir, self.cfg, self.rules = Path(folder), Path(state_dir), cfg, rules
        self.safety, self.marks, self.sleep = safety, marks, sleep
        self.settings_check = settings_check       # before a new trade: hedge mode, 1x leverage and the tested margin type are read from Binance
        self.journal = Journal(self.folder / f"{name}_journal.json", mode="demo-orders")
        self.legs_path = self.folder / f"{name}_legs.json"
        self.legs: dict[str, dict] = {}
        self.trades: list[dict] = []
        self.funding: dict = dict(seen={}, checked_until=None, unallocated=[])     # which payments were already shared out over the trades
        self._funding_next = None
        self._backup_day = None
        self.gaps: dict = dict(count=0, long=0, longest_s=0.0, last=None, recent=[])        # every time a trade had no stop-loss on Binance
        self.last_write = 0.0                      # when the last order change was sent (wall clock)
        self.atr_now: dict[str, float] = {}        # "sid:COIN" -> ATR of that strategy's newest completed candle (as used for its entries)
        self.signal_prices = None                  # production prices, ONLY to compare with the demo price before an entry
        self.entry_block = ""                      # why no new trade may be opened now (the start-up check); "" = no such reason
        self.frozen_sides: set = set()             # (symbol, side) pairs that hold something unexplained: nothing is sent or decided there
        self.last_stop_outcome = None              # what Binance answered to the last stop-loss that was put back (see _restore)
        self._stop_seen: dict[str, dict] = {}      # trade -> when its stop-loss was last asked for and last seen active (this run only)
        self._load()
        self.db = TradeDB(self.folder / DB_FILE, self.state_dir)  # permanent copy for reading and sharing; never read by the bot
        self._check_journal()
        self.db.write(self.effective_trades(), self.journal.records, safety.events() if safety else ())
        self.journal.on_change = lambda r: self.db.write(orders=[r])
        if safety is not None:
            safety.on_event = lambda e: self.db.write(events=[e])
        self.client: OrderClient = client_factory(self.gate)
        arm = load_arm(self.state_dir)
        capital = arm.capital_per_strategy if arm else 0.0
        # the execution book always waits for FRESH signals (decision: no entry for signals that were already on at start)
        self.book = Book(cfg, self.folder / f"{name}_book.json", capital, enter_existing=False, broker=_Hooks(self))
        self.book.frozen = lambda p: (f"{p['coin']}USDT", "LONG" if p["dir"] > 0 else "SHORT") in self.frozen_sides

    # ------------------------------------------------------------------ persistence
    def _load(self) -> None:
        try:
            d = json.loads(self.legs_path.read_text(encoding="utf-8"))
            self.legs, self.trades = d.get("legs", {}), d.get("trades", [])
            self.funding.update(d.get("funding") or {})
            self.gaps.update(d.get("protection") or {})
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001  (never replace a damaged execution record silently)
            log.error("execution legs file unreadable; kept as %s", set_aside(self.legs_path).name)
            if self.safety:
                self.safety.halt("execution state file unreadable (moved aside)", "system")

    def _check_journal(self) -> None:
        """The journal is what stops an order id from being used twice and what tells our orders from others'. If its file was unreadable, or it
        does not know the entry order of a trade that is still in the legs file, the records are put back from the SQLite copy and the legs file,
        and new entries are halted until a person has looked. Exits, stops and time limits go on."""
        lost = [g["ids"]["E"] for g in self.legs.values() if self.journal.get(g["ids"]["E"]) is None]
        if self.journal.damaged is None and not lost:
            return
        kinds, found = dict(E="entry", S="stop_loss", X="exit"), []
        for g in [*self.legs.values(), *self.trades]:
            own = g.get("ids") or dict(E=g.get("trade_id"))
            cids = [own.get("E"), own.get("S"), *(g.get("old_ids") or []), *(g.get("restoring") or {}).values(),
                    *(x["xid"] for x in g.get("exit_orders") or []), *(c.get("id") for c in g.get("closings") or [])]
            unsure = "ids" in g and not g.get("qty")                         # its entry may or may not have filled: looked up like any unfinished order
            found += [dict(time=g.get("entry_time"), client_id=c, kind=kinds.get(c[0], "exit"), strategy=g.get("name") or g.get("strategy"), sid=g.get("sid"),
                           coin=g.get("coin"), position_key=g["key"], request=dict(symbol=g.get("symbol")),
                           status="UNKNOWN" if unsure and c[0] == "E" else "FILLED" if c[0] == "E" else "RECOVERED", reason="put back after a damaged journal")
                      for c in cids if c]
        n = self.journal.restore([*found, *self.db.order_records()])         # (the full copy wins over the short record from the legs file)
        kept = f"kept as {self.journal.damaged.name}" if self.journal.damaged else "it did not know " + ", ".join(lost[:3])
        log.error("order journal damaged (%s); %d record(s) put back", kept, n)
        self._halt(f"order journal damaged ({kept}); {n} order record(s) put back from the database and the trade records. Check them, then resume", "system")

    def _save(self) -> None:
        _write(self.legs_path, dict(legs=self.legs, trades=self.trades[-300:], funding=self.funding, protection=self.gaps))      # one file: always consistent

    # ------------------------------------------------------------------ gate (called by the order client before every write)
    def gate(self, kind: str, params: dict) -> None:
        if not initialized(self.state_dir):
            raise ExecutionDisabled("the first-start account check has not passed")
        if kind == "entry" and self.entry_block:
            raise ExecutionDisabled(self.entry_block)
        if self._frozen_request(kind, params):
            raise ExecutionDisabled(f"{params.get('symbol')}: this coin and side hold something V2 cannot match to its records; nothing is sent there")
        arm = load_arm(self.state_dir)
        why = "not armed" if arm is None else "" if params.get("symbol") in arm.symbols else f"{params.get('symbol')} is not an armed symbol"
        if why and (kind == "entry" or not self._for_recorded_trade(kind, params)):
            raise ExecutionDisabled(why)
        if kind == "entry" and self.safety is not None and self.safety.halted():
            raise ExecutionDisabled("trading is halted: no new entries")

    def _frozen(self, leg) -> bool:
        return (leg["symbol"], leg["pside"]) in self.frozen_sides

    def _frozen_request(self, kind: str, params: dict) -> bool:
        sym = params.get("symbol")
        if kind != "cancel":
            return (sym, params.get("positionSide")) in self.frozen_sides
        own = [g for g in self.legs.values() if params.get("clientAlgoId") in (g["ids"]["S"], *(g.get("old_ids") or []))]
        return any(self._frozen(g) for g in own) if own else any(s == sym for s, _ in self.frozen_sides)

    def _for_recorded_trade(self, kind: str, params: dict) -> bool:
        """Is this exit, stop-loss or cancel for something in our own records? (Every id is written to disk before it is sent.)"""
        cid = params.get("newClientOrderId") or params.get("clientAlgoId")
        if kind == "cancel":
            return self.journal.get(cid) is not None
        for g in self.legs.values():
            own = {g["ids"]["S"], *(g.get("restoring") or {}).values()} if kind == "stop" else {x["xid"] for x in g.get("exit_orders") or []}
            if cid in own and (g["symbol"], g["pside"]) == (params["symbol"], params["positionSide"]) and g.get("qty"):
                return Decimal(params["quantity"]) <= Decimal(g["qty"])
        return False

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
        """What is still open of this leg, from its own account: entry fill - its exit orders - its stop-loss."""
        sold = sum((Decimal(r["executed"]) for r in leg.get("exit_orders") or [] if r["status"] == "FINAL"), Decimal(0))
        sold += sum((Decimal(f["qty"]) for f in leg.get("stop_fills") or []), Decimal(0))
        return max(Decimal(str(leg["qty"])) - sold, Decimal(0))

    def _sharing(self, sym, pside, exclude: str | None = None) -> list[dict]:
        """The open legs that share one Binance position."""
        return [g for k, g in self.legs.items() if k != exclude and g.get("qty") and (g["symbol"], g["pside"]) == (sym, pside)
                and g["state"] in ("OPEN", "CLOSING")]

    def _others_qty(self, leg) -> float:
        """Size that OTHER legs on the same symbol and side account for (they share one exchange position)."""
        return sum(float(self._leg_qty(g)) for g in self._sharing(leg["symbol"], leg["pside"], leg["key"]))

    def total_open_notional(self) -> float:
        """What Version 2's unfinished trades add up to, for the total limit. A trade that is gone from the exchange without an explanation
        (UNEXPLAINED) is not counted: Binance shows nothing of it, and it stays on record only for a person to look at."""
        return sum(float(self._leg_qty(g)) * g["entry_price"] for g in self.legs.values()
                   if g.get("qty") and g.get("entry_price") and g["state"] != "UNEXPLAINED")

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
            if e.kind == "rate_limit":                                 # Binance took nothing. That is no refusal of THIS order: the caller tries again
                self._order_result(False)
                self.journal.update(cid, status="NOT_PLACED", error="rate limit: Binance did not take the request", code=e.code)
                return "rate_limited", None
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
        """Unknown outcome: look the order up by its client id. Never re-send blindly. "Not there" counts only when Binance says it twice,
        ABSENT_RECHECK_S apart: straight after an unclear answer the order may exist and simply not be shown yet."""
        absent = errors = 0
        while errors < 3:
            try:
                body = resolver()
                self.journal.update(cid, status="ACK", response=_slim(body), resolved_by_lookup=True)
                return "ok", body
            except DemoError as e:
                if _is_absent(e):
                    absent += 1
                    if absent >= 2:
                        self.journal.update(cid, status="NOT_PLACED", error="confirmed absent on the exchange (asked twice)")
                        return "not_placed", None
                    self.sleep(ABSENT_RECHECK_S)
                    continue
                errors += 1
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
        if old is not None and old["state"] in ("PLANNED", "UNKNOWN", "OPEN", "CLOSING"):
            return False                                                # the previous trade of this strategy and coin is not finished: never lose its record
        if self.journal.get(ids["E"]) is not None:
            return False                                                # id seen before (rejected / not placed): never re-send
        sym = f"{p['coin']}USDT"
        leg = dict(key=key, sid=p["sid"], name=p["name"], coin=p["coin"], symbol=sym, dir=int(p["dir"]), ids=ids, state="PLANNED",
                   pside="LONG" if p["dir"] > 0 else "SHORT", close_side="SELL" if p["dir"] > 0 else "BUY", ref_price=float(p["entry_price"]),
                   sl_dist=abs(p["entry_price"] - p["sl"]) if p.get("sl") else None,
                   tp_dist=abs(p["tp"] - p["entry_price"]) if p.get("tp") else None,     # the take-profit is a price the bot watches, not an order
                   entry_time=_iso(now), protect=dict(S="NONE"), exit_attempts=0, exit_orders=[], fails=0, next_try=None, book_pos=dict(p), manual=bool(p.get("manual")))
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
        if old is not None and old["state"] == "UNEXPLAINED":
            self._finish(old, now, "unexplained")                       # keep its record (what is proven, the rest left empty) before the key is used again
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
        # From here the position EXISTS on the exchange. Whatever goes wrong next (fill price unknown, stop-loss refused or not confirmed,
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

    def open_together(self, ps: list, now) -> bool:
        """Asked by the book before it opens both sides of a hedge in one step (Pairs trading: long one coin, short the other).
        Every check an entry must pass is made for each side first, with nothing sent, and the total limit and the margin are checked for
        the SUM of them. One side that cannot be opened blocks all: each gets a BLOCKED record that says why, and nothing is sent.
        What cannot be foreseen here is Binance itself refusing the second order after the first has filled: see one_sided."""
        found, extra = [], 0.0
        for p in ps:
            sym, ids, old = f"{p['coin']}USDT", client_ids(p["entry_key"]), self.legs.get(p["key"])
            why, checks = [], {}
            if old is not None and old.get("ids", {}).get("E") == ids["E"]:
                pass                                                     # this very entry exists already: open_leg takes it over
            elif old is not None and old["state"] in ("PLANNED", "UNKNOWN", "OPEN", "CLOSING"):
                why = ["the previous trade of this strategy and coin is not finished"]
            elif self.journal.get(ids["E"]) is not None:
                why = ["this entry was tried before"]
            elif p.get("carry"):
                why = ["Funding Carry runs last"]
            else:
                plan = self._plan(p, sym, extra)
                why, checks = list(plan["blocked"]), plan["checks"]
                extra += float(checks.get("notional") or 0.0)
            found.append((p, sym, ids, why, checks))
        bad = [(p, why) for p, _, _, why, _ in found if why]
        if not bad:
            return True
        for p, sym, ids, why, checks in found:
            if self.journal.get(ids["E"]) is not None:
                continue
            other = "; ".join(f"{q['coin']}: {', '.join(w)}" for q, w in bad if q is not p)
            reason = "; ".join(why + ([f"the other side of the pair cannot be opened ({other})"] if other else [])) + "; both sides open together or not at all"
            stub = dict(name=p["name"], sid=p["sid"], coin=p["coin"], key=p["key"])
            self.journal.add(self._rec(now, "entry", stub, {"newClientOrderId": ids["E"], "symbol": sym}, "BLOCKED", reason=reason, checks=checks))
        log.warning("pair not opened: %s", "; ".join(f"{p['coin']}: {', '.join(w)}" for p, w in bad))
        return False

    def one_sided(self, opened: list, failed: list, now) -> None:
        """Both sides had passed every check, one was opened, and then the exchange did not take the other. The open side is NOT closed
        here: it has its stop-loss, and how long a trade must stay open is the manager's rule, not this program's. New trades are halted
        and a person is told, on the trade itself."""
        text = (f"{opened[0]['name']}: {', '.join(p['coin'] for p in opened)} was opened but {', '.join(p['coin'] for p in failed)} was not. "
                "The pair is one-sided: the open side is not hedged. It keeps its stop-loss and its time limit; a person decides whether to close it")
        for p in opened:
            leg = self.legs.get(p["key"])
            if leg is not None:
                self._alarm(leg, "CRITICAL " + leg["key"] + ": " + text, "pair")
        self._note("pair-one-sided", text)

    def _plan(self, p, sym, extra: float = 0.0) -> dict:
        """extra: the notional of entries that are to be opened together with this one (the other side of a pair) and are not open yet."""
        arm = load_arm(self.state_dir)
        r, checks, blocked = self.rules.get(sym), {}, []
        if self.entry_block:
            return dict(blocked=[self.entry_block], checks={})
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
        if r.max_qty is not None and qty > r.max_qty:
            blocked.append("above the symbol's largest market order")
        if p.get("sl") and abs(Decimal(repr(price)) - Decimal(repr(float(p["sl"])))) < 2 * r.tick:
            blocked.append("the stop-loss would be closer than two price steps of this coin")
        if notional > arm.max_order_notional:
            blocked.append(f"notional {notional:.2f} above the per-order cap {arm.max_order_notional:.2f}")
        if self.total_open_notional() + extra + notional > arm.max_total_notional:
            blocked.append("would exceed the total exposure cap")
        marks = self.marks() if callable(self.marks) else (self.marks or {})
        mk = marks.get(sym)
        seen = price if self.signal_prices is None else self.signal_prices.get(p["coin"])     # the market the strategy looked at
        if not seen:
            blocked.append("no production price to compare with the demo price")
        elif mk and abs(seen / mk - 1) > MAX_MARK_DEVIATION:
            blocked.append("price differs from the exchange mark price by more than 1%")
        avail = self.available_margin()
        need = notional * MARGIN_BUFFER
        checks.update(margin_needed=round(need, 2), margin_available=avail)
        if avail is None:
            blocked.append("available margin could not be read")
        elif avail < need + extra * MARGIN_BUFFER:
            blocked.append(f"insufficient margin ({avail:.2f} available, {need + extra * MARGIN_BUFFER:.2f} needed)")
        if self.settings_check and not blocked:                         # last, and only for an order that would otherwise go out: three GETs
            found = entry_blocks(self.client, sym)
            checks.update(account_settings="as tested" if not found else "NOT as tested")
            blocked += found
        return dict(blocked=blocked, checks=checks, qty=_fmt(qty))

    def _complete_entry(self, leg, body, now) -> None:
        """Entry filled: record the REAL quantity and price (never 0 or a guess), place the stop-loss, confirm it is active.
        Raises (EntryFillUnknown / ProtectionFailed) when any of that cannot be established: the caller then closes the position."""
        qty = Decimal(str(body["executedQty"]))
        leg.update(state="OPEN", qty=_fmt(qty), entry_order_id=body.get("orderId"), entry_time=_iso(now), entry_price=0.0)
        self._save()                                                      # the leg exists with its real size even if the price is unknown
        qty, avg, src, fills = self._entry_fill(leg, body, qty)
        d = leg["dir"]
        r = self.rules[leg["symbol"]]
        done = body.get("updateTime")
        at = fills["ms"] if fills and fills["ms"] and (fills["complete"] or not done) else done       # the LAST fill, also when not all are shown
        at, known = self._event_ms(leg, at, now)
        leg.update(qty=_fmt(qty), entry_price=avg, entry_fee=None if not fills else round(fills["commission"], 8),
                   entry_fills=dict(fills, qty=_fmt(fills["qty"])) if fills and fills["complete"] else None, entry_ms=at,
                   # from here on prices may trigger the stop. No time from Binance: the moment we know of the fill, never one before it
                   fill_time=_iso(pd.Timestamp(at, unit="ms", tz="UTC") if known else max(pd.Timestamp(now), self._now())),
                   entry_slippage_usd=round(d * (avg - leg["ref_price"]) * float(qty), 4))
        if leg.get("sl_dist"):
            leg["sl_price"] = _fmt(r.price_round(avg - d * leg["sl_dist"]))
        if leg.get("tp_dist"):
            leg["tp_price"] = _fmt(r.price_round(avg + d * leg["tp_dist"]))                       # the same distance, from the real fill price
        self.journal.update(leg["ids"]["E"], status="FILLED", fill=dict(qty=_fmt(qty), avg_price=avg, price_source=src,
                                                                         fee=leg["entry_fee"]))
        self._save()
        if not leg.get("sl_price") or not float(leg["sl_price"]) > 0:
            raise ProtectionFailed("the stop price could not be computed from the fill")
        if not self._protect(leg):
            raise ProtectionFailed("stop-loss could not be placed")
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
        """The stop-loss must be confirmed ACTIVE on the exchange (the demo can take a moment to show a new order)."""
        for attempt in range(5):
            if attempt:
                self.sleep(1.0)
            if self._algo_state(leg)[0] == "open":
                return
        raise ProtectionFailed("stop-loss not confirmed active on the exchange")

    def _apply_to_book(self, p, leg) -> None:
        p.update(entry_price=leg["entry_price"], qty=float(leg["qty"]), notional=round(float(leg["qty"]) * leg["entry_price"], 4),
                 sl=float(leg["sl_price"]), fill_time=leg["fill_time"])
        if leg.get("tp_price"):
            p.update(tp=float(leg["tp_price"]))
        leg["book_pos"] = dict(p)
        self._save()

    def _adopt(self, p, leg) -> bool:
        if leg["state"] in ("NOT_PLACED", "CLOSED"):
            return False
        if leg.get("entry_price"):
            p.update(entry_price=leg["entry_price"], qty=float(leg["qty"]), entry_time=leg["entry_time"],
                     notional=round(float(leg["qty"]) * leg["entry_price"], 4))
            if leg.get("sl_price"):
                p.update(sl=float(leg["sl_price"]))
            if leg.get("tp_price"):
                p.update(tp=float(leg["tp_price"]))
            if leg.get("fill_time"):
                p.update(fill_time=leg["fill_time"])
        return True

    # ------------------------------------------------------------------ the stop-loss
    def _stop_params(self, leg, cid: str, qty) -> dict:
        return dict(algoType="CONDITIONAL", symbol=leg["symbol"], side=leg["close_side"], positionSide=leg["pside"], type="STOP_MARKET",
                    quantity=str(qty), triggerPrice=leg["sl_price"], workingType="MARK_PRICE", clientAlgoId=cid)

    def _protect(self, leg) -> bool:
        """The first stop-loss of a new trade, for the quantity that really filled."""
        cid = leg["ids"]["S"]
        params = self._stop_params(leg, cid, leg["qty"])
        if self.journal.get(cid) is None:
            self.journal.add(self._rec(self._now(), "stop_loss", leg, params, "PLANNED"))
        leg["protect"]["S"] = "SENT"                                      # write-ahead: from here on it may exist, so it is always looked up
        self._save()
        for _ in range(3):
            outcome, body = self._send(cid, "POST", ALGO, params, self._algo_resolver(cid))
            if outcome == "ok":
                leg["protect"]["S"] = "NEW"
                self._save()
                return True
            if outcome in ("rejected", "blocked", "unresolved"):
                break
            self.sleep(0.5)                                              # confirmed not placed: same id may be tried again
        leg["protect"]["S"] = "UNKNOWN" if outcome == "unresolved" else "MISSING"
        self._save()
        log.error("stop-loss order for %s could not be placed (%s)", leg["key"], outcome)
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
            if key not in self.legs or leg["state"] != "CLOSING":
                break
            try:
                self._exit_leg(leg, now)
            except Exception as e:  # noqa: BLE001
                log.error("%s: emergency close attempt failed (%s)", key, type(e).__name__)
                leg["exit_attempts"] = leg.get("exit_attempts", 0) + 1
                self._save()
        flat = key not in self.legs and self._verify_flat(sym, pside, exclude=key)
        rec = self._rec(now, "emergency_close", leg, {"newClientOrderId": f"V-{eid}"}, "FLAT" if flat else "NOT_FLAT", why=why)
        if not self.journal.add(rec):
            self.journal.update(f"V-{eid}", status="FLAT" if flat else "NOT_FLAT", why=why)
        if not flat:
            self._halt(f"{key}: position NOT confirmed flat after emergency close - check the exchange", "exit-failed")
            log.error("%s: not confirmed flat after emergency close", key)
        return flat

    # ------------------------------------------------------------------ one shared Binance position: whose quantity is it?
    def _position_qty(self, sym, pside) -> float | None:
        try:
            rows = self.client._signed("futures", "/fapi/v3/positionRisk")
            return sum(abs(float(r["positionAmt"])) for r in rows if r.get("symbol") == sym and r.get("positionSide") == pside)
        except Exception:  # noqa: BLE001
            return None

    def _verify_flat(self, sym, pside, exclude: str | None = None, tries: int = 8) -> bool:
        """True when the exchange shows no more size on this symbol/side than our OTHER open legs explain (the demo is slow to update)."""
        others = sum(float(self._leg_qty(g)) for g in self._sharing(sym, pside, exclude))
        for i in range(tries):
            if i:
                self.sleep(1.5)
            q = self._position_qty(sym, pside)
            if q is not None and q <= others + 1e-9:
                return True
        return False

    def _ours(self, leg, now, need) -> tuple[float | None, str]:
        """What Binance shows for THIS trade: the shared position minus what the other trades on it still own by our records.
        Less than `need` may only mean that another trade's stop has fired, or that the demo shows a change late: so the other stops are
        settled first and the position is read again a few times. (None, why) = it cannot be told now, so nothing may be sent."""
        v = 0.0
        for i in range(4):
            if i:
                self.sleep(1.5)
            pos = self._position_qty(leg["symbol"], leg["pside"])
            if pos is None:
                return None, "the position could not be read from Binance"
            v = max(pos - self._others_qty(leg), 0.0)
            if v + TOL >= float(need):
                break
            if i == 0:
                for g in self._sharing(leg["symbol"], leg["pside"], leg["key"]):
                    if self._settle_stop(g, now) in ("pending", "unknown"):
                        return None, f"the stop-loss of {g['key']}, on the same position, may have fired and Binance does not show yet what it sold"
        return v, ""

    # ------------------------------------------------------------------ what did the stop-loss do?
    def _algo_state(self, leg) -> tuple[str, dict]:
        """'open' | 'triggered' | 'cancelled' | 'absent' | 'unknown' for this trade's stop-loss order. A status we do not know is 'unknown',
        never 'cancelled': treating a fired stop as cancelled would sell the same quantity twice."""
        if leg["protect"].get("S") in ("NONE", "MISSING", "FILLED"):
            return "absent", {}
        try:
            body = self.client.request("GET", ALGO, {"clientAlgoId": leg["ids"]["S"]})
        except DemoError as e:
            return ("absent" if _is_absent(e) else "unknown"), {}
        return _algo_status(body), body

    def _stop_fill(self, leg, body, now) -> dict | None:
        """What a fired stop-loss really sold, from the real order Binance made of it. None = not final yet, or it cannot be read."""
        oid, sym = _order_id(body), leg["symbol"]
        if oid is None:
            return None
        base = dict(cid=leg["ids"]["S"], order_id=oid, trigger=float(leg["sl_price"]))
        try:
            o = self.client.request("GET", ORDER, {"symbol": sym, "orderId": oid})
        except DemoError as e:
            if not _is_absent(e):
                return None
            f = self._fills(sym, oid, float(body.get("quantity") or leg["qty"]), tries=2)        # the order record is gone: only a complete fill is proof
            if not f or not f["complete"]:
                return None
            ms, known = self._event_ms(leg, f.get("ms"), now)
            return dict(base, qty=_fmt(f["qty"]), px=f["avg"], ms=ms, time_known=known)
        if str(o.get("status", "")).upper() not in FINAL:
            return None
        try:
            qty = Decimal(str(o.get("executedQty") or 0))
        except ArithmeticError:
            return None
        px = o.get("avgPrice") if _valid_px(o.get("avgPrice")) else body.get("actualPrice")
        ms, known = self._event_ms(leg, o.get("updateTime"), now)
        return dict(base, qty=_fmt(qty) if qty > 0 else "0", px=float(px) if _valid_px(px) else None, ms=ms, time_known=known)

    def _settle_stop(self, leg, now) -> str:
        """Find out what this trade's stop-loss did and book its fill exactly ONCE in this trade's own record.
        -> 'settled' (it fired and is booked) | 'pending' (it fired, the result is not final) | 'open' | 'cancelled' | 'absent' | 'unknown'"""
        cid = leg["ids"]["S"]
        if any(f["cid"] == cid for f in leg.get("stop_fills") or []):
            return "settled"                                                 # a repeated event changes nothing
        st, body = self._algo_state(leg)
        if st != "triggered":
            if st == "unknown":
                self._doubt(leg, now, "Binance does not say whether its stop-loss is still active")
            elif st == "open":
                self._calm(leg)
            return st
        fill = self._stop_fill(leg, body, now)
        if fill is None:
            self._doubt(leg, now, "its stop-loss has fired but Binance does not show what it sold")
            return "pending"
        if self._executed(leg) <= 0:                                          # nothing of ours closed anything before it: the stop ended this trade
            leg["book_reason"] = "sl"
        leg.setdefault("stop_fills", []).append(fill)
        leg["protect"]["S"] = "FILLED"
        leg["remaining"] = _fmt(self._leg_qty(leg))
        self.journal.update(cid, status="FILLED" if Decimal(fill["qty"]) > 0 else "NOT_FILLED", fill=dict(qty=fill["qty"], avg_price=fill["px"]))
        self._calm(leg)
        self._save()
        log.warning("%s: stop-loss fired, sold %s, %s left", leg["key"], fill["qty"], leg["remaining"])
        return "settled"

    def _after_stop(self, leg, now) -> None:
        """The stop-loss fired and is booked. Everything sold: the trade is over. Only a part: close the REST of this trade, never more."""
        if self._leg_qty(leg) <= 0:
            return self._finish(leg, now)
        leg.update(state="CLOSING", next_try=None)
        self._save()
        self._exit_leg(leg, now)

    def _doubt(self, leg, now, what: str) -> None:
        """Something about the stop-loss cannot be confirmed. For a moment that is normal; after a minute a person must know."""
        since = leg.setdefault("doubt_since", _iso(now))
        if (pd.Timestamp(now) - pd.Timestamp(since)).total_seconds() >= DOUBT_ALERT_S:
            self._alarm(leg, f"CRITICAL {leg['key']}: {what}. Nothing new is sent for it until Binance answers. Check the exchange.")

    def _calm(self, leg) -> None:
        if leg.pop("doubt_since", None) is not None and leg.pop("alert", None) is not None and self.safety is not None:
            self.safety.clear_critical(leg["key"])

    def _alarm(self, leg, text: str, source: str = "protection") -> None:
        leg["alert"] = text
        log.error(text)
        self._halt(text, source)
        if self.safety is not None:
            self.safety.critical(leg["key"], text)
        self._save()

    # ------------------------------------------------------------------ watching the time a trade has no stop-loss on Binance
    def _note(self, kind: str, text: str) -> None:
        log.warning("%s: %s", kind, text)
        if self.safety is not None:
            self.safety.note(kind, text)

    def _gap_done(self, leg, now, cause: str) -> None:
        """The time without a stop-loss is over: a stop is active again, or the trade is closed. Counted; reported when it was long."""
        since = leg.pop("uncovered_since", None)
        if since is None:
            return
        secs, g = round(max(time.time() - float(since), 0.0), 3), self.gaps
        g.update(count=g["count"] + 1, longest_s=max(g["longest_s"], secs), last=dict(time=_iso(now), key=leg["key"], seconds=secs, cause=cause))
        g["recent"] = [*g["recent"][-19:], g["last"]]
        if secs >= UNCOVERED_ALERT_S:
            g["long"] += 1
            self._note("stop-gap", f"{leg['key']}: was without a stop-loss on Binance for {secs:.0f}s ({cause})")
        leg.pop("uncovered_why", None)
        if leg.pop("uncovered_alerted", None):
            leg.pop("alert", None)
            if self.safety is not None:
                self.safety.clear_critical(leg["key"])                       # (the halt itself stays until a person resumes)

    def _covered(self, leg) -> bool:
        return (leg["protect"].get("S") in ("NEW", "FILLED") and not leg.get("replacing") and not (leg.get("restoring") or {}).get("S")
                and not leg.get("stop_unconfirmed"))

    def watch_protection(self, now) -> None:
        """Every cycle, for every open trade: is its stop-loss active on Binance? If not: since when, and what is done about it.
          * at once, and every cycle: find out what its stop did and put one back (a stop that is being moved was carried on just before this,
            by resume_replacements; any other goes through the same careful steps as after a restart, _repair_stop);
          * after UNCOVERED_ALERT_S: critical alert, no new trades;
          * after UNCOVERED_CLOSE_S: _last_resort.
        The time is clock time and is kept on disk: a program that was off for an hour knows the trade was without a stop for an hour."""
        for leg in [g for g in list(self.legs.values()) if g["state"] == "OPEN" and g.get("qty") and g.get("sl_price") and not self._frozen(g)]:
            self._guarded(leg, now, "stop-loss watch", self._watch_one)      # (an error in one trade never stops the watch for the others)
        for key in [k for k in self._stop_seen if k not in self.legs]:
            self._stop_seen.pop(key)

    def _watch_one(self, leg, now) -> None:
        rp = leg.get("replacing")
        if self._covered(leg):
            if leg.get("uncovered_since") is not None:
                self._gap_done(leg, now, "its stop-loss is active again")
                self._save()
            found = self._stop_look(leg, now)
            if found == "triggered":
                return self._repair_stop(leg, now)                           # it fired: booked once, the trade is finished or its rest is closed
            if found == "open":
                return self._resize_stop(leg, now)                           # active, but for another quantity than is open of this trade
            if not found:
                return None
        elif rp and rp.get("stage") == "planned":
            return None                                                      # the old stop is still the active one
        first = leg.get("uncovered_since") is None
        secs = time.time() - float(leg.setdefault("uncovered_since", time.time()))
        if first:
            self._save()
        if not rp:
            st, body = self._algo_state(leg)
            fresh = leg.get("stop_unconfirmed") is not None and time.time() - float(leg["stop_unconfirmed"]) < UNCONFIRMED_WAIT_S
            if st == "open" and self._same_qty(body.get("quantity"), self._leg_qty(leg)) and not (leg.get("restoring") or {}).get("S"):
                leg["protect"]["S"] = "NEW"                                  # Binance shows it active: only our record was behind
                leg.pop("stop_unconfirmed", None)
            elif st == "open" and not (leg.get("restoring") or {}).get("S"):
                self._resize_stop(leg, now)                                  # active, but for another quantity than is open of this trade
            elif not (fresh and st == "absent"):                             # (accepted a moment ago and not shown yet: waited for, never doubled)
                self._repair_stop(leg, now)
            if self.legs.get(leg["key"]) is not leg or leg["state"] != "OPEN":
                return None                                                  # it fired, or the trade is being closed: the exit logic has it
            if self._covered(leg):
                self._gap_done(leg, now, "its stop-loss was put back")
                self._save()
                return None
        if secs >= UNCOVERED_ALERT_S and not leg.get("uncovered_alerted"):
            leg["uncovered_alerted"] = True
            self._alarm(leg, self._uncovered_text(leg, f"more than {UNCOVERED_ALERT_S:g} seconds"))
        if secs >= UNCOVERED_CLOSE_S:
            self._last_resort(leg, now, secs)

    def _stop_look(self, leg, now) -> str:
        """The record says this trade is protected. Is that still true on Binance? Asked by the stop's own id every STOP_CHECK_S, so a stop
        that somebody cancelled by hand, that fired, or that has the wrong quantity is found without waiting for the next account reading.
        -> "" (as recorded, or not asked this time) | "cancelled" | "triggered" | "open" (active, for another quantity).
        Cancelled: the time without a stop counts from the last moment it WAS seen active, not from now. "Does not exist" alone is not
        acted on here: the account reading must show the same (see reconcile_and_repair)."""
        if leg["protect"].get("S") != "NEW":
            return ""                                                        # FILLED: retry_pending finishes the trade
        t, cid = time.time(), leg["ids"]["S"]
        seen = self._stop_seen.get(leg["key"])
        if seen is None or seen["cid"] != cid:
            self._stop_seen[leg["key"]] = dict(cid=cid, seen=t, asked=t)     # placed or confirmed a moment ago (or the program just started)
            return ""
        if t - seen["asked"] < STOP_CHECK_S:
            return ""
        seen["asked"] = t
        st, body = self._algo_state(leg)
        if st == "open" and self._same_qty(body.get("quantity"), self._leg_qty(leg)):
            seen["seen"] = t
            return ""
        if st in ("unknown", "absent"):
            return ""
        if st == "cancelled":                                                # gone and never fired: from here on the trade is NOT protected
            leg["protect"]["S"] = "CANCELLED"
            leg["uncovered_since"] = seen["seen"]
            self._note("stop-gone", f"{leg['key']}: its stop-loss {cid} was cancelled on Binance, and not by this program. A new one is placed.")
            self._save()
        return st

    def _resize_stop(self, leg, now) -> None:
        """Its stop-loss is active, but for another quantity than is open of this trade: too much could sell another strategy's share, too
        little leaves a part without a stop. It is replaced by one of the right size, cancel first (_ensure_protection)."""
        left = self._leg_qty(leg)
        ours, why = self._ours(leg, now, left)
        if ours is None:
            return self._doubt(leg, now, f"its stop-loss is for the wrong quantity, and {why}")
        if ours <= TOL:
            return self._vanished(leg, now)
        qty = min(left, Decimal(str(round(ours, 8))))
        if self._ensure_protection(leg, qty):
            self._calm(leg)
            return None
        if leg["protect"]["S"] == "MISSING":                                 # refused: a trade never stays without a stop-loss
            self._emergency_close(leg, now, "its stop-loss had the wrong quantity and Binance refused a new one")
        else:
            self._doubt(leg, now, "its stop-loss had the wrong quantity and the new one is not confirmed yet")

    # ------------------------------------------------------------------ one trade's error never stops the work for the others
    def _guarded(self, leg, now, what: str, fn) -> None:
        try:
            fn(leg, now)
        except Exception as e:  # noqa: BLE001
            return self._leg_error(leg, now, what, e)
        if leg.get("error_alert") == what:                                   # the step that failed has now worked: its alert goes
            leg.pop("error_alert")
            if self.legs.get(leg["key"]) is leg and str(leg.get("alert") or "").startswith("CRITICAL " + leg["key"] + ": an internal error"):
                leg.pop("alert", None)
                if self.safety is not None:
                    self.safety.clear_critical(leg["key"])
            if self.legs.get(leg["key"]) is leg:
                self._save()

    def _leg_error(self, leg, now, what: str, e: Exception) -> None:
        """Something unexpected failed for ONE trade. A person is told, new trades stop, and the same step is tried again next cycle."""
        log.exception("%s: the %s failed (%s)", leg.get("key"), what, type(e).__name__)
        try:
            leg["error_alert"] = what
            self._alarm(leg, f"CRITICAL {leg['key']}: an internal error in the {what} ({type(e).__name__}). The other trades are not affected; "
                             "this step is tried again at the next cycle. Check the exchange.", "system")
        except Exception:  # noqa: BLE001  (even the alert failed: the loop must still go on to the other trades)
            log.exception("%s: the alert for that error could not be raised", leg.get("key"))

    def _uncovered_text(self, leg, how_long: str) -> str:
        a = leg.get("alert") or ""
        if a and "NO STOP-LOSS on Binance for" not in a:
            leg["uncovered_why"] = a.split(": ", 1)[-1]                      # what the step that failed said, without its heading
        return f"CRITICAL {leg['key']}: NO STOP-LOSS on Binance for {how_long}. " + (leg.get("uncovered_why") or "It could not be put back yet. Check the exchange.")

    def _last_resort(self, leg, now, secs: float) -> None:
        """A trade has had no stop-loss for UNCOVERED_CLOSE_S, and the usual steps did not bring one back. What can be made safe is made safe:
          * Binance shows LESS than this trade's quantity (that is what stops a replacement): a stop-loss is placed for what IS there. The
            difference stays an alert for a person. If Binance refuses that stop, the trade is closed at market (_replace_place does that);
          * Binance does not say whether a stop that was sent exists, or the position cannot be read: nothing can be sent safely. A second
            stop could sell another strategy's share, and a market close could close a trade that is in fact protected. The alert is repeated
            with the time, every cycle, until Binance answers; the steps above then run by themselves."""
        key = leg["key"]
        if leg.get("replacing") and not (leg.get("restoring") or {}).get("S"):
            self._replace_place(leg, now, what_is_there=True)
            if self.legs.get(key) is not leg or leg["state"] != "OPEN" or self._covered(leg):
                return None
        mins = int(secs // 60)                                               # (the text changes once a minute, not every cycle)
        self._alarm(leg, self._uncovered_text(leg, f"more than {mins} minute{'s' if mins != 1 else ''}"))

    # ------------------------------------------------------------------ exit
    def close_leg(self, rec: dict, now) -> None:
        leg = self.legs.get(rec["key"])
        if not leg or leg["state"] in ("CLOSED", "NOT_PLACED", "UNKNOWN"):
            return
        if self._frozen(leg):                                                # (the book does not decide an exit there; this is the second lock)
            log.error("%s: not closed, its coin and side hold something unexplained", leg["key"])
            return
        leg.update(state="CLOSING", book_reason=rec["reason"], exit_ref=rec.get("exit_price"))      # exit_ref: the price the decision was made at
        self._save()
        self._exit_leg(leg, now)

    def _cancel(self, leg) -> str:
        """Cancel this trade's stop-loss: 'cancelled' (it is gone and never fired) | 'triggered' | 'unknown'."""
        cid = leg["ids"]["S"]
        params = dict(symbol=leg["symbol"], clientAlgoId=cid)
        cc = f"CANCEL-{cid}"
        if self.journal.get(cc) is None:
            self.journal.add(self._rec(self._now(), "cancel_protective", leg, params, "PLANNED") | dict(client_id=cc))
        leg["cancel_at"] = time.time()                                       # on disk before it is sent: after a crash the time without a stop
        self._save()                                                         # is counted from here, not from the restart
        try:
            try:
                self.client.request("DELETE", ALGO, params)
            finally:
                self.last_write = time.time()
            st = "triggered" if self._algo_state(leg)[0] == "triggered" else "cancelled"     # accepted; still make sure that it did not fire first
        except ExecutionDisabled:
            return "unknown"
        except DemoError:
            st, _ = self._algo_state(leg)                               # already gone? or triggered while we were cancelling?
            if st not in ("triggered", "cancelled", "absent"):
                return "unknown"
        self.journal.update(cc, status="ACK", note=f"was {st}")
        if st != "triggered":
            leg["protect"]["S"] = "CANCELLED"
        self._save()
        return "triggered" if st == "triggered" else "cancelled"

    # ------------------------------------------------------------------ exit (what is left? -> cancel stop -> exit -> VERIFY -> record)
    def _exit_leg(self, leg, now) -> None:
        """One exit attempt. Safe to repeat: it first finds out what the earlier exit orders and the stop-loss did (Binance lookups), sends only
        what is still open of THIS trade, keeps that protected whenever the exit did not finish, and records the trade only when all of its own
        quantity is accounted for. It never closes more than the trade's own remaining size (other trades share the position)."""
        key, sym, pside = leg["key"], leg["symbol"], leg["pside"]
        leg.setdefault("exit_orders", [])
        executed, pending, unknown = self._exit_orders_status(leg, now)
        if unknown:
            return self._exit_trouble(leg, now, "an earlier exit order could not be looked up, so it may have filled; nothing new was sent")
        if pending:
            return self._exit_wait(leg, now, "an earlier exit order is still working")
        st = self._settle_stop(leg, now)
        if st == "pending":                                                 # the exchange's own order is executing: never add ours on top
            return self._exit_wait(leg, now, "the stop-loss has fired and Binance does not show yet what it sold")
        if (st == "cancelled" and leg.get("cancel_at") and leg.get("uncovered_since") is None
                and time.time() - float(leg["cancel_at"]) >= UNCOVERED_ALERT_S):
            leg["uncovered_since"] = float(leg["cancel_at"])                # our own cancel, long ago (the program ended before the sale, or the
            self._save()                                                    # exit order is still working): that time without a stop counts
        left = self._leg_qty(leg)
        if left <= 0:
            if st in ("open", "unknown"):                                   # a leftover stop could sell another trade's share: it must go first
                res = self._cancel(leg)
                if res == "unknown":
                    return self._exit_trouble(leg, now, "everything is sold but the leftover stop-loss could not be cancelled")
                if res == "triggered" and self._settle_stop(leg, now) != "settled":
                    return self._exit_wait(leg, now, "the leftover stop-loss fired while it was being cancelled")
            if executed > 0:                                                # our own market order: recorded only once Binance shows nothing left
                pos = self._position_qty(sym, pside)
                if pos is None:
                    return self._exit_trouble(leg, now, "the position could not be read from Binance; nothing was sent")
                extra = pos - self._others_qty(leg)
                if extra > TOL:
                    return self._exit_trouble(leg, now, f"Binance still shows {extra:g} after the exit orders filled in full; nothing new was sent")
            return self._finish(leg, now)
        ours, why = self._ours(leg, now, left)
        if ours is None:
            return self._exit_trouble(leg, now, f"{why}; nothing was sent")
        if ours <= TOL:
            return self._vanished(leg, now)
        qty = min(left, Decimal(str(round(ours, 8))))                        # never more than this trade's own size, never more than Binance shows for it
        if st in ("open", "unknown"):                                       # the stop goes first, so it cannot also fire during our close
            res = self._cancel(leg)
            if res == "triggered":
                if self._settle_stop(leg, now) != "settled":
                    return self._exit_wait(leg, now, "the stop-loss fired while it was being cancelled")
                return self._exit_leg(leg, now)                              # it is booked: start again with what is really left
            if res == "unknown":
                return self._exit_trouble(leg, now, "could not cancel the protective order")
        n = leg["exit_attempts"] + 1
        xid = leg["ids"]["X"] if n == 1 else leg["ids"]["X"].replace("X-", f"X{n}-", 1)
        params = dict(symbol=sym, side=leg["close_side"], positionSide=pside, type="MARKET", quantity=_fmt(qty),
                      newOrderRespType="RESULT", newClientOrderId=xid)
        leg["exit_attempts"] = n
        rec = dict(xid=xid, status="SENT", executed="0", order_id=None)
        leg["exit_orders"].append(rec)                                      # write-ahead: a restart finds this id and looks it up
        self._save()
        if self.journal.get(xid) is None:
            self.journal.add(self._rec(now, "exit", leg, params, "PLANNED", reason=leg.get("book_reason", "")))
        outcome, body = self._send(xid, "POST", ORDER, params, self._order_resolver(sym, xid))
        if outcome == "ok":
            self._note_exit_order(leg, rec, body, now)
            if rec["status"] == "OPEN":
                return self._exit_wait(leg, now, "the exit order is accepted but not filled yet")
            if Decimal(rec["executed"]) > 0:
                left = self._leg_qty(leg)
                if left <= 0:
                    if self._verify_flat(sym, pside, exclude=key):            # recorded only once Binance shows nothing left
                        return self._finish(leg, now)
                    return self._exit_trouble(leg, now, "the exit order filled but Binance does not show the position flat")
                ours, _ = self._ours(leg, now, left)
                if ours is not None and ours <= TOL:
                    return self._vanished(leg, now)
                return self._exit_trouble(leg, now, "the exit order filled only in part")
        elif outcome != "unresolved":
            rec["status"] = "ABSENT"                                        # refused / blocked / confirmed not placed: nothing to look up
        self._save()
        return self._exit_trouble(leg, now, f"exit order {outcome.replace('_', ' ')}")

    def _vanished(self, leg, now) -> None:
        """Binance shows nothing of this trade any more, but our orders do not explain where (all of) it went. Never a normal exit."""
        key = leg["key"]
        if (pd.Timestamp(now) - pd.Timestamp(leg["entry_time"])).total_seconds() < NEW_POSITION_S:       # the demo may simply not show it yet
            return self._exit_trouble(leg, now, "Binance does not show the new position yet") if leg["state"] == "CLOSING" else None
        if self._algo_state(leg)[0] in ("open", "unknown") and self._cancel(leg) == "triggered":
            return self._exit_wait(leg, now, "the stop-loss has just fired")   # (left behind, it could sell another trade's share)
        if self._closings(leg):                                              # a part is proven: record that part, labelled incomplete
            self._finish(leg, now)
            return self._halt(f"{key}: only a part of this trade was closed by our own orders, the rest is gone from the exchange", "unexplained")
        leg["state"] = "UNEXPLAINED"
        leg.setdefault("gone_ms", _ms(now))                                 # first seen gone: nothing after this moment belongs to it any more
        self._save()
        self._halt(f"{key}: position is gone from the exchange and no order of ours or protective order explains it", "unexplained")
        if self.safety is not None:
            self.safety.critical(key, f"{key}: position gone without an explanation - check the exchange")

    def _executed(self, leg) -> Decimal:
        return sum((Decimal(r["executed"]) for r in leg.get("exit_orders") or [] if r["status"] == "FINAL"), Decimal(0))

    def _note_exit_order(self, leg, rec: dict, body: dict, now) -> None:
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
        rec["ms"], rec["time_known"] = self._event_ms(leg, body.get("updateTime"), now)
        if st in FINAL:
            rec["status"] = "FINAL"
            self.journal.update(rec["xid"], status="FILLED" if ex > 0 else "NOT_FILLED", response=_slim(body))
        else:
            rec["status"] = "OPEN"
        leg["remaining"] = _fmt(self._leg_qty(leg))

    def _exit_orders_status(self, leg, now) -> tuple[Decimal, bool, bool]:
        """What our earlier exit orders of this leg did, from Binance (by client id): (quantity sold, one still working, one unknown)."""
        pending, unknown = False, False
        for rec in leg.get("exit_orders") or []:
            if rec["status"] in ("ABSENT", "FINAL"):
                continue
            try:
                body = self.client.request("GET", ORDER, {"symbol": leg["symbol"], "origClientOrderId": rec["xid"]})
            except Exception as e:  # noqa: BLE001
                if isinstance(e, DemoError) and _is_absent(e):
                    rec["status"] = "ABSENT"
                    self.journal.update(rec["xid"], status="NOT_PLACED", error="confirmed absent on the exchange")
                else:
                    unknown = True
                continue
            self._note_exit_order(leg, rec, body, now)
            pending |= rec["status"] != "FINAL"
        self._save()
        return self._executed(leg), pending, unknown

    def _schedule(self, leg, now, seconds: float) -> None:
        leg["next_try"] = _iso(pd.Timestamp(now) + pd.Timedelta(seconds=seconds))
        self._save()

    def _exit_wait(self, leg, now, why: str) -> None:
        """Not a failure: look again soon, send nothing."""
        log.warning("%s: exit waiting (%s)", leg["key"], why)
        self._schedule(leg, now, RETRY_BACKOFF[0])

    def _exit_trouble(self, leg, now, why: str) -> None:
        """The exit did not finish. Keep trading halted, put the stop-loss back (fresh client id) if Binance shows size of this trade
        still open, raise a critical alert, and try again later on a controlled schedule. Never gives up."""
        key, left = leg["key"], self._leg_qty(leg)
        leg["fails"] = leg.get("fails", 0) + 1
        if left > 0 and leg["protect"].get("S") != "NEW":                   # the exit cancelled its stop and did not finish (see watch_protection)
            leg.setdefault("uncovered_since", (leg.get("cancel_at") if leg["protect"].get("S") == "CANCELLED" else None) or time.time())
        unsure = any(r["status"] not in ("FINAL", "ABSENT") for r in leg.get("exit_orders") or [])
        if left <= 0:                                                       # our orders say everything was sold: most likely a late position read
            prot = "exit orders report a full fill, so the Binance position read may lag; no protection was placed on it"
        elif unsure and self._others_qty(leg) > 0:                          # that order may have sold it all: a new stop could then sell another trade's share
            prot = "no stop-loss was placed: an exit order may still have filled, and another strategy shares this position"
        else:
            ours, cannot = self._ours(leg, now, left)
            if ours is None:
                prot = f"{cannot}, so protection was NOT touched"
            elif ours <= TOL:
                prot = "Binance shows no size for this leg"
            else:
                qty, ok = min(left, Decimal(str(round(ours, 8)))), False
                try:
                    ok = self._ensure_protection(leg, qty)
                except Exception as e:  # noqa: BLE001
                    log.error("%s: restoring protection failed (%s)", key, type(e).__name__)
                prot = (f"the stop-loss is active for {_fmt(qty)}" if ok
                        else "PROTECTION COULD NOT BE RESTORED - the position may be unprotected")
                if ok:
                    self._gap_done(leg, now, "its stop-loss was put back after a failed exit")
        delay = RETRY_BACKOFF[min(leg["fails"] - 1, len(RETRY_BACKOFF) - 1)]
        if self._leg_qty(leg) > 0 and not self._covered(leg):               # nothing protects what is left of it: never wait minutes for the next try
            delay = min(delay, UNPROTECTED_RETRY_S)
            bare = time.time() - float(leg.get("uncovered_since") or time.time())
            if bare >= UNCOVERED_ALERT_S:
                prot += f"; without a stop-loss for {bare:.0f} seconds"
        self._schedule(leg, now, delay)
        self._alarm(leg, f"CRITICAL {key}: exit not completed ({why}). {prot}. Trading halted; retrying in {delay}s.", "exit-failed")

    # ------------------------------------------------------------------ the stop-loss put back, always with a FRESH client id
    @staticmethod
    def _same_qty(a, b) -> bool:
        try:
            return abs(Decimal(str(a)) - Decimal(str(b))) <= Decimal("1e-9")
        except Exception:  # noqa: BLE001
            return False

    def _ensure_protection(self, leg, qty: Decimal, missing_confirmed: bool = False) -> bool:
        """One stop-loss active for exactly `qty` (what is still open of this trade). Never creates a second one while the first may still
        exist or may have fired; a wrongly sized one is replaced (it could otherwise close another strategy's share of the position)."""
        self.last_stop_outcome = None
        pend = (leg.get("restoring") or {}).get("S")
        if pend:                                                             # a restore whose answer was lost: adopt it if it exists
            try:
                state = _algo_status(self.client.request("GET", ALGO, {"clientAlgoId": pend}))
            except DemoError as e:
                state = "absent" if _is_absent(e) else "unknown"
            if state == "unknown":
                return False
            leg["restoring"].pop("S", None)
            if state in ("open", "triggered"):                               # (triggered: the exit logic books what it sold on its next pass)
                leg.setdefault("old_ids", []).append(leg["ids"]["S"])
                leg["ids"]["S"], leg["protect"]["S"] = pend, "NEW"
            self._save()
        st, body = self._algo_state(leg)
        if st == "open" and self._same_qty(body.get("quantity"), qty):
            if leg.pop("stop_unconfirmed", None) is not None:
                self._save()
            return True
        if st == "open":
            st = self._cancel(leg)                                            # wrong size (after a partial exit): replace it
            if st == "cancelled":
                leg.setdefault("uncovered_since", leg.get("cancel_at") or time.time())
        if st in ("triggered", "unknown"):
            return False                                                     # it fired, or may still exist: never add a second one
        if st == "absent" and leg["protect"]["S"] == "NEW" and not missing_confirmed:
            return False                                                     # Binance had accepted it and now does not know it: not proof enough
        if not self._restore(leg, qty):
            return False
        for attempt in range(5):
            if attempt:
                self.sleep(1.0)
            if self._algo_state(leg)[0] == "open":
                leg.pop("stop_unconfirmed", None)
                self._save()
                return True
        leg["stop_unconfirmed"] = time.time()                                # Binance accepted it and does not show it: that is not "protected"
        self._save()
        return False

    def _restore(self, leg, qty: Decimal) -> bool:
        gen = leg.setdefault("protect_gen", {"S": 0})
        gen["S"] += 1
        cid = f"S{gen['S']}-{leg['ids']['E'][2:]}"                           # S2-99-BTC-L-26122207-V2: a fresh id, never a reused one
        params = self._stop_params(leg, cid, _fmt(qty))
        leg.setdefault("restoring", {})["S"] = cid                           # write-ahead
        self._save()
        self.journal.add(self._rec(self._now(), "stop_loss", leg, params, "PLANNED", reason="restored for what is still open of this trade"))
        outcome, body = self._send(cid, "POST", ALGO, params, self._algo_resolver(cid))
        self.last_stop_outcome = outcome
        if outcome == "ok":
            leg.setdefault("old_ids", []).append(leg["ids"]["S"])
            leg["ids"]["S"], leg["protect"]["S"] = cid, "NEW"
            leg["restoring"].pop("S", None)
            leg.pop("cancel_at", None)
        elif outcome in RETRY_OUTCOMES:                                      # Binance took nothing: the stop was not refused, it is tried again
            leg["restoring"].pop("S", None)
            if leg["protect"]["S"] == "NEW":                                 # (the old one is confirmed gone, or we would not be here)
                leg["protect"]["S"] = "CANCELLED"
        elif outcome != "unresolved":
            leg["restoring"].pop("S", None)
            leg["protect"]["S"] = "MISSING"
        self._save()
        return outcome == "ok"

    def _repair_stop(self, leg, now) -> None:
        """Binance's list of open stops does not contain this trade's stop-loss. Find out why BEFORE placing anything: if it fired, its quantity
        is already sold and a new stop could only sell another strategy's share."""
        if leg.get("replacing"):
            return self._resume_replace(leg, now)                            # it is being moved: that procedure knows why it is not listed
        st = self._settle_stop(leg, now)
        if st == "settled":
            return self._after_stop(leg, now)
        if st in ("open", "pending", "unknown"):
            return None                                                      # nothing is missing, or it is not known yet (_doubt raises the alert)
        left = self._leg_qty(leg)
        if leg.get("uncovered_since") is None or leg["protect"].get("S") == "NEW":
            leg.setdefault("uncovered_since", time.time())                   # Binance says its stop is not active (and did not fire): the watch counts from here
            if leg["protect"].get("S") == "NEW":
                leg["protect"]["S"] = "CANCELLED"                            # the record says what Binance says: this trade is NOT protected now
            self._save()
        ours, why = self._ours(leg, now, left)
        if ours is None:
            return self._doubt(leg, now, f"it has no stop-loss, and {why}")
        if ours <= TOL:
            return self._vanished(leg, now)
        qty = min(left, Decimal(str(round(ours, 8))))
        if self._ensure_protection(leg, qty, missing_confirmed=True):
            log.warning("%s: missing stop-loss replaced for %s", leg["key"], _fmt(qty))
            self._gap_done(leg, now, "its stop-loss was missing on Binance and was put back")
            self._save()
            return self._calm(leg)
        if leg["protect"]["S"] == "MISSING":                                 # refused: a trade never stays without a stop-loss
            self._emergency_close(leg, now, "the stop-loss was gone and Binance refused a new one")
        elif self.last_stop_outcome == "rate_limited":
            self._doubt(leg, now, "its stop-loss is missing and Binance is limiting requests; a new one is tried again every cycle")
        elif self.last_stop_outcome == "not_placed":
            self._doubt(leg, now, "its stop-loss is missing and Binance did not take a new one (no clear answer, and it is not there); a new one is tried again every cycle")
        else:
            self._doubt(leg, now, "its stop-loss is missing and a new one is not confirmed")

    # ------------------------------------------------------------------ moving the stop-loss: cancel the old one FIRST, then place the new one
    # Binance cannot change a stop order. With "new first, then cancel" the stops of one trade would for a moment add up to more than the trade,
    # and could sell another strategy's share. So the old stop goes first and the trade has no stop on Binance for a moment. Rules:
    #   * the plan is written to disk before anything is sent (leg["replacing"], stage "planned" -> "cancelled"), so a restart carries on;
    #   * nothing new is placed until Binance CONFIRMS that the old stop is cancelled and never fired;
    #   * the new stop is for exactly what is still open of THIS trade;
    #   * the new stop refused or not confirmed: THIS trade is closed at market (its own quantity only);
    #   * anything unclear: no order is sent, a person is told.
    def replace_stop(self, key: str, new_price, now, price) -> str:
        """Move a trade's stop-loss to `new_price`, which must be better for the trade than the current stop and not yet reached by `price`
        (the current demo price). -> 'replaced' | 'refused' (nothing was touched) | 'kept_old' (the old stop is still the active one) |
        'stopped' (the old stop fired) | 'closed' / 'closing' (no new stop possible: the trade was closed) | 'unsure' (alert, nothing sent)."""
        leg = self.legs.get(key)
        if (leg is None or self._frozen(leg) or leg["state"] != "OPEN" or leg.get("replacing") or (leg.get("restoring") or {}).get("S") or leg.get("doubt_since")
                or leg["protect"].get("S") != "NEW" or not leg.get("sl_price")):
            return "refused"
        d = leg["dir"]
        try:
            new, cur, old = self.rules[leg["symbol"]].price_round(float(new_price)), float(price), float(leg["sl_price"])
            if not (math.isfinite(float(new)) and math.isfinite(cur) and float(new) > 0 and cur > 0):
                return "refused"
        except Exception:  # noqa: BLE001
            return "refused"
        if (float(new) - old) * d <= 0 or (cur - float(new)) * d <= 0:       # never loosened; never on the wrong side of the price
            return "refused"
        left = self._leg_qty(leg)
        st, body = self._algo_state(leg)
        if st != "open":
            st = self._settle_stop(leg, now)
            if st == "settled":
                self._after_stop(leg, now)
                return "stopped"
            return self._replace_alert(leg, now, "its stop-loss is not shown as active, so it was not touched")
        if not self._same_qty(body.get("quantity"), left):
            return self._replace_alert(leg, now, f"its stop-loss is for {body.get('quantity')} but {_fmt(left)} is open, so it was not touched")
        ours, why = self._ours(leg, now, left)
        if ours is None or ours + TOL < float(left):
            return self._replace_alert(leg, now, (why or f"Binance shows {ours:g} of its {_fmt(left)}") + ", so its stop-loss was not touched")
        leg["replacing"] = dict(old_cid=leg["ids"]["S"], old_price=leg["sl_price"], new_price=_fmt(new), stage="planned", at=_iso(now))
        self._save()                                                         # write-ahead: a restart knows what was being done
        return self._replace_cancel(leg, now)

    # ------------------------------------------------------------------ the take-profit: a price the bot watches (no order on the exchange)
    def levels(self, key: str, price) -> dict | None:
        """The stop-loss and take-profit an open trade would get at `price`: the SAME fixed distances as at the entry (1.5 x and 3 x ATR of the
        strategy's own candles), counted from this price. The ATR is the newest one; before the first candle after a restart it is the one
        the trade was opened with. Only a calculation: whether a price is better for the trade is for the caller. None = cannot be worked out."""
        leg, cfg = self.legs.get(key), self.book.cfg
        try:
            r, d, px = self.rules[leg["symbol"]], int(leg["dir"]), float(price)
            a = self.atr_now.get(key)
            source = "newest candle" if a else "entry"
            a = float(a or float(leg["sl_dist"]) / cfg.sl_atr)
            stop, target = float(r.price_round(px - d * cfg.sl_atr * a)), float(r.price_round(px + d * cfg.tp_atr * a))
        except Exception:  # noqa: BLE001
            return None
        if not (math.isfinite(a) and a > 0 and stop > 0 and target > 0):
            return None
        return dict(atr=a, atr_from=source, stop=stop, target=target)

    def set_target(self, key: str, trade_id: str, price, now) -> bool:
        """Give ONE open trade a new take-profit price. Nothing is sent to Binance: the book closes the trade at the market when the current
        price is at or beyond it (book._exit_reason). False = this trade is not open as that trade any more, or the price is no price."""
        leg, p = self.legs.get(key), self.book.positions.get(key)
        try:
            new = float(self.rules[leg["symbol"]].price_round(float(price)))
        except Exception:  # noqa: BLE001
            return False
        if (leg is None or p is None or leg["state"] != "OPEN" or leg["ids"]["E"] != trade_id or not self._is_book_position(key, trade_id)
                or self._frozen(leg) or not (math.isfinite(new) and new > 0)):
            return False
        leg.setdefault("target_moves", []).append(dict(time=_iso(now), old=leg.get("tp_price"), new=_fmt(Decimal(str(new)))))
        del leg["target_moves"][:-50]
        leg["tp_price"], p["tp"] = _fmt(Decimal(str(new))), new
        if leg.get("book_pos"):
            leg["book_pos"]["tp"] = new
        self.book.save()
        self._save()
        log.info("%s: take-profit set to %s", key, leg["tp_price"])
        return True

    def _give_targets(self) -> None:
        """Trades that were opened before the take-profit rule existed get one now: the same multiple of their OWN first stop distance as a new
        trade gets (take-profit ATR / stop-loss ATR). The first stop is the one the trade was opened with, also when it was moved since."""
        k = self.book.cfg.tp_atr / self.book.cfg.sl_atr if self.book.cfg.sl_atr and self.book.cfg.tp_atr else 0.0
        given = False
        for key, p in self.book.positions.items():
            leg = self.legs.get(key)
            if p.get("tp") is not None or p.get("carry") or leg is None or leg.get("state") != "OPEN" or not leg.get("entry_price") or not k > 0:
                continue
            try:
                first = float((leg.get("stop_moves") or [{}])[0].get("old") or leg.get("sl_price") or 0.0)
                entry, d = float(leg["entry_price"]), int(leg["dir"])
                dist = abs(entry - first)
                if not (first > 0 and dist > 0):
                    continue
                tp = float(self.rules[leg["symbol"]].price_round(entry + d * k * dist))
            except Exception:  # noqa: BLE001   (a trade it cannot work out for simply keeps running on its stop-loss)
                log.exception("%s: no take-profit could be worked out", key)
                continue
            leg["tp_price"], p["tp"] = _fmt(Decimal(str(tp))), tp
            if leg.get("book_pos"):
                leg["book_pos"]["tp"] = tp
            given = True
            log.info("%s: take-profit %s given to a trade opened before the rule", key, leg["tp_price"])
        if given:
            self._save()

    def _replace_alert(self, leg, now, what: str) -> str:
        leg.setdefault("doubt_since", _iso(now))
        self._alarm(leg, f"CRITICAL {leg['key']}: stop-loss replacement stopped: {what}. Nothing is sent for it until this is clear. Check the exchange.")
        return "unsure"

    def _replace_cancel(self, leg, now) -> str:
        rp = leg["replacing"]
        rp["cancel_sent"] = time.time()                                      # (_cancel saves the record before it sends anything)
        res = self._cancel(leg)
        if res == "unknown":                                                 # no clear answer (timeout, ...): ask what the old stop really is
            st, _ = self._algo_state(leg)
            if st == "open":
                return self._replace_drop(leg, "the cancel did not happen")
            return self._replace_alert(leg, now, "the old stop-loss could not be cancelled and Binance does not say whether it is still active")
        if res == "triggered":
            return self._replace_fired(leg, now)
        return self._replace_cancelled(leg, now)

    def _replace_drop(self, leg, why: str) -> str:
        """Give the replacement up: the old stop is still the active one, at its old price."""
        leg.pop("replacing", None)
        self._calm(leg)
        self._save()
        log.warning("%s: stop-loss not moved (%s); the old one stays active", leg["key"], why)
        return "kept_old"

    def _replace_fired(self, leg, now) -> str:
        """The stop fired before or while it was being replaced (in full or in part): book it once; a rest is closed, never protected twice."""
        if self._settle_stop(leg, now) != "settled":
            return "unsure"                                                  # not final yet: looked at again every cycle (_doubt tells a person)
        leg.pop("replacing", None)
        self._save()
        self._after_stop(leg, now)
        return "stopped"

    def _replace_cancelled(self, leg, now) -> str:
        """Binance confirmed: the old stop is cancelled and never fired. From here the trade has NO stop on the exchange until the new one is active."""
        rp = leg["replacing"]
        rp.update(stage="cancelled", cancel_sent=rp.get("cancel_sent") or time.time())
        leg["uncovered_since"] = rp["cancel_sent"]                           # from here the watch counts (watch_protection)
        leg["sl_price"] = rp["new_price"]
        leg["protect"]["S"] = "CANCELLED"
        self._save()
        return self._replace_place(leg, now)

    def _replace_place(self, leg, now, what_is_there: bool = False) -> str:
        """what_is_there: the last resort after UNCOVERED_CLOSE_S without a stop (_last_resort). Binance shows less than this trade's quantity:
        the new stop is placed for what Binance does show of it, never for more."""
        rp, key, left = leg["replacing"], leg["key"], self._leg_qty(leg)
        ours, why = self._ours(leg, now, left)
        short = ours is not None and TOL < ours < float(left) - TOL
        if ours is None or (short and not what_is_there):
            return self._replace_alert(leg, now, (why or f"Binance shows {ours:g} of its {_fmt(left)}") + "; its old stop-loss is cancelled and it has NO stop-loss now")
        full, left = left, (Decimal(str(round(ours, 8))) if short else left)
        if ours <= TOL:
            self._vanished(leg, now)
            return "unsure"
        placed = self._replace_new(leg, left)
        if not placed and not (leg.get("restoring") or {}).get("S") and self.last_stop_outcome == "ok":
            st, body = self._algo_state(leg)                                 # accepted, not seen active in time: one more look before the trade is closed
            placed = st == "open" and self._same_qty(body.get("quantity"), left)
        if placed:
            leg.pop("stop_unconfirmed", None)
            p = self.book.positions.get(key)
            if p is not None and self._is_book_position(key, leg["ids"]["E"]):
                p["sl"], p["sl_since"] = float(leg["sl_price"]), _iso(now)      # candles from before the move never count against the new stop
                self.book.save()
            if leg.get("book_pos"):
                leg["book_pos"]["sl"], leg["book_pos"]["sl_since"] = float(leg["sl_price"]), _iso(now)
            gap = round(max(time.time() - rp["cancel_sent"], 0.0), 3)
            leg.setdefault("stop_moves", []).append(dict(time=_iso(now), old=rp["old_price"], new=rp["new_price"], old_id=rp["old_cid"],
                                                         new_id=leg["ids"]["S"], uncovered_s=gap))
            self.journal.update(leg["ids"]["S"], note=f"replaces {rp['old_cid']} ({rp['old_price']} -> {rp['new_price']}), {gap}s without a stop")
            leg.pop("replacing", None)
            self._gap_done(leg, now, "its stop-loss was moved" if not short else f"a stop-loss was placed for the {_fmt(left)} that Binance shows of it")
            self._calm(leg)
            self._save()
            log.info("%s: stop-loss moved %s -> %s", key, rp["old_price"], rp["new_price"])
            if short:                                                        # protected again, but the records and Binance still disagree
                self._alarm(leg, f"CRITICAL {key}: Binance shows only {_fmt(left)} of its {_fmt(full)}. Its stop-loss was put back for {_fmt(left)}, "
                                 "so it is protected again. A person must find out where the rest went. Check the exchange.", "unexplained")
            return "replaced"
        if (leg.get("restoring") or {}).get("S"):                            # sent, no answer, and a lookup does not settle it either
            return self._replace_alert(leg, now, "the new stop-loss was sent but Binance does not say whether it exists; the old one is cancelled")
        if self.last_stop_outcome == "rate_limited":                         # not refused: the plan stays on disk and the next cycle places it
            return self._replace_alert(leg, now, "Binance is limiting requests and did not take the new stop-loss; the old one is cancelled, "
                                                 "and the new one is tried again every cycle")
        if self.last_stop_outcome == "not_placed":                           # no clear answer, and Binance says twice that it is not there: the same
            return self._replace_alert(leg, now, "Binance gave no clear answer and the new stop-loss is not there; the old one is cancelled, "
                                                 "and the new one is tried again every cycle")
        st = self._settle_stop(leg, now)
        if st == "settled":                                                  # the new stop fired at once
            leg.pop("replacing", None)
            self._save()
            self._after_stop(leg, now)
            return "stopped"
        if st == "pending":
            return "unsure"
        # refused, or accepted and not confirmed active: this trade must not stay without a stop-loss -> close ITS quantity, nothing else
        log.error("%s: the new stop-loss at %s is not active; closing this trade", key, rp["new_price"])
        leg.pop("replacing", None)
        leg.update(state="CLOSING", book_reason="protection_failed", next_try=None)
        self._save()
        self._exit_leg(leg, now)
        return "closed" if self.legs.get(key) is not leg else "closing"

    def _replace_new(self, leg, left) -> bool:
        """Place the new stop and see it active. Straight after the confirmed cancel nothing else is asked first: every question makes the time
        without a stop longer. After an interruption the careful way is taken (a new stop may already exist under a recorded id)."""
        self.last_stop_outcome = None
        if leg["protect"].get("S") != "CANCELLED" or (leg.get("restoring") or {}).get("S"):
            return self._ensure_protection(leg, left, missing_confirmed=True)
        if not self._restore(leg, left):
            return False
        for attempt in range(5):
            if attempt:
                self.sleep(1.0)
            if self._algo_state(leg)[0] == "open":
                return True
        return False

    def resume_replacements(self, now) -> None:
        """A replacement that was interrupted (program ended, Binance did not answer) is carried on from what is on disk. Every cycle and at start."""
        for leg in [g for g in list(self.legs.values()) if g.get("replacing") and g["state"] == "OPEN" and not self._frozen(g)]:
            self._guarded(leg, now, "stop-loss replacement", self._resume_replace)

    def _resume_replace(self, leg, now) -> str:
        if leg["replacing"]["stage"] != "planned":
            return self._replace_place(leg, now)                             # the old stop is gone: finish with the new one
        st, _ = self._algo_state(leg)                                        # was the cancel ever sent, and did it arrive? Binance knows
        if st == "open":
            return self._replace_drop(leg, "it was interrupted before the old stop was cancelled")
        if st == "triggered":
            return self._replace_fired(leg, now)
        if st == "cancelled":
            return self._replace_cancelled(leg, now)
        return self._replace_alert(leg, now, "it was interrupted and Binance does not say what happened to the old stop-loss")

    def retry_pending(self, now) -> None:
        """Trades whose stop fired, and legs whose exit did not complete: carried on every cycle on the schedule (never abandoned)."""
        self.resume_replacements(now)
        self.watch_protection(now)
        for leg in list(self.legs.values()):
            if leg["state"] == "OPEN" and leg["protect"].get("S") == "FILLED" and not self._frozen(leg):
                self._guarded(leg, now, "booking of a fired stop-loss", self._after_stop)
        for leg in [g for g in list(self.legs.values()) if g["state"] == "CLOSING" and not self._frozen(g)]:
            nt = leg.get("next_try")
            if nt and pd.Timestamp(now) < pd.Timestamp(nt):
                continue
            self._guarded(leg, now, "exit", self._exit_leg)

    def needs_look(self) -> bool:
        """Is there a trade that should not wait a whole cycle for the next look: one that has no active stop-loss on Binance (its stop is
        being moved, was cancelled, or an exit cancelled it and did not finish)? The monitor then looks every few seconds for the first
        FAST_LOOK_S of that time (Monitor.run_forever), so the 10-second alert and the 60-second last resort come close to on time."""
        t = time.time()
        for g in self.legs.values():
            if g["state"] in ("OPEN", "CLOSING") and g.get("qty") and not self._frozen(g) and g.get("uncovered_since") is not None \
                    and t - float(g["uncovered_since"]) < FAST_LOOK_S:       # (a problem that lasts is looked at every cycle, not in a tight loop)
                return True
        return False

    # ------------------------------------------------------------------ what really happened, from Binance's own trade records
    def _fills(self, sym, order_id, expect_qty: float | None = None, tries: int = 4):
        """Binance's own trade records for one order: total quantity, volume-weighted price, fees and the time of the last fill.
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
                usdt = [r for r in rows if r.get("commissionAsset", "USDT") == "USDT"]
                best = dict(qty=qty, avg=quote / float(qty), n=len(rows), commission=sum(float(r.get("commission", 0)) for r in usdt),
                            other_fee_quote=quote - sum(float(r["price"]) * float(r["qty"]) for r in usdt) if len(usdt) < len(rows) else 0.0,
                            ms=max((int(r["time"]) for r in rows if r.get("time")), default=None))
            except (KeyError, TypeError, ValueError, ArithmeticError):
                continue
            if expect_qty is None or float(qty) + 1e-12 >= expect_qty:
                break
        if best is not None:
            best["complete"] = expect_qty is None or float(best["qty"]) + 1e-12 >= expect_qty
        return best

    @staticmethod
    def _event_ms(leg, ms, now) -> tuple[int, bool]:
        """(time of a fill in ms, True when Binance gave it). A missing or impossible time falls back to `now`, the moment we learned of it."""
        start, end = leg.get("entry_ms") or _ms(leg["entry_time"]), _ms(now)
        try:
            ms = int(ms)
        except (TypeError, ValueError):
            return end, False
        return (ms, True) if start - CLOCK_SLACK_MS <= ms <= max(end, start) + CLOCK_SLACK_MS else (end, False)

    @staticmethod
    def _closings(leg) -> list[dict]:
        """Every own order that closed a part of this trade, oldest first: our market exits and its own stop-loss. Nothing else counts."""
        out = [dict(by="bot market order", id=r["xid"], order_id=r.get("order_id"), qty=r["executed"], px=r.get("px"), ms=r.get("ms") or 0,
                    time_known=r.get("time_known", False), ref=leg.get("exit_ref"))
               for r in leg.get("exit_orders") or [] if r["status"] == "FINAL" and Decimal(r["executed"]) > 0]
        out += [dict(by="exchange order", id=f["cid"], order_id=f["order_id"], qty=f["qty"], px=f["px"], ms=f["ms"], time_known=f["time_known"],
                     ref=f["trigger"]) for f in leg.get("stop_fills") or [] if Decimal(f["qty"]) > 0]
        return sorted(out, key=lambda c: c["ms"])

    def _finish(self, leg, now, reason: str | None = None) -> None:
        """The trade is over: record it from its OWN orders (see accounting.py). When Binance's trade records cannot be read the figures are
        estimated and labelled so; when even prices are unknown they are left EMPTY, never 0."""
        d, qty, rate = leg["dir"], float(leg["qty"]), self.cfg.fee_rate
        ref, closings = leg.get("entry_price") or leg["ref_price"], self._closings(leg)
        sane = lambda f: f if f and _valid_px(f["avg"], ref) else None   # noqa: E731
        fe = sane(leg.get("entry_fills") or self._fills(leg["symbol"], leg.get("entry_order_id"), qty))
        entry = order_cost(fe, qty, leg["entry_price"] if _valid_px(leg.get("entry_price"), leg["ref_price"]) else None, rate)
        for c in closings:
            f = sane(self._fills(leg["symbol"], c["order_id"], float(c["qty"])))
            c.update(order_cost(f, c["qty"], c["px"] if _valid_px(c["px"], ref) else None, rate))
            if f and not c["time_known"]:
                c["ms"], c["time_known"] = self._event_ms(leg, f["ms"], now)
        r = trade_result(d, qty, entry, closings, leg.get("funding") or 0.0)
        if r["source"] == "unavailable":
            log.error("%s: closed on the exchange but no fill price could be read; trade recorded without P&L", leg["key"])
        entry_ms = leg.get("entry_ms") or _ms(leg["entry_time"])
        exit_ms = max([c["ms"] for c in closings], default=leg.get("gone_ms") or _ms(now))
        kinds = list(dict.fromkeys(c["by"] for c in closings))
        by = " + ".join(kinds) or "unknown"
        if any(c["by"] == "exchange order" and not c["time_known"] for c in closings):
            by += " (found on recovery)"                                     # Binance gave no time: the close time is when we found it
        slips = [d * (c["ref"] - c["px"]) * float(c["qty"]) for c in closings if c["px"] and _valid_px(c["ref"], ref)]
        if closings and closings[0]["by"] == "exchange order":
            reason = "sl"                                                    # the stop-loss sold first, whatever the bot decided meanwhile
        r6 = lambda v: None if v is None else round(v, 6)   # noqa: E731
        ids = [c["order_id"] for c in closings if c["order_id"]]
        trade = dict(
            time=_iso(pd.Timestamp(exit_ms, unit="ms", tz="UTC")), key=leg["key"], trade_id=leg["ids"]["E"], sid=leg["sid"], strategy=leg["name"], coin=leg["coin"],
            symbol=leg["symbol"], pside=leg["pside"], dir=d, side="long" if d > 0 else "short", qty=leg["qty"], entry_time=leg["entry_time"],
            entry_price=entry["px"], exit_price=r["exit_px"], sl=leg.get("sl_price"), tp=leg.get("tp_price"), signal_time=(leg.get("book_pos") or {}).get("signal_time"),
            gross_pnl=r6(r["gross"]), entry_fee=r6(r["entry_fee"]), exit_fee=r6(r["exit_fee"]),
            fees=None if r["net"] is None else r6(r["entry_fee"] + r["exit_fee"]), funding=leg.get("funding") or 0.0,
            funding_events=leg.get("funding_events") or [], funding_final=False, net_pnl=r6(r["net"]),
            reason=reason or leg.get("book_reason") or "exit", closed_by=by, hold_hours=round(max(exit_ms - _ms(leg["entry_time"]), 0) / 3_600_000, 2),
            pnl_source=r["source"], entry_slippage_usd=None if not entry["px"] else round(d * (entry["px"] - leg["ref_price"]) * qty, 4),
            exit_slippage_usd=round(sum(slips), 4) if slips else None,
            assumed_cost=None if not entry["px"] else r6(2 * qty * entry["px"] * (rate + self.cfg.slippage)),
            entry_order_id=leg.get("entry_order_id"), exit_order_id=ids[-1] if ids else None, exit_order_ids=ids, entry_ms=entry_ms, exit_ms=exit_ms,
            closings=[dict(id=c["id"], order_id=c["order_id"], qty=c["qty"], px=c["px"], ms=c["ms"]) for c in closings], manual=bool(leg.get("manual")))
        over = sum(Decimal(c["qty"]) for c in closings) - Decimal(str(leg["qty"]))
        self._gap_done(leg, now, "the trade was closed")
        self.trades.append(trade)
        leg["state"] = "CLOSED"
        if self.legs.get(leg["key"]) is leg:
            self.legs.pop(leg["key"])
        if self.safety is not None:
            self.safety.clear_critical(leg["key"])
        self._save()
        self.db.write(trades=[trade])
        if self._is_book_position(leg["key"], leg["ids"]["E"]):              # exchange did it first: bring the book in line
            self.book.external_close(leg["key"], pd.Timestamp(now), r["exit_px"] or entry["px"] or leg["ref_price"], trade["reason"])
        if over > 0:                                                         # must be impossible; if it ever happens a person must know at once
            self._halt(f"{leg['key']}: its orders sold {_fmt(over)} more than it owned; another trade on {leg['symbol']} may be smaller now", "unexplained")
        log.info("closed %s: %s net %s (%s)", leg["key"], trade["reason"], trade["net_pnl"], r["source"])

    def _is_book_position(self, key, entry_id) -> bool:
        p = self.book.positions.get(key)
        return p is not None and (not p.get("entry_key") or client_ids(p["entry_key"])["E"] == entry_id)

    # ------------------------------------------------------------------ funding: each trade's own share of what Binance charged
    def update_funding(self, now) -> None:
        """Read the funding payments of the account and share them out over the trades that held the position. Never raises, never trades."""
        now = pd.Timestamp(now)
        if self._funding_next is not None and now < self._funding_next:
            return
        self._funding_next = now + pd.Timedelta(seconds=FUNDING_EVERY_S)
        try:
            self._update_funding(_ms(now))
            self.funding.pop("error", None)
        except Exception as e:  # noqa: BLE001  (bookkeeping only: tried again soon, nothing is lost because nothing was marked as seen)
            self.funding["error"] = f"{type(e).__name__} at {_iso(now)}"
            self._funding_next = now + pd.Timedelta(seconds=60)
            log.warning("funding not updated (%s)", type(e).__name__)

    def _update_funding(self, now_ms: int) -> None:
        st = self.funding
        legs = {g["ids"]["E"]: g for g in self.legs.values() if g.get("qty") and g.get("entry_ms")}
        late = (st.get("checked_until") or 0) - FUNDING_OVERLAP_MS
        done = {t["trade_id"]: t for t in self.trades if t.get("closings") is not None and (not t["funding_final"] or t["exit_ms"] >= late)}
        waiting = [g["entry_ms"] for g in legs.values()] + [t["entry_ms"] for t in done.values() if not t["funding_final"]]
        if not waiting:
            return                                                           # nothing was open since the last look: no request needed
        start = max(late, min(waiting) - CLOCK_SLACK_MS)
        for _ in range(30):
            if start >= now_ms:
                break
            end = min(start + FUNDING_WINDOW_MS, now_ms)
            rows = self.client.request("GET", INCOME, dict(incomeType="FUNDING_FEE", startTime=start, endTime=end, limit=1000))
            while len(rows) >= 1000 and end - start > 3_600_000:             # the answer may be cut off: ask for a shorter time
                end = start + (end - start) // 2
                rows = self.client.request("GET", INCOME, dict(incomeType="FUNDING_FEE", startTime=start, endTime=end, limit=1000))
            self._book_funding(rows, start, end, legs, done)
            start = end

    def _book_funding(self, rows, start: int, end: int, legs: dict, done: dict) -> None:
        """One window: first work everything out (this may ask Binance for a rate), then book it and save it together, so that a payment is
        either fully booked and remembered, or neither."""
        st, plan, new = self.funding, [], set()
        for r in rows:
            uid = f"{r.get('tranId')}|{r.get('symbol')}|{r.get('time')}|{r.get('income')}"
            if uid in st["seen"] or uid in new or r.get("incomeType", "FUNDING_FEE") != "FUNDING_FEE":
                continue
            new.add(uid)
            amount, ms, sym = Decimal(str(r["income"])), int(r["time"]), r.get("symbol")
            held, shares, why = [], None, "no trade of ours held this coin at that moment"
            if r.get("asset", "USDT") != "USDT":
                why = f"paid in {r['asset']}"
            else:
                mine = [(i, dict(dir=g["dir"], qty=g["qty"], entry_ms=g["entry_ms"], closings=self._closings(g), exit_ms=g.get("gone_ms"))) for i, g in legs.items() if g["symbol"] == sym]
                held = holders_at(mine + [(i, t) for i, t in done.items() if t["symbol"] == sym], ms)
                shares = split_funding(amount, held) or (split_funding(amount, held, *self._funding_rate(sym, ms)) if held else None)
                why = why if not held else "Binance gave no funding rate to split it between longs and shorts"
            plan.append((uid, ms, sym, amount, shares, why))
        changed = []
        for uid, ms, sym, amount, shares, why in plan:
            st["seen"][uid] = ms
            if not shares:
                st["unallocated"] = (st["unallocated"] + [dict(time=_iso(pd.Timestamp(ms, unit="ms", tz="UTC")), symbol=sym, amount=str(amount), why=why)])[-200:]
                log.warning("funding of %s on %s belongs to no trade: %s", amount, sym, why)
            for i, share in (shares or {}).items():
                rec = legs.get(i) or done[i]
                rec["funding"] = float(Decimal(str(rec.get("funding") or 0)) + share)
                rec.setdefault("funding_events", []).append(dict(ms=ms, amount=str(share)))
                if i in done:
                    changed.append(rec)
        for t in done.values():
            if not t["funding_final"] and end >= t["exit_ms"] + FUNDING_FINAL_MS:
                t["funding_final"] = True
                changed.append(t)
        for t in changed:
            if t["gross_pnl"] is not None:
                t["net_pnl"] = round(t["gross_pnl"] - t["fees"] + t["funding"], 6)
        st["checked_until"] = max(end, st.get("checked_until") or 0)
        st["seen"] = {k: v for k, v in st["seen"].items() if v >= start - 3_600_000}
        self._save()
        if changed:
            self.db.write(trades=list({t["trade_id"]: t for t in changed}.values()))

    def _funding_rate(self, sym, ms: int) -> tuple:
        """(rate, mark price) of the settlement booked at `ms`, from Binance; (None, None) when it does not list one."""
        rows = self.client.request("GET", FUNDING_RATE, dict(symbol=sym, startTime=ms - FUNDING_GRACE_MS, endTime=ms + FUNDING_GRACE_MS))
        best = min(rows, key=lambda r: abs(int(r["fundingTime"]) - ms), default=None)
        return (best["fundingRate"], best["markPrice"]) if best and best.get("markPrice") else (None, None)

    # ------------------------------------------------------------------ recovery / reconciliation
    def resolve_unfinished_orders(self, now) -> None:
        """After a restart: any order recorded as planned/sent/unknown is looked up by client id and settled."""
        for rec in [r for r in self.journal.records if r["status"] in ("PLANNED", "SENT", "UNKNOWN") and r["kind"] in
                    ("entry", "stop_loss", "exit")]:
            cid, req, key = rec["client_id"], rec["request"], rec.get("position_key")
            res = self._algo_resolver(cid) if rec["kind"] == "stop_loss" else self._order_resolver(req["symbol"], cid)
            try:
                body = res()
            except DemoError as e:
                if _is_absent(e):
                    self.journal.update(cid, status="NOT_PLACED", error="confirmed absent after restart")
                    if rec["kind"] == "entry":
                        self.legs.pop(key, None)
                        if key in self.book.positions:
                            self.book.positions.pop(key)
                            self.book.save()
                        self._save()
                continue
            self.journal.update(cid, status="ACK", response=_slim(body), resolved_by_lookup=True)
        self._save()
        self.finish_interrupted_entries(now)

    def finish_interrupted_entries(self, now) -> None:
        """An entry that was sent but never got its stop-loss, because the program ended or Binance stopped answering in between.
        It is looked up by its order id and completed (real price, stop-loss confirmed); if that fails it is closed, like a fresh entry.
        Runs every cycle, so a failed lookup is tried again. Sends no request when there is no such entry."""
        for key, leg in list(self.legs.items()):
            if not (leg["state"] in ("PLANNED", "UNKNOWN") or (leg["state"] == "OPEN" and not leg.get("sl_price"))) or self._frozen(leg):
                continue
            cid = leg["ids"]["E"]
            try:
                body = self._order_resolver(leg["symbol"], cid)()
            except DemoError as e:
                known = (self.journal.get(cid) or {}).get("status") in ("ACK", "FILLED")        # Binance confirmed it once: never drop it
                if not known and _is_absent(e):
                    self._drop_unplaced(key, cid, "confirmed absent on lookup")
                continue
            if not self._filled(body):
                if str(body.get("status", "")).upper() in ("REJECTED", "EXPIRED", "CANCELED"):
                    self._drop_unplaced(key, cid, "ended without a fill")
                continue
            have, _ = self._ours(leg, now, float(body["executedQty"]))      # (the shared position minus what the other trades on it own)
            if have is None:
                continue
            if have + TOL < float(body["executedQty"]):                     # closed by someone else meanwhile: a stop now could sell another trade's share
                leg.update(state="UNEXPLAINED", gone_ms=_ms(now))
                self._alarm(leg, f"{key}: the entry filled but its position is no longer on the exchange", "unexplained")
                continue
            log.warning("%s: finishing an interrupted entry", key)
            try:
                if str(body.get("status", "")).upper() == "PARTIALLY_FILLED":
                    body = self._await_final(leg, body)
                self._complete_entry(leg, body, pd.Timestamp(leg["entry_time"]))    # the holding time counts from the real entry
                self._apply_to_book(self.book.positions.get(key) or dict(leg["book_pos"]), leg)
                self.book.save()                                            # the real price, stop and fill time must survive a restart right now
            except Exception as e:  # noqa: BLE001  (same rule as a fresh entry: never leave it unprotected)
                self._emergency_close(leg, now, f"{type(e).__name__}: {str(e)[:140]}")

    def _drop_unplaced(self, key, cid, why: str) -> None:
        self.journal.update(cid, status="NOT_PLACED", error=why)
        self.legs.pop(key, None)
        if self.book.positions.pop(key, None) is not None:
            self.book.save()
        self._save()

    def _settle_fired(self, ex: dict, now) -> set:
        """Before anything is compared: did one of our stops fire? Looks up every stop that this reading does not list as open, and all stops on a
        side where Binance shows less than we recorded. Fired stops are booked and their trades finished. Returns the (symbol, side) pairs where
        that happened (or may be happening): there this reading and our records are from different moments and must not be compared."""
        listed = {a.get("clientAlgoId") for a in ex.get("algo", [])}
        live = [g for g in self.legs.values() if g["state"] in ("OPEN", "CLOSING") and g.get("qty") and g.get("sl_price") and not self._frozen(g)]
        sides = {(g["symbol"], g["pside"]) for g in live}
        short = {s for s in sides if float((ex.get("positions") or {}).get(s, 0.0)) + TOL < sum(float(self._leg_qty(g)) for g in self._sharing(*s))}
        moving = set()
        for leg in live:
            side = (leg["symbol"], leg["pside"])
            if leg["ids"]["S"] in listed and side not in short:
                self._calm(leg)
                continue
            if self.legs.get(leg["key"]) is not leg:
                continue                                                     # finished meanwhile
            st = self._settle_stop(leg, now)
            if st in ("settled", "pending") or (st == "unknown" and leg["ids"]["S"] not in listed):
                moving.add(side)
            if st == "settled" and leg["state"] == "OPEN":
                self._after_stop(leg, now)
        return moving

    def _cancel_orphan(self, f, ex: dict) -> None:
        """A stop-loss of ours that belongs to no open trade could sell somebody else's share of the position: cancel it. Only when everything on
        that side is explained by our open trades; otherwise it may be the only protection of something unexplained, and a person decides."""
        cid, sym, pside = f.data["cid"], f.data["symbol"], f.data["pside"]
        known = sum(float(self._leg_qty(g)) for g in self._sharing(sym, pside))
        if not sym or not pside or float((ex.get("positions") or {}).get((sym, pside), 0.0)) > known + TOL:
            return
        cc, params = f"CANCEL-{cid}", dict(symbol=sym, clientAlgoId=cid)
        old = self.journal.get(cid) or {}
        self.journal.add(dict(old, time=_iso(self._now()), client_id=cc, kind="cancel_protective", request=params, status="PLANNED", response=None,
                              reason="stop-loss that belongs to no open trade"))
        try:
            self.client.request("DELETE", ALGO, params)
            self.journal.update(cc, status="ACK")
            log.warning("cancelled stop-loss %s: it belongs to no open trade", cid)
        except (DemoError, ExecutionDisabled) as e:
            log.warning("stop-loss %s could not be cancelled (%s); looked at again at the next reading", cid, type(e).__name__)
        finally:
            self.last_write = time.time()

    def reconcile_and_repair(self, ex: dict, now) -> object:
        """Compare our legs with the exchange; book stops that fired, repair what is safe (a stop that is really missing), halt on the rest."""
        moving = self._settle_fired(ex, now)
        # book position with no leg (or a leg with no book position) is repaired next
        for key in [k for k in self.book.positions if k not in self.legs and not self.book.positions[k].get("carry")]:  # noqa
            t = next((t for t in reversed(self.trades) if t["key"] == key and self._is_book_position(key, t.get("trade_id"))), None)
            if t is not None:                                                # the program ended after the trade was recorded, before the book was
                self.book.external_close(key, pd.Timestamp(now), t["exit_price"], t["reason"])
                continue
            self.book.positions.pop(key)
            self.book.event("phantom", f"{key}: book position without an order record dropped", now)
        for key, leg in self.legs.items():
            if leg["state"] in ("OPEN",) and key not in self.book.positions and leg.get("book_pos") and not leg.get("manual"):
                self.book.positions[key] = dict(leg["book_pos"])
                self._adopt(self.book.positions[key], leg)                   # real fill price, quantity, stop and time
        self._give_targets()
        self.book.save()
        view = {k: dict(symbol=g["symbol"], pside=g["pside"], qty=_fmt(self._leg_qty(g)), ids=g["ids"], also=list((g.get("restoring") or {}).values()),
                        sl=g.get("sl_price"), moving=bool(g["state"] != "OPEN" or g.get("replacing") or (g.get("restoring") or {}).get("S")
                                                           or g["protect"].get("S") != "NEW"))
                for k, g in self.legs.items() if g["state"] in ("OPEN", "CLOSING") and g.get("qty")}
        rec = reconcile(view, ex, expect_on_exchange=True, now=now, known_ids={r["client_id"] for r in self.journal.records}, unsettled=moving)
        for f in rec.findings:
            if (f.data.get("symbol"), f.data.get("pside")) in self.frozen_sides:     # reported, never repaired: a person decides there
                continue
            if f.kind == "missing_protection":
                leg = self.legs.get(f.data["leg"])
                if leg and leg["state"] == "OPEN" and leg.get("sl_price") and not self._frozen(leg):   # no price yet: finish_interrupted_entries does it
                    self._guarded(leg, now, "repair of a missing stop-loss", self._repair_stop)
            elif f.kind == "wrong_protection_size":
                leg = self.legs.get(f.data["leg"])
                if leg and leg["state"] == "OPEN" and leg["protect"].get("S") == "NEW" and not leg.get("replacing") and not self._frozen(leg):
                    self._guarded(leg, now, "repair of a stop-loss with the wrong quantity", self._resize_stop)
            elif f.kind == "wrong_protection_price":
                leg = self.legs.get(f.data["leg"])
                if leg and not self._frozen(leg):
                    self._alarm(leg, f"CRITICAL {f.text}. It was not touched: a person must find out which price is right. Check the exchange.", "protection")
            elif f.kind == "missing_position":
                for leg in [g for g in self._sharing(f.data["symbol"], f.data["pside"]) if g["state"] == "OPEN"]:
                    ours, _ = self._ours(leg, now, self._leg_qty(leg))               # looked at again now: the reading may have been a moment too early
                    if ours is not None and ours <= TOL:
                        self._vanished(leg, now)
            elif f.kind == "orphan_protection":
                self._cancel_orphan(f, ex)
        if self.safety is not None:
            self.safety.check_reconciliation(rec)
        return rec

    # ------------------------------------------------------------------ cycle
    def step(self, now, sigs, px, c1h, prices_ok=True, signal_prices=None) -> None:
        """px / c1h: DEMO prices and candles. signal_prices: production prices, used only for the 1% comparison before an entry."""
        refuse_production(px)
        day = pd.Timestamp(now).date()
        if day != self._backup_day:                                      # once per day (and per run): a copy of our own records
            self._backup_day = day
            daily_backup(self.state_dir, self.folder, now)
        self.signal_prices = signal_prices
        for s in sigs or ():
            for coin, a in (getattr(s, "atr", None) or {}).items():
                if a is not None and math.isfinite(a) and a > 0:
                    self.atr_now[f"{s.sid}:{coin}"] = float(a)
        arm = load_arm(self.state_dir)
        self.book.capital = arm.capital_per_strategy if arm else 0.0     # not armed -> size 0 -> nothing can open
        self.retry_pending(now)
        self.book.step(now, sigs, px, c1h, prices_ok=prices_ok)

    # ------------------------------------------------------------------ dashboard
    def open_rows(self, prices: dict) -> list[dict]:
        refuse_production(prices)
        rows = []
        for leg in self.legs.values():
            if leg["state"] not in ("OPEN", "CLOSING") or not leg.get("entry_price"):
                continue
            cur, d, q = prices.get(leg["coin"]), leg["dir"], float(self._leg_qty(leg))
            pnl = None if cur is None else d * (cur - leg["entry_price"]) * q
            held = (self._now() - pd.Timestamp(leg["entry_time"])).total_seconds() / 3600
            rows.append(dict(strategy=leg["name"], coin=leg["coin"], side="long" if d > 0 else "short", entry_price=leg["entry_price"],
                             current_price=cur, pnl_usd=None if pnl is None else round(pnl, 2),
                             pnl_pct=None if cur is None else round(100 * d * (cur / leg["entry_price"] - 1), 3),
                             held_hours=round(held, 2), entry_time=leg["entry_time"], qty=_fmt(self._leg_qty(leg)),
                             funding=leg.get("funding") or 0.0, protected=leg["protect"]["S"] == "NEW", closing=leg["state"] == "CLOSING",
                             without_stop_s=None if leg.get("uncovered_since") is None else round(max(time.time() - float(leg["uncovered_since"]), 0.0), 1),
                             alert=leg.get("alert") or ("NOT MANAGED: this coin and side hold something V2 cannot match to its records. Only its "
                                                        "stop-loss on Binance is active. Check the exchange" if self._frozen(leg) else None)))
        return sorted(rows, key=lambda r: r["entry_time"], reverse=True)

    def protection_view(self) -> dict:
        """For the dashboard: which open trades have no stop-loss on Binance right now, and how long such times have lasted so far."""
        live = [g for g in self.legs.values() if g["state"] in ("OPEN", "CLOSING") and g.get("qty")]
        bare = [dict(key=g["key"], seconds=round(max(time.time() - float(g["uncovered_since"]), 0.0), 1)) for g in live if g.get("uncovered_since") is not None]
        return dict(open_trades=len(live), without_stop=bare, gaps=self.gaps["count"], long_gaps=self.gaps["long"], longest_gap_s=self.gaps["longest_s"],
                    last_gap=self.gaps["last"], alert_after_s=UNCOVERED_ALERT_S, close_after_s=UNCOVERED_CLOSE_S)

    def effective_trades(self) -> list[dict]:
        """The trade records with exchange-verified corrections laid over them at READ time. The original records (state_v2/demo_exec/
        exec_legs.json) are never rewritten: corrections live in their own file, state_v2/demo_exec/corrections.json, with the reason."""
        return apply_corrections(self.trades, self.folder)

    def recent_trades(self, n=25) -> list[dict]:
        return list(reversed(self.effective_trades()[-n:]))

    def summary(self) -> dict:
        kinds: dict[str, int] = {}
        for r in self.journal.records:
            kinds[r["status"]] = kinds.get(r["status"], 0) + 1
        return dict(mode="demo", journaled=len(self.journal.records), by_status=kinds, open_legs=len(self.legs), trades=len(self.trades),
                    duplicates_refused=self.journal.duplicates_refused, database_problem=self.db.problem, protection=self.protection_view(),
                    funding=dict(unallocated=float(sum(Decimal(u["amount"]) for u in self.funding["unallocated"])), error=self.funding.get("error")), armed=load_arm(self.state_dir) is not None)


class _Hooks:
    """What the Book calls. The executor decides what actually happens on the exchange."""

    def __init__(self, ex: DemoExecutor):
        self.ex = ex

    def on_open(self, p, now):
        return self.ex.open_leg(p, now)

    def can_open_together(self, ps, now):
        return self.ex.open_together(ps, now)

    def on_one_sided(self, opened, failed, now):
        self.ex.one_sided(opened, failed, now)

    def on_close(self, rec, now):
        self.ex.close_leg(rec, now)


def maybe_build_executor(settings, rules, safety, marks=None, transport=None, folder: Path | None = None) -> DemoExecutor | None:
    """The executor exists only when execution is explicitly on AND (armed, or a recorded trade is still open). Otherwise None (the default).
    Not armed with an open trade: it manages and closes that trade and can open nothing."""
    if settings.execution_mode != "demo" or not settings.keys_configured:
        return None
    folder = folder or settings.state_dir / "demo_exec"
    if load_arm(settings.state_dir) is None and not unfinished_trades(folder):
        return None
    from ..config import ExecConfig

    def factory(gate):
        return OrderClient(settings, gate, transport=transport)

    cfg = ExecConfig()
    if not getattr(getattr(settings, "hold", None), "time_limit_enabled", True):
        # the owner switched the 24-hour close off for DEMO trades ([hold] time_limit_enabled / V2_TIME_LIMIT): this book alone gets no
        # time limit. Stop-loss, signal exit, the 4-hour minimum and every safety rule are untouched. The paper book keeps its limit.
        cfg = replace(cfg, max_hold_hours=None)
    return DemoExecutor(folder, cfg, rules, factory, settings.state_dir, safety, marks=marks, settings_check=True)
