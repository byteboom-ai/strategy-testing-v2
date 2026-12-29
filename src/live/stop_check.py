"""Phase 5: is the stop-loss the bot THINKS a trade has really on Binance DEMO, exactly so, right now? READ ONLY.

One allow-listed, signed GET (the list of open conditional orders) through the read-only demo client, which can send nothing else.
This file has no order client, no executor, and no way to place, change or cancel anything. Its answer is used for one thing: to mark
an accepted decision "actionable" or "not actionable" in the decision log. NOTHING ACTS ON THAT MARK in this version.

A mark is short-lived on purpose (at most 5 seconds from the moment the read was started). It is NOT a permission: whatever may one day
act on a decision must read the exchange again itself, immediately before acting. A stop can fire in the instant after any read.
"""
from __future__ import annotations

import re
import time
from decimal import Decimal, InvalidOperation

from .settings import redact

STOP_PATH = "/fapi/v1/openAlgoOrders"
LIVE = {"NEW", "WORKING", "ACTIVE"}
MAX_SECONDS = 5.0                       # the longest a read may count as fresh, and the longest a mark may live. Config can only shorten it.


def _same(a, b) -> bool:
    try:
        return a is not None and b is not None and Decimal(str(a)) == Decimal(str(b))
    except (InvalidOperation, ValueError):
        return False


class StopReader:
    """Reads the open conditional orders of the demo account. `client` is the read-only demo client (GET only, allow-listed paths)."""

    def __init__(self, client, clock=time.time, timer=time.monotonic):
        self.client, self.clock, self.timer = client, clock, timer

    def read(self) -> dict:
        """-> dict(ok, rows, error, started (stopwatch), started_wall, took). Never raises."""
        t0, w0 = self.timer(), self.clock()
        try:
            rows = self.client._signed("futures", STOP_PATH)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError("unexpected answer")
            return dict(ok=True, rows=rows, error="", started=t0, started_wall=w0, took=self.timer() - t0)
        except Exception as e:  # noqa: BLE001   (no reading = not actionable; the loop goes on)
            return dict(ok=False, rows=[], error=redact(f"{type(e).__name__}: {e}")[:160], started=t0, started_wall=w0, took=self.timer() - t0)


def safety_block(guard, reconciliation, age=None, max_age: float | None = None) -> str:
    """Why nothing may be marked actionable right now ('' = no reason). `guard` is the safety guard, `reconciliation()` gives the last
    comparison of the bot's records with the exchange. Anything unknown or unreadable counts as a reason.
    Phase 6: `age()` gives how many seconds ago (by the stopwatch) the exchange reading behind that comparison was STARTED, or None
    when that is not known. With `max_age`, a comparison that is older, or of unknown age, is a reason too."""
    try:
        if guard is None:
            return "no safety guard"
        if guard.halted() is not None:
            return "trading is halted"
        rec = reconciliation()
        if rec is None:
            return "no reconciliation has run yet"
        if rec.ok is not True:
            return "the last reconciliation was not clean"
        if max_age is not None:
            a = age() if age is not None else None
            if a is None:
                return "the age of the last reconciliation is not known"
            if not 0 <= a <= max_age:
                return f"the last reconciliation is {a:.0f} seconds old (limit {max_age:g})"
        return ""
    except Exception as e:  # noqa: BLE001
        return f"the safety state cannot be read ({type(e).__name__})"


def judge(read: dict | None, *, trade: dict, stop_at_request, now: float, max_age: float) -> dict:
    """Compare one reading with what the bot holds for this trade. -> dict(ok, code, why, seen, age). Pure; never raises.
    `now` is the stopwatch time of this moment; the age is counted from the START of the read (what was read cannot be newer)."""
    try:
        return _judge(read, trade, stop_at_request, now, min(float(max_age), MAX_SECONDS))
    except Exception as e:  # noqa: BLE001
        return dict(ok=False, code="check_error", why=f"the stop check failed ({type(e).__name__})", seen=None, age=None)


def _judge(read, trade, stop_at_request, now, max_age) -> dict:
    def no(code, why, seen=None, age=None):
        return dict(ok=False, code=code, why=why, seen=seen, age=age)

    if read is None:
        return no("no_stop_read", "the stop could not be read from Binance (no reader)")
    if not read.get("ok"):
        return no("stop_read_failed", f"the stop could not be read from Binance: {read.get('error') or 'no answer'}")
    age = now - read["started"]
    if not 0 <= age <= max_age:
        return no("stop_read_old", f"the reading is {age:.1f} seconds old; the limit is {max_age:g}", age=age)
    cid, sym = trade.get("stop_id"), f"{trade['coin']}USDT"
    if not cid or stop_at_request is None or not trade.get("stop_confirmed"):
        return no("no_confirmed_stop", "the bot holds no confirmed stop for this trade", age=age)
    family = re.compile(r"^S\d*-" + re.escape(str(trade["id"])[2:]) + "$")            # every stop id this trade ever had or could get
    mine = [r for r in read["rows"] if family.match(str(r.get("clientAlgoId") or ""))]
    rows = [r for r in mine if r.get("clientAlgoId") == cid]
    if not rows:
        return no("stop_not_on_exchange", f"stop {cid} is not among the open orders on Binance", age=age)
    if len(mine) != 1:
        return no("stop_duplicate", f"{len(mine)} open stops belong to this trade on Binance; exactly one is expected", age=age)
    r = rows[0]
    seen = dict(id=cid, price=str(r.get("triggerPrice")), qty=str(r.get("quantity")), status=str(r.get("algoStatus") or r.get("status") or ""),
                side=r.get("side"), position_side=r.get("positionSide"), symbol=r.get("symbol"))
    if str(r.get("actualOrderId") or "").strip() not in ("", "0", "None") or seen["status"].upper() not in LIVE:
        return no("stop_not_live", f"stop {cid} is {seen['status'] or 'in an unknown state'} on Binance", seen, age)
    if r.get("symbol") != sym or r.get("side") != ("SELL" if trade["dir"] > 0 else "BUY") or r.get("positionSide") != ("LONG" if trade["dir"] > 0 else "SHORT"):
        return no("stop_wrong_side", f"stop {cid} on Binance is not a closing order for this trade", seen, age)
    if not _same(r.get("triggerPrice"), stop_at_request) or not _same(r.get("triggerPrice"), trade.get("sl")):
        return no("stop_price_differs", f"stop {cid} is at {r.get('triggerPrice')} on Binance; the question was asked about {stop_at_request:g}", seen, age)
    if not _same(r.get("quantity"), trade.get("qty")):
        return no("stop_qty_differs", f"stop {cid} is for {r.get('quantity')} on Binance; the trade is {trade.get('qty')}", seen, age)
    return dict(ok=True, code="", why="", seen=seen, age=age)


def mark_alive(rec: dict, now_wall: float) -> bool:
    """Is this decision record's "actionable" mark still alive at `now_wall` (seconds since 1970)? Alive is NOT permission to act:
    an executor must still read the exchange itself. Anything unclear is not alive."""
    try:
        until = rec.get("valid_until_wall")
        return (rec.get("actionable") is True and rec.get("executed") is False and rec.get("outcome") == "accepted"
                and isinstance(until, (int, float)) and not isinstance(until, bool) and float(now_wall) < float(until))
    except Exception:  # noqa: BLE001
        return False
