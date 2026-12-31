"""The dashboard's activity log: what happened, in plain sentences, newest first. DISPLAY ONLY.

It is put together from records the bot keeps anyway, and reads nothing else:
  the trades (open and closed, as the dashboard already shows them)   -> "Opened", "Closed"
  the advisor's decision log and the action log                         -> every question to Claude, its answer, and what was done with it
  the trigger log                                                       -> why a question was asked, and how the trade stood at that moment
  the order journal                                                     -> entries that were blocked, and orders Binance did not take
  the book's own events                                                 -> restarts, entries that were dropped

Nothing in this file sends, changes, decides or writes anything. A record it cannot read is left out; it never raises towards the bot
(the caller also guards it). Times are the records' own times (UTC).
"""
from __future__ import annotations

import re

import pandas as pd

from . import ai_usage
from . import decisions as dc

MAX_ROWS = 400
WHY = {
    "sharp_pullback": "the price fell back sharply from its best",
    "near_stop": "the price came close to its stop-loss",
    "near_target": "the price came close to its take-profit",
    "sharp_adverse_move": "a sharp 1-hour move went against it",
    "unusual_volatility": "the price started moving unusually fast",
    "momentum_weakening": "its momentum was weakening",
    "hold_review": "its time limit was near",
}
SAID = {dc.HOLD: "HOLD", dc.UPDATE: "move the stop-loss", dc.EXIT: "close the trade"}
BAD_ORDER = re.compile("REJECT|UNKNOWN|NOT_PLACED|DEFER")
LINK_SLACK = pd.Timedelta(minutes=3)        # a record belongs to a trade when its time is inside the trade's life, give or take this


def _ts(v):
    try:
        t = pd.Timestamp(v)
    except Exception:  # noqa: BLE001
        return None
    if t is pd.NaT:
        return None
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _px(v) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "n/a"
    return f"{v:,.2f}" if abs(v) >= 100 else f"{v:,.5g}"


def _usd(v, sign=False) -> str:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return "n/a"
    return ("-" if v < 0 else "+" if sign and v > 0 else "") + f"${abs(v):,.2f}"


def _held(hours) -> str:
    try:
        m = max(0, int(float(hours) * 60))
    except (TypeError, ValueError):
        return "an unknown time"
    d, h = divmod(m // 60, 24)
    return f"{d}d {h}h" if d else f"{h}h {m % 60:02d}m"


def _join(parts: list[str]) -> str:
    parts = list(dict.fromkeys(p for p in parts if p))
    return parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1] if parts else ""


def _short(name) -> str:
    return str(name or "").replace(" (cross-sectional momentum)", "")


def _sentence(text) -> str:
    text = " ".join(str(text or "").split())
    return text if not text or text[-1] in ".!?" else text + "."


# ---------------------------------------------------------------------- which trade does a record belong to?
class _Spans:
    def __init__(self, open_rows, history):
        self.by_key: dict[str, list] = {}
        for t in list(open_rows) + list(history):
            a = _ts(t.get("entry_time"))
            if a is None:
                continue
            b = _ts(t.get("exit_time")) if t.get("exit_time") else None
            self.by_key.setdefault(f"{t.get('sid')}:{t.get('coin')}", []).append((a, b, t))

    def find(self, key, when):
        """The trade of this strategy and coin that was open at `when` (the newest, when two fit), or None."""
        best = None
        for a, b, t in self.by_key.get(str(key), ()):
            if when is None or when < a - LINK_SLACK or (b is not None and when > b + LINK_SLACK):
                continue
            if best is None or a > best[0]:
                best = (a, t)
        return None if best is None else best[1]


def _base(time, kind, title, text, tone="", t=None, key=None, names=None) -> dict:
    sid, coin = None, None
    if t is not None:
        sid, coin = t.get("sid"), t.get("coin")
    elif key and ":" in str(key):
        s, coin = str(key).split(":", 1)
        sid = int(s) if s.isdigit() else None
    name = t.get("strategy") if t is not None else (names or {}).get(sid)
    return dict(time=time.isoformat(), kind=kind, title=title, text=text, tone=tone, trade=None if t is None else t.get("id"), sid=sid,
                strategy=_short(name) if name else None, coin=coin, side=None if t is None else t.get("side"))


# ---------------------------------------------------------------------- trades
def _opened(t: dict) -> dict | None:
    when = _ts(t.get("entry_time"))
    if when is None:
        return None
    side = "LONG (buy)" if t.get("side") == "long" else "SHORT (sell)"
    text = f"Opened {side} {t.get('coin')} at {_px(t.get('entry_price'))}, position {_usd(t.get('notional'))}."
    at = t.get("at_entry") or {}
    if at.get("summary") and not at.get("error"):
        text += " Why: " + _sentence(at["summary"])
    return _base(when, "trade", "Opened", text, "", t)


def _closed(t: dict, moved_before: bool) -> dict | None:
    when = _ts(t.get("exit_time"))
    if when is None:
        return None
    net = t.get("net")
    text = (f"Closed {t.get('side')} {t.get('coin')} at {_px(t.get('exit_price'))} after {_held(t.get('held_hours'))}: "
            f"{_usd(net, True) if net is not None else 'result not known'} after fees. ")
    odd = False
    if t.get("reason") == "sl" and moved_before:
        try:
            d = 1 if t.get("side") == "long" else -1
            odd = d * (float(t["exit_price"]) - float(t["sl"])) / float(t["sl"]) > 0.002
        except (TypeError, ValueError, KeyError, ZeroDivisionError):
            odd = False
    if odd:
        text += (f"Recorded as stop-loss, but the price was not at the stop ({_px(t.get('sl'))}): the stop had just been moved and the bot "
                 "compared it with older candles. This defect was fixed on 31 Dec 2026.")
    else:
        text += _sentence(t.get("exit_text") or "")
        if t.get("closed_by"):
            text += f" Closed by: {t['closed_by']}."
    return _base(when, "trade", "Closed", text, "" if net is None else "up" if net > 0 else "down", t)


# ---------------------------------------------------------------------- the advisor
def _why(rec: dict, trig: dict | None) -> str:
    reasons = (trig or {}).get("reasons") or [dict(type=x) for x in rec.get("trigger_reasons") or []]
    out = []
    for r in reasons:
        kind = r.get("type")
        if kind == "milestone":
            k = str(r.get("milestone") or "").lstrip("M")
            out.append(f"it reached +{k}% profit" if k else "it reached a profit milestone")
        elif kind:
            out.append(WHY.get(kind, str(kind).replace("_", " ")))
    return _join(out) or "a trigger fired"


def _stood(trig: dict | None) -> str:
    seen = ((trig or {}).get("picture") or {}).get("observed") or {}
    if seen.get("profit") is None or seen.get("price") is None:
        return ""
    return f" The trade stood at {100 * float(seen['profit']):+.2f}% (price {_px(seen['price'])})."


def _decision(rec: dict, trig: dict | None, act: dict | None) -> tuple[str, str, str]:
    """-> (title, text, tone) for one record of the decision log."""
    outcome, said, why = rec.get("outcome"), rec.get("decision"), _why(rec, trig)
    asked = f"Claude was asked because {why}.{_stood(trig)}"
    if outcome == "skipped":
        return "Claude: not asked", f"A trigger fired ({why}), but Claude was not asked: {_sentence(rec.get('why') or 'no reason recorded')}", ""
    if outcome == "failed":
        return "Claude: no answer", f"{asked} No usable answer came back ({rec.get('code') or 'error'}): {_sentence(rec.get('why') or '')} Nothing was changed.", "warn"
    if outcome == "rejected":
        return ("Claude: answer not used", f"{asked} It answered \"{SAID.get(said, said or 'nothing usable')}\", but the answer failed a check and was "
                f"not used: {_sentence(rec.get('why') or rec.get('code') or '')} Nothing was changed.", "warn")
    reason = f" Its reason: \"{' '.join(str(rec['model_reason']).split())}\"" if rec.get("model_reason") else ""
    if said == dc.HOLD:
        done, moved = _moved_along(rec, act)
        keep = "keep the trade" if rec.get("act") else "keep the trade as it is"            # (before 31 Dec 2026 a HOLD changed no price)
        return "Claude: hold, prices moved" if moved else "Claude: hold", f"{asked} It said HOLD: {keep}.{reason}{done}", "up" if moved else ""
    what = f"move the stop-loss to {_px(rec.get('stop_price'))}" if said == dc.UPDATE else "close the trade"
    title = "Claude: move stop" if said == dc.UPDATE else "Claude: exit"
    if act is None:
        done = " Not carried out yet." if rec.get("act") else " Recorded only: nothing was done."
        return title, f"{asked} It said: {what}.{reason}{done}", ""
    if act.get("done"):
        done = (f" Done: the stop-loss was moved from {_px(act.get('stop_from'))} to {_px(act.get('stop_to'))}." if said == dc.UPDATE
                else " Done: the trade was closed.")
        return title, f"{asked} It said: {what}.{reason}{done}", "up"
    return title, f"{asked} It said: {what}.{reason} NOT done: {_sentence(act.get('why') or act.get('code') or act.get('result') or 'no reason recorded')}", "warn"


def _moved_along(rec: dict, act: dict | None) -> tuple[str, bool]:
    """What the bot did with the stop-loss and take-profit after a HOLD -> (sentence, was a price moved). Records from before 31 Dec 2026 say
    nothing: a HOLD changed no price then."""
    if act is None:
        return (" The stop-loss and take-profit were not updated yet." if rec.get("act") else ""), False
    if not act.get("done"):
        return f" The bot did not update the stop-loss and take-profit: {_sentence(act.get('why') or act.get('code') or 'no reason recorded')}", False
    out = []
    if act.get("stop_to") is not None:
        out.append(f"stop-loss from {_px(act.get('stop_from'))} to {_px(act['stop_to'])}")
    if act.get("target_to") is not None:
        out.append(f"take-profit from {_px(act.get('target_from'))} to {_px(act['target_to'])}")
    if not out:
        return " The bot kept the stop-loss and take-profit: 1.5 x and 3 x ATR from the current price would not be better for the trade.", False
    return f" The bot then moved the {_join(out)} (1.5 x and 3 x ATR from the price).", True


def _cost(rec: dict) -> float:
    try:
        return float(rec["charged"] if rec.get("charged") is not None else rec.get("cost") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _tally() -> dict:
    return dict(asked=0, hold=0, moved=0, exit=0, unused=0, failed=0, skipped=0, done=0, cost=0.0)


def _count(box: dict, rec: dict, act: dict | None) -> None:
    outcome, said = rec.get("outcome"), rec.get("decision")
    if ai_usage.sent(rec) or outcome in ("accepted", "rejected"):
        box["asked"] += 1
    if outcome == "skipped":
        box["skipped"] += 1
    elif outcome == "failed":
        box["failed"] += 1
    elif outcome == "rejected":
        box["unused"] += 1
    elif outcome == "accepted":
        box["hold" if said == dc.HOLD else "exit" if said == dc.EXIT else "moved"] += 1
        if said == dc.HOLD and act is not None and act.get("done") and act.get("stop_to") is not None:
            box["moved"] += 1                    # the bot moved the stop after this HOLD
    if act is not None and act.get("done") and act.get("result") != "kept":
        box["done"] += 1
    box["cost"] = round(box["cost"] + _cost(rec), 6)


# ---------------------------------------------------------------------- orders that did not go through, and the bot's own events
def _orders(records, names_by_text: dict) -> list[dict]:
    rows, blocked = [], {}
    for r in records or ():
        status, when = str(r.get("status") or ""), _ts(r.get("time"))
        if when is None:
            continue
        note = " ".join(str(r.get("error") or r.get("reason") or r.get("note") or "").split())[:200]
        if status == "BLOCKED":
            k = (r.get("strategy"), r.get("coin"), r.get("kind"), note)
            b = blocked.setdefault(k, dict(n=0, first=when, last=when, rec=r, note=note))
            b["n"], b["first"], b["last"] = b["n"] + 1, min(b["first"], when), max(b["last"], when)
        elif BAD_ORDER.search(status):
            what = str(r.get("kind") or "order").replace("_", " ")
            row = _base(when, "system", "Order problem", f"The {what} order for {r.get('coin')} ({_short(r.get('strategy'))}) ended as {status}"
                        + (f": {_sentence(note)}" if note else "."), "warn")
            row.update(strategy=_short(r.get("strategy")) or None, coin=r.get("coin"), sid=names_by_text.get(r.get("strategy")))
            rows.append(row)
    for b in blocked.values():
        r, hint = b["rec"], ""
        if "not in armed symbols" in b["note"]:
            hint = " (this coin is not on the approved list, so nothing was sent)"
        what = "open a trade in" if r.get("kind") == "entry" else str(r.get("kind") or "order").replace("_", " ") + " for"
        times = "once" if b["n"] == 1 else f"{b['n']} times, first on {b['first'].strftime('%d %b %H:%M')} UTC"
        row = _base(b["last"], "system", "Entry blocked" if r.get("kind") == "entry" else "Order blocked",
                    f"{_short(r.get('strategy'))} wanted to {what} {r.get('coin')}, but the order was blocked: {b['note'] or 'no reason recorded'}{hint}. "
                    f"This happened {times}.", "")
        row.update(strategy=_short(r.get("strategy")) or None, coin=r.get("coin"), sid=names_by_text.get(r.get("strategy")), repeats=b["n"])
        rows.append(row)
    return rows


def _events(events, blocked=()) -> list[dict]:
    """blocked: "strategy coin:" of every entry the journal already shows as blocked. The book notes the same entry as "not executed" each
    time; that would say it twice, so those are left out. Any other entry that was not made is one line with a count."""
    rows, dropped = [], {}
    for e in events or ():
        when, kind, text = _ts(e.get("time")), e.get("kind"), " ".join(str(e.get("text") or "").split())
        if when is None:
            continue
        if kind == "restart":
            rows.append(_base(when, "system", "Bot started", "The bot started (a restart or a new version): " + _sentence(text), ""))
        elif kind in ("entry_dropped", "pair_one_sided") and not any(text.startswith(b) for b in blocked):
            d = dropped.setdefault(text, dict(n=0, first=when, last=when))
            d["n"], d["first"], d["last"] = d["n"] + 1, min(d["first"], when), max(d["last"], when)
    for text, d in dropped.items():
        times = "" if d["n"] == 1 else f" This happened {d['n']} times, first on {d['first'].strftime('%d %b %H:%M')} UTC."
        row = _base(d["last"], "system", "Entry not made", _sentence(text) + times, "warn")
        row["repeats"] = d["n"]
        rows.append(row)
    return rows


# ---------------------------------------------------------------------- everything together
def build(*, open_rows=(), history=(), orders=(), events=(), triggers=None, decisions=None, actions=None, names=None, limit=MAX_ROWS) -> dict:
    """-> dict(rows=[newest first, at most `limit`], total, claude=dict(days=[newest first], by_trade={trade id: counts}, total=counts)).

    open_rows / history: the dashboard's own trade rows. orders: the order journal's records. events: the book's events.
    triggers / decisions / actions: id -> record, as the three logs hold them. names: strategy number -> name."""
    names, triggers, decisions = dict(names or {}), triggers or {}, decisions or {}
    spans = _Spans(open_rows, history)
    acts = {a.get("decision_id"): a for a in (actions or {}).values() if a.get("kind") == "action"}
    rows, days, by_trade, total = [], {}, {}, _tally()
    moves: dict[str, list] = {}                                       # trade key -> times at which its stop was really moved
    for rec in decisions.values():
        if rec.get("kind") not in (None, "decision"):
            continue
        when = _ts(rec.get("time"))
        if when is None:
            continue
        trig, act = triggers.get(rec.get("trigger")), acts.get(rec.get("id"))
        t = spans.find(rec.get("key"), when)
        title, text, tone = _decision(rec, trig, act)
        row = _base(when, "claude", title, text, tone, t, rec.get("key"), names)
        side = (((trig or {}).get("picture") or {}).get("position") or {}).get("side")
        row.update(side=row["side"] or side, cost=round(_cost(rec), 4), sent=bool(ai_usage.sent(rec) or rec.get("outcome") in ("accepted", "rejected")))
        rows.append(row)
        for box in (total, days.setdefault(when.strftime("%Y-%m-%d"), _tally()), by_trade.setdefault(t["id"], _tally()) if t is not None else None):
            if box is not None:
                _count(box, rec, act)
        if t is not None:
            by_trade[t["id"]]["last"] = title.replace("Claude: ", "")
        if act is not None and act.get("done") and rec.get("decision") == dc.UPDATE and _ts(act.get("time")) is not None:
            moves.setdefault(str(rec.get("key")), []).append(_ts(act["time"]))
    for t in open_rows:
        rows.append(_opened(t))
    for t in history:
        rows.append(_opened(t))
        end = _ts(t.get("exit_time"))
        near = end is not None and any(pd.Timedelta(0) <= end - m <= pd.Timedelta(minutes=5) for m in moves.get(f"{t.get('sid')}:{t.get('coin')}", ()))
        rows.append(_closed(t, near))
    by_text = {v: k for k, v in names.items()}
    said = {f"{r.get('strategy')} {r.get('coin')}:" for r in orders or () if r.get("status") == "BLOCKED"}
    rows += _orders(orders, by_text) + _events(events, said)
    rows = sorted((r for r in rows if r is not None), key=lambda r: pd.Timestamp(r["time"]), reverse=True)
    day_rows = [dict(day=day, **box) for day, box in sorted(days.items(), reverse=True)]
    return dict(rows=rows[:limit], total=len(rows), claude=dict(days=day_rows, by_trade=by_trade, total=total))


def version(out: dict) -> str:
    """Changes whenever the log has something new (the page then fetches it again)."""
    rows = out.get("rows") or []
    spent = (out.get("claude") or {}).get("total", {}).get("cost", 0)
    return f"{out.get('total', 0)}:{rows[0]['time'] if rows else ''}:{spent}:{sum(r.get('repeats', 0) for r in rows)}"
