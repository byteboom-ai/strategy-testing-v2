"""Demo execution, DRY-RUN stage: builds the exact orders that WOULD be sent to Binance Demo futures and journals them.

NOTHING is sent. This module has no HTTP client and no network code; it only receives numbers (symbol rules, balances, mark
prices) from callers. A separate Book instance (its own state file) makes the decisions, so paper positions and demo
execution records never mix. Decisions (entries, stop-loss, 4-24h rules, duplicate protection by entry key) are the Book's, unchanged.

Order shapes follow Binance USD-M futures in HEDGE mode: market entry with positionSide LONG/SHORT; the protective stop-loss as a
conditional (algo) order with explicit quantity (there is no take-profit order); timed / signal exits as opposite-side market orders on the same positionSide.
Parameter names of the algo endpoint are to be confirmed against the demo host in the first real test (Step 3).
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal
from pathlib import Path

import pandas as pd
from src.live.fsutil import replace_with_retry, set_aside

log = logging.getLogger("live.execution")

MARGIN_BUFFER = 1.05            # available margin must cover the order margin + 5%
MAX_MARK_DEVIATION = 0.01       # entry price may differ from the exchange mark price by at most 1%
LEVERAGE = 1.0
ORDER_MARKER = "V2"            # last part of every client order id: how Version 2 recognises its own orders


@dataclass(frozen=True)
class SymbolRules:
    symbol: str
    tick: Decimal
    step: Decimal
    min_qty: Decimal
    min_notional: Decimal
    max_qty: Decimal | None = None          # the largest MARKET order Binance takes for this coin (None = not given)

    @classmethod
    def from_exchange_info(cls, info: dict) -> dict[str, "SymbolRules"]:
        """The size rules of every trading perpetual. Version 2 sends MARKET orders only, and Binance may give those their own size rules
        (MARKET_LOT_SIZE) beside the general ones (LOT_SIZE): the stricter of the two is kept. A coin whose rules cannot be understood is
        left out, which makes it not tradable."""
        out = {}
        for x in info.get("symbols", []):
            if x.get("status") != "TRADING" or x.get("contractType") != "PERPETUAL":
                continue
            f = {fl["filterType"]: fl for fl in x["filters"]}
            try:
                lot, mkt = f["LOT_SIZE"], f.get("MARKET_LOT_SIZE") or {}
                step, min_qty = Decimal(lot["stepSize"]), Decimal(lot["minQty"])
                m_step, m_min = Decimal(str(mkt.get("stepSize") or "0")), Decimal(str(mkt.get("minQty") or "0"))
                if m_step > 0 and m_step != step:
                    big, small = max(step, m_step), min(step, m_step)
                    if big % small != 0:
                        continue                                        # two steps that do not fit into each other: not understood
                    step = big
                tops = [Decimal(str(v)) for v in (lot.get("maxQty"), mkt.get("maxQty")) if v not in (None, "")]
                tops = [v for v in tops if v > 0]
                if not (step > 0 and Decimal(f["PRICE_FILTER"]["tickSize"]) > 0):
                    continue
                out[x["symbol"]] = cls(x["symbol"], Decimal(f["PRICE_FILTER"]["tickSize"]), step, max(min_qty, m_min),
                                       Decimal(f.get("MIN_NOTIONAL", {}).get("notional", "0")), min(tops) if tops else None)
            except Exception:  # noqa: BLE001
                continue
        return out

    def qty_down(self, qty: float) -> Decimal:
        return (Decimal(repr(qty)) / self.step).to_integral_value(ROUND_DOWN) * self.step

    def price_round(self, price: float) -> Decimal:
        return (Decimal(repr(price)) / self.tick).to_integral_value(ROUND_HALF_UP) * self.tick


def _fmt(d: Decimal) -> str:
    return format(d.normalize(), "f")


def client_ids(entry_key: str) -> dict[str, str]:
    """Deterministic client order ids from the book's entry key 'sid:coin:dir:slot-iso' (<= 36 chars, allowed charset)."""
    sid, coin, d, slot = entry_key.split(":", 3)
    t = pd.Timestamp(slot).tz_convert("UTC").strftime("%y%m%d%H")
    base = f"{sid}-{coin}-{'L' if int(d) > 0 else 'S'}-{t}-{ORDER_MARKER}"
    return {k: f"{k}-{base}" for k in ("E", "S", "X")}


class Journal:
    """Append-only record of proposed (dry-run) orders in its own file. Refuses a client id it has already seen."""

    def __init__(self, path: Path, mode: str = "dry-run"):
        self.path = Path(path)
        self.mode = mode
        self.records: list[dict] = []
        self.duplicates_refused = 0
        self.on_change = None                     # called with each new or changed record (after it is safely on disk)
        self.damaged: Path | None = None          # where an unreadable journal was put. Whoever sends orders must act on it (executor.py)
        self._ids: set[str] = set()
        if self.path.exists():
            try:
                s = json.loads(self.path.read_text(encoding="utf-8"))
                self.records, self.duplicates_refused = s.get("records", []), s.get("duplicates_refused", 0)
                self._ids = {r["client_id"] for r in self.records}
            except Exception as e:  # noqa: BLE001
                self.records, self.duplicates_refused, self.damaged = [], 0, set_aside(self.path)
                log.error("order journal unreadable (%s); kept as %s", type(e).__name__, self.damaged.name)

    def add(self, rec: dict) -> bool:
        if rec["client_id"] in self._ids:
            self.duplicates_refused += 1
            self.save()
            return False
        self.records.append(rec)
        self._ids.add(rec["client_id"])
        self.save()
        if self.on_change:
            self.on_change(rec)
        return True

    def restore(self, records) -> int:
        """Put back records that are missing here (after a damaged or lost file). -> how many."""
        new = [r for r in {r["client_id"]: r for r in records}.values() if r["client_id"] not in self._ids]
        self.records = sorted(self.records + new, key=lambda r: str(r.get("time") or ""))
        self._ids |= {r["client_id"] for r in new}
        if new:
            self.save()
        return len(new)

    def get(self, client_id: str) -> dict | None:
        return next((r for r in self.records if r["client_id"] == client_id), None)

    def update(self, client_id: str, **fields) -> None:
        r = self.get(client_id)
        if r is not None:
            r.update(fields)
            self.save()
            if self.on_change:
                self.on_change(r)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(mode=self.mode, sent_to_exchange=0 if self.mode == "dry-run" else None,
                                       duplicates_refused=self.duplicates_refused, records=self.records), indent=1, default=str),
                       encoding="utf-8")
        replace_with_retry(tmp, self.path)


class DryRunBroker:
    """(marks / available_margin may be plain values or zero-argument functions.) Receives the Book's decisions and journals the orders that would follow. Never sends anything."""

    def __init__(self, journal: Journal, rules: dict[str, SymbolRules], available_margin: float | None,
                 assumed_equity: float, marks: dict[str, float] | None = None):
        self.j, self.rules = journal, rules
        self.available_margin = available_margin       # real demo futures available balance (None = unknown)
        self.assumed_equity = assumed_equity
        self.marks = marks or {}
        self.legs: dict[str, dict] = {}                # position key -> ids / qty of the journaled legs

    # ---------------------------------------------------------------- helpers
    def _rec(self, now, kind, p, request, status, reason="", **extra) -> dict:
        return dict(time=pd.Timestamp(now).isoformat(), client_id=request.get("newClientOrderId") or request.get("clientAlgoId"),
                    kind=kind, strategy=p["name"], sid=p["sid"], coin=p["coin"], position_key=p["key"], request=request,
                    status=status, reason=reason, **extra)

    def rebuild(self, positions: dict) -> None:
        """After a restart: re-link open book positions to their journaled legs (so their exits are journaled correctly)."""
        by_id = {r["client_id"]: r for r in self.j.records}
        for key, p in positions.items():
            if p.get("carry") or "entry_key" not in p:
                continue
            ids = client_ids(p["entry_key"])
            e = by_id.get(ids["E"])
            if e and e["status"] == "DRY_NOT_SENT":
                q = e["request"]
                self.legs[key] = dict(ids=ids, symbol=q["symbol"], qty=q["quantity"], pside=q["positionSide"],
                                      close_side="SELL" if q["side"] == "BUY" else "BUY")

    # ---------------------------------------------------------------- entry
    def on_open(self, p: dict, now) -> None:
        sym = f"{p['coin']}USDT"
        ids = client_ids(p["entry_key"])
        if p.get("carry"):
            self.j.add(self._rec(now, "entry", p, {"newClientOrderId": ids["E"]}, "DEFERRED",
                                 "Funding Carry (spot + futures legs) is implemented last"))
            return
        r = self.rules.get(sym)
        if r is None:
            self.j.add(self._rec(now, "entry", p, {"newClientOrderId": ids["E"], "symbol": sym}, "BLOCKED",
                                 "symbol not tradable on the demo exchange"))
            return
        price, d = float(p["entry_price"]), int(p["dir"])
        qty = r.qty_down(p["notional"] / price)
        notional = float(qty) * price
        checks = dict(min_qty=bool(qty >= r.min_qty), min_notional=bool(Decimal(repr(notional)) >= r.min_notional),
                      step_ok=bool(qty % r.step == 0), max_qty=bool(r.max_qty is None or qty <= r.max_qty))
        marks = self.marks() if callable(self.marks) else self.marks      # live callers pass a function: fresh each time
        mark = marks.get(sym)
        checks["mark_deviation_ok"] = True if mark is None else abs(price / mark - 1) <= MAX_MARK_DEVIATION
        need = notional / LEVERAGE * MARGIN_BUFFER
        checks["margin_needed"] = round(need, 2)
        avail = self.available_margin() if callable(self.available_margin) else self.available_margin
        checks["margin_ok_real_account"] = None if avail is None else avail >= need
        checks["margin_ok_assumed_equity"] = self.assumed_equity >= need
        hard = [k for k in ("min_qty", "min_notional", "step_ok", "max_qty", "mark_deviation_ok") if not checks[k]]
        side, pside = ("BUY", "LONG") if d > 0 else ("SELL", "SHORT")
        close_side = "SELL" if d > 0 else "BUY"
        slp = r.price_round(p["sl"])
        sane = slp > 0 and (Decimal(repr(price)) - slp) * d > 0
        checks["stop_on_correct_side"] = bool(sane)
        if not sane:
            hard.append("stop_on_correct_side")
        status = "BLOCKED" if hard else "DRY_NOT_SENT"
        why = ("failed: " + ", ".join(hard)) if hard else \
              ("" if checks["margin_ok_real_account"] else "would be refused by the balance check on the real (empty) demo wallet")
        entry = {"symbol": sym, "side": side, "positionSide": pside, "type": "MARKET", "quantity": _fmt(qty),
                 "newOrderRespType": "RESULT", "newClientOrderId": ids["E"]}
        self.j.add(self._rec(now, "entry", p, entry, status, why, checks=checks, notional=round(notional, 2), ref_price=price,
                             hold_rule="stop-loss active immediately; signal exit not before 4h; forced close at 24h"))
        if hard:
            return
        base = {"algoType": "CONDITIONAL", "symbol": sym, "side": close_side, "positionSide": pside, "quantity": _fmt(qty),
                "workingType": "MARK_PRICE"}
        self.j.add(self._rec(now, "stop_loss", p, dict(base, type="STOP_MARKET", triggerPrice=_fmt(slp), clientAlgoId=ids["S"]),
                             "DRY_NOT_SENT", "placed right after the entry fill; protects the position at once",
                             sl_distance_atr_mult=1.5))
        self.legs[p["key"]] = dict(ids=ids, symbol=sym, qty=_fmt(qty), pside=pside, close_side=close_side)

    # ---------------------------------------------------------------- exit
    def on_close(self, rec: dict, now) -> None:
        leg = self.legs.pop(rec["key"], None)
        if leg is None:
            return                                          # the entry was blocked / deferred: nothing to close
        ids, reason = leg["ids"], rec["reason"]
        info = dict(held_hours=rec["hold_hours"], book_reason=reason)
        if reason == "sl":
            return                                          # the exchange-side stop-loss does this by itself: nothing to send
        self.j.add(dict(time=pd.Timestamp(now).isoformat(), client_id=f"CANCEL-{ids['S']}", kind="cancel_protective",
                        strategy=rec["name"], sid=rec["sid"], coin=rec["coin"], position_key=rec["key"],
                        request={"symbol": leg["symbol"], "origClientAlgoId": ids["S"]}, status="DRY_NOT_SENT",
                        reason="position closing: remove the stop-loss", **info))
        order = {"symbol": leg["symbol"], "side": leg["close_side"], "positionSide": leg["pside"], "type": "MARKET",
                 "quantity": leg["qty"], "newOrderRespType": "RESULT", "newClientOrderId": ids["X"]}
        self.j.add(dict(time=pd.Timestamp(now).isoformat(), client_id=ids["X"], kind="exit", strategy=rec["name"], sid=rec["sid"],
                        coin=rec["coin"], position_key=rec["key"], request=order, status="DRY_NOT_SENT",
                        reason="24h limit" if reason == "time" else "signal exit (allowed: held >= 4h)", **info))


class DryRunExecutor:
    """A second Book (own state file) with the dry-run broker attached. Fed the same signals/prices as the paper book."""

    def __init__(self, folder: Path, cfg, rules, available_margin, assumed_equity: float, n_strategies: int = 9,
                 enter_existing: bool = False, marks=None, name: str = "demo_dryrun"):
        from .book import Book

        self.folder = Path(folder)
        self.journal = Journal(self.folder / f"{name}_journal.json")
        self.broker = DryRunBroker(self.journal, rules, available_margin, assumed_equity, marks)
        self.capital = assumed_equity / n_strategies          # per-strategy capital = equity / 9
        self.book = Book(cfg, self.folder / f"{name}_book.json", self.capital, enter_existing, broker=self.broker)
        self.broker.rebuild(self.book.positions)

    def step(self, *a, **kw) -> None:
        self.book.step(*a, **kw)

    def summary(self) -> dict:
        kinds: dict[str, int] = {}
        for r in self.journal.records:
            kinds[r["kind"]] = kinds.get(r["kind"], 0) + 1
        return dict(mode="dry-run", journaled=len(self.journal.records), by_kind=kinds, sent=0,
                    duplicates_refused=self.journal.duplicates_refused)
