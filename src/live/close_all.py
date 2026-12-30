"""Close every open trade of Version 2 on a person's command:  python scripts/emergency_stop.py close-all

Always in this order:
  1. new trades are halted. The halt stays afterwards: a person resumes;
  2. each open trade of Version 2 is closed for ITS OWN recorded quantity, through the same exit as every other exit: cancel its own
     stop-loss, sell its own quantity at market, check Binance, record the fills (executor._exit_leg). An exit that does not finish is
     tried again on the executor's schedule and is never given up;
  3. the account is read again. "Done" is said only when the records hold no unfinished trade and Binance shows none of our orders.
     What is on the account then is listed as not Version 2's.

Never:
  * anything Version 2 has no record of: no such position is closed and no such order is cancelled;
  * a trade on a coin and side that holds something unexplained (the start-up check froze it). Its recorded quantity may be wrong there,
    and selling it could sell somebody else's share. It is listed with what Binance shows, for a person to close on the exchange;
  * anything at all when execution is switched off, the state folder is not Version 2's, or the start-up check refused the start.

Who does the work: the program that owns the records. A running bot keeps them in memory, so the command hands the request over in a file
(CLOSE_ALL.json in the state folder) and the bot acts at its next cycle. With no bot running, the command does the work itself. Either
way it is the same code: `step`, then `survey`.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pandas as pd

from .fsutil import replace_with_retry
from .instance import TOL, own_records, require_inside

log = logging.getLogger("live.close_all")

REQUEST_FILE = "CLOSE_ALL.json"
PHRASE = "CLOSE ALL"                       # what a person types to confirm
REASON = "manual"                          # the exit reason in the trade records (book.close_by_person writes the same word)
HALT_TEXT = "close-all: a person asked to close every open trade of Version 2"
ACTIVE_MINUTES = 10                        # a request that is not finished after this long is ended and says what is left
ACTIVE, FINAL = ("requested", "working"), ("done", "not_done", "blocked", "withdrawn")


def _now() -> pd.Timestamp:
    return pd.Timestamp.now(tz="UTC")


def _iso(t) -> str:
    return pd.Timestamp(t).isoformat()


# ====================================================================== the request file (how a running bot is asked)
def read(state_dir: Path) -> dict | None:
    """The last close-all request, or None. A file that cannot be read counts as none: a damaged request must never close anything."""
    try:
        d = json.loads((Path(state_dir) / REQUEST_FILE).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) and d.get("status") in ACTIVE + FINAL else None
    except Exception:  # noqa: BLE001
        return None


def _write(state_dir: Path, req: dict) -> dict:
    p = Path(state_dir) / REQUEST_FILE
    require_inside(p, state_dir)                                             # only ever inside Version 2's own marked folder
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(req, indent=1, default=str), encoding="utf-8")
    replace_with_retry(tmp, p)
    return req


def active(state_dir: Path) -> dict | None:
    """The request that is still to be worked on, or None."""
    req = read(state_dir)
    return req if req and req["status"] in ACTIVE else None


def ask(state_dir: Path, now=None, by: str = "manual") -> dict:
    """Write the request. One that is still being worked on is kept as it is, so asking twice asks once."""
    now = pd.Timestamp(now) if now is not None else _now()
    req = active(state_dir)
    if req is not None and now < pd.Timestamp(req["expires"]):
        return req
    return _write(state_dir, dict(id=now.strftime("%Y%m%dT%H%M%S"), status="requested", requested_at=_iso(now), by=by,
                                  expires=_iso(now + pd.Timedelta(minutes=ACTIVE_MINUTES)), handled_at=None, passes=0, report=None))


def withdraw(state_dir: Path, why: str, now=None) -> dict | None:
    """End a request that is not finished. Trades that are already being closed are still closed: that cannot be taken back."""
    req = active(state_dir)
    if req is None:
        return None
    return _write(state_dir, dict(req, status="withdrawn", finished_at=_iso(now if now is not None else _now()), note=why))


def answer(state_dir: Path, req: dict, report: dict, now=None) -> dict:
    """Store what one pass found. The request ends when it is done, when nothing can be sent, or when its time is over."""
    now = pd.Timestamp(now) if now is not None else _now()
    status = report["status"] if report["status"] in ("done", "blocked") else "working"
    if status == "working" and now >= pd.Timestamp(req["expires"]):
        status = "not_done"
    req = dict(req, status=status, handled_at=_iso(now), passes=int(req.get("passes") or 0) + 1, report=report)
    if status in FINAL:
        req["finished_at"] = _iso(now)
    return _write(state_dir, req)


# ====================================================================== the work
def halt(guard) -> None:
    """Step 1, before anything else, and also when nothing can be closed."""
    if guard is not None:
        guard.halt(HALT_TEXT, "manual")      # (a no-op when a halt that needs a person exists; a halt that would clear itself is replaced)


def step(ex, guard, now, prices: dict | None = None, carry_on: bool = True) -> None:
    """One pass over Version 2's own records: halt, then start the exit of every open trade that may be closed. Safe to repeat: a trade
    that is already closing is not started again, and the exit itself sends only what is still open of that trade.
    carry_on=False: the caller (the bot's own cycle) has just run the executor's regular work, so it is not run twice."""
    halt(guard)
    if carry_on:
        ex.retry_pending(now)                    # exits that did not finish, stops that fired, a stop that was being moved
        ex.finish_interrupted_entries(now)       # an entry whose answer was never seen: found and given its stop, so that it can be closed
    for key, leg in list(ex.legs.items()):
        if leg["state"] != "OPEN" or not leg.get("qty") or ex._frozen(leg):
            continue
        price = (prices or {}).get(leg["coin"])
        try:
            if not ex.book.close_by_person(key, pd.Timestamp(now), price):                    # the usual way: the book closes, the executor sells
                ex.close_leg(dict(key=key, reason=REASON, exit_price=price), now)             # a trade without a book position
        except Exception as e:  # noqa: BLE001   (one trade that fails must not stop the others)
            log.exception("close-all: %s could not be started", key)
            ex._halt(f"close-all: closing {key} failed ({type(e).__name__})", "exit-failed")


def _mine(ex) -> list[dict]:
    """Version 2's unfinished trades, from its own records."""
    out = []
    for key, g in ex.legs.items():
        if g["state"] in ("CLOSED", "NOT_PLACED"):
            continue
        try:
            qty = f"{float(ex._leg_qty(g)):g}" if g.get("qty") else "not known yet"
        except Exception:  # noqa: BLE001
            qty = "not known"
        out.append(dict(key=key, trade=f"{g['name']} {g['coin']} {'long' if g['dir'] > 0 else 'short'}", symbol=g["symbol"], side=g["pside"],
                        state=g["state"], qty=qty, frozen=bool(ex._frozen(g)), alert=g.get("alert") or ""))
    return out


def survey(ex, reading: dict | None, now=None) -> dict:
    """What the records and one reading of the account say. Sends nothing.
    status: 'done' | 'working' (something of ours is still open or closing) | 'unknown' (the account could not be read, or the reading is
    older than our last order: nothing is confirmed)."""
    ids, qty = own_records(ex.state_dir, ex.folder)
    kept = {i for g in ex.legs.values() if g["state"] not in ("CLOSED", "NOT_PLACED")                # the stop of a trade that is still open belongs there
            for i in (g["ids"]["S"], *(g.get("restoring") or {}).values())}
    return _report(_mine(ex), ids, qty, reading, bool(reading and reading.get("ok")) and ex.reading_is_current(reading), now, kept)


def survey_records(state_dir: Path, reading: dict | None, now=None) -> dict:
    """The same, when Version 2 has no unfinished trade on record and so no executor exists: nothing of ours can be open; is anything of
    ours still on Binance, and what else is there?"""
    ids, qty = own_records(state_dir)
    return _report([], ids, qty, reading, bool(reading and reading.get("ok")), now)


def _report(mine: list, ids: set, qty: dict, reading: dict | None, current: bool, now=None, kept: set = frozenset()) -> dict:
    now = pd.Timestamp(now) if now is not None else _now()
    readable = bool(reading and reading.get("ok"))
    our_orders, not_ours = [], []
    if readable:
        for rows, name, what in ((reading.get("algo", []), "clientAlgoId", "conditional order"), (reading.get("open_orders", []), "clientOrderId", "open order")):
            for a in rows:
                cid = a.get(name) or ""
                if cid not in kept:
                    (our_orders if cid in ids else not_ours).append(f"{what} {cid or '(no id)'} on {a.get('symbol')}")
        for (sym, side), q in sorted(reading.get("positions", {}).items()):
            own = qty.get((sym, side), 0.0)
            if float(q) > own + TOL:
                not_ours.append(f"position {sym} {side}: Binance shows {float(q):g}, Version 2's records explain {own:g}")
    left = [m for m in mine if not m["frozen"] and m["state"] != "UNEXPLAINED"]
    alone = [m for m in mine if m["frozen"] or m["state"] == "UNEXPLAINED"]
    if not readable:
        status, text = "unknown", "NOT CONFIRMED: the demo account could not be read (" + str((reading or {}).get("error") or "no reading") + ")"
    elif not current:
        status, text = "unknown", "NOT CONFIRMED YET: the last account reading is older than the last order; it is read again"
    elif not mine and not our_orders:
        status, text = "done", "DONE: Version 2 has no open trade and none of its orders is on Binance."
    else:
        status = "working"
        text = "NOT DONE: " + "; ".join(x for x in (
            f"{len(left)} trade(s) still open or closing" if left else "",
            f"{len(alone)} trade(s) NOT closed by the program, a person must close them on the exchange" if alone else "",
            f"{len(our_orders)} order(s) of Version 2 still on Binance that no open trade needs" if our_orders else "") if x)
    return dict(status=status, text=text, time=_iso(now), left=left, left_alone=alone, our_orders=our_orders, not_ours=not_ours, account_read=readable)


def blocked(why: str, open_trades: list | None = None, now=None) -> dict:
    """Nothing can be sent, and why. The same shape as `survey`."""
    return dict(status="blocked", text="NOTHING WAS SENT: " + why, time=_iso(now if now is not None else _now()), left=[], left_alone=[],
                our_orders=[], not_ours=[], account_read=False, open_on_record=list(open_trades or []))


def lines(report: dict) -> list[str]:
    """The report for a person."""
    out = [report["text"]]
    for m in report.get("left") or []:
        out.append(f"   still {'closing' if m['state'] == 'CLOSING' else m['state'].lower()}: {m['trade']}, quantity {m['qty']}" + (f"  [{m['alert'][:160]}]" if m["alert"] else ""))
    for m in report.get("left_alone") or []:
        why = "its coin and side hold something Version 2 cannot match to its records" if m["frozen"] else "Binance no longer shows it and no order of ours explains that"
        out.append(f"   NOT closed: {m['trade']}, recorded quantity {m['qty']} ({m['symbol']} {m['side']}): {why}. Only its stop-loss on Binance protects it.")
    for x in report.get("our_orders") or []:
        out.append(f"   still on Binance: {x}")
    for x in report.get("open_on_record") or []:
        out.append(f"   open on record: {x}")
    if report.get("not_ours"):
        out.append("   Not Version 2's (no record of it; never touched):")
        out += [f"      {x}" for x in report["not_ours"]]
    return out
