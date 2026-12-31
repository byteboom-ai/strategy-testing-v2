"""Turns the records of ONE closed trade into its story: opening, every change, every Claude call, closing, result. Pure: no files, no network.

Two things are never mixed up:
  * what Claude SAID (an answer in the decision log) and what was really DONE (a moved stop order in the order journal, an action record);
  * a call that was SENT (it has an "ask" record, written before sending) and a trigger that was not asked about (budget, daily limit).
The figures of a demo trade are Version 2's own: this trade's fills, commissions and funding as Binance reported them. Binance's "realized PnL" field is
not used on purpose: several strategies share one Binance position, and that field is worked out from everybody's average entry price.
"""
from __future__ import annotations

import re

from .config import LABEL
from .util import HOUR_MS, money, num, one_line, percent, price, quantity, to_ms

LEVERAGE = 1                                 # Version 2 refuses an entry unless Binance shows exactly 1x for the coin (src/live/readiness.py)
SAID = {"HOLD": "HOLD", "EXIT": "CLOSE", "UPDATE_STOP_LOSS": "MOVE SL"}
WHY_ASKED = {"sharp_pullback": "sharp pullback", "near_stop": "close to the stop-loss", "near_target": "close to the take-profit",
             "sharp_adverse_move": "sharp move against it", "unusual_volatility": "unusual volatility", "momentum_weakening": "momentum weakening",
             "hold_review": "time limit near"}
REASON = {"sl": "Stop-loss (SL) reached", "tp": "Take-profit (TP) reached", "ai": "AI CLOSE: Claude said CLOSE and the bot closed it", "signal": "The strategy's signal switched off",
          "time": "Holding time limit reached", "hold_end": "The extended holding time ended", "manual": "Manual close (close-all command)",
          "test": "Test trade closed", "protection_failed": "The stop-loss could not be placed, so the bot closed at once",
          "unexplained": "Gone from Binance without an order that explains all of it", "exit": "Closed by the bot"}
CLOSED_BY = {"bot market order": "market order of the bot", "exchange order": "stop order on Binance"}
RESULT_FROM = {"fills": "Binance's own fills and fees of this trade", "fills (incomplete)": "Binance's fills; a missing part is estimated",
               "estimated": "estimated: Binance's fills could not be read", "unavailable": "not known: Binance's fill prices could not be read"}
_REPLACES = re.compile(r"replaces \S+ \(([\d.]+) -> ([\d.]+)\)")

# after the close, before the report: how long a missing last piece is waited for (then the report goes out without it)
SETTLE_MS, ANSWER_MS, ACTION_MS, FUNDING_MS = 60_000, 300_000, 120_000, 1_800_000
FUNDING_LATE_MS = 300_000                    # a funding payment of a full hour is in Version 2's records this long after the hour, once they were read


def exit_time(t: dict) -> int | None:
    return to_ms(t.get("exit_ms")) or to_ms(t.get("time") or t.get("exit_time"))


def funding_open(env: str, t: dict, funding_until: int | None) -> bool:
    """May a funding payment of this trade still be missing? Binance charges at full hours, so only the last full hour before the exit matters."""
    if env == "PAPER" or t.get("funding_final"):
        return False
    exit_ms, entry = exit_time(t), to_ms(t.get("entry_ms")) or to_ms(t.get("entry_time")) or 0
    hour = exit_ms - exit_ms % HOUR_MS
    return hour + 120_000 > entry and (funding_until is None or funding_until < hour + FUNDING_LATE_MS)


def still_missing(env: str, recs: dict, closed_seen_ms: int, funding_until: int | None, now_ms: int) -> str:
    """Why the report must wait a little longer, or "" when the story is complete (or has been waited for long enough)."""
    t, waited = recs["closed"][-1], now_ms - closed_seen_ms
    exit_ms = exit_time(t)
    if now_ms - exit_ms < SETTLE_MS and waited < 5 * SETTLE_MS:
        return "just closed"
    done = {r["id"] for r in recs.get("decision", [])}
    if waited < ANSWER_MS and any(f"{a['trigger']}:D{a['attempt']}" not in done for a in recs.get("ask", [])):
        return "a question to Claude has no recorded answer yet"
    acted = {r["id"] for r in recs.get("action", [])}
    if waited < ACTION_MS and any(f"{x['trigger']}:R{x['attempt']}" not in acted for x in recs.get("action_start", [])):
        return "an action has no recorded result yet"
    if waited < FUNDING_MS and funding_open(env, t, funding_until):
        return "the last funding payment may not be booked yet"
    return ""


def _reasons(reasons) -> str:
    out = []
    for r in reasons or []:
        kind = r.get("type") if isinstance(r, dict) else r
        if kind == "milestone":
            k = str(r.get("milestone") or "").lstrip("M") if isinstance(r, dict) else ""
            out.append(f"+{k}% profit" if k else "profit milestone")
        elif kind:
            out.append(WHY_ASKED.get(kind, str(kind).replace("_", " ")))
    return " and ".join(dict.fromkeys(out))


class _Line:
    """One line of the timeline. rank: the order inside the same moment. minor: left out first when space is short. more, quote: details and Claude's own
    words. file_only: the message already says it elsewhere (a total, the reason of a call), so only the long version repeats it."""

    def __init__(self, ms, rank, text, more="", quote="", minor=False, file_only=False):
        self.ms, self.rank, self.text, self.more, self.quote, self.minor, self.file_only = ms, rank, text, more, quote, minor, file_only


def _stop_moves(recs: dict) -> list[dict]:
    """Every stop-loss that really became active at a new price. Proof: the order journal, and the executor's own list while the trade was open."""
    out = {str(m.get("new_id")): dict(ms=to_ms(m.get("time")), old=num(m.get("old")), new=num(m.get("new"))) for m in recs.get("stop_move", [])}
    for o in recs.get("order", []):
        m = _REPLACES.search(str(o.get("note") or "")) if o.get("kind") == "stop_loss" else None
        if m and o["client_id"] not in out:
            out[o["client_id"]] = dict(ms=to_ms(o.get("time")), old=num(m.group(1)), new=num(m.group(2)))
    return sorted((m for m in out.values() if m["ms"] is not None and m["new"] is not None), key=lambda m: m["ms"])


def _target_moves(recs: dict) -> list[dict]:
    out = [dict(ms=to_ms(m.get("time")), old=num(m.get("old")), new=num(m.get("new"))) for m in recs.get("target_move", [])]
    for a in recs.get("action", []):
        new, ms = num(a.get("target_to")), to_ms(a.get("time"))
        if a.get("done") and new is not None and ms is not None and not any(_near(m["new"], new) for m in out):      # (it only ever moves one way)
            out.append(dict(ms=ms, old=num(a.get("target_from")), new=new))
    return sorted((m for m in out if m["ms"] is not None and m["new"] is not None), key=lambda m: m["ms"])


def _near(a, b) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1e-6 * max(abs(a), abs(b), 1e-9)


def _calls(recs: dict) -> list[dict]:
    """Every question that was really sent to Claude, with its answer and what was done with it. The bot's own test advisor ("mock") is not Claude."""
    triggers, decisions = {r["id"]: r for r in recs.get("trigger", [])}, {r["id"]: r for r in recs.get("decision", [])}
    starts, results = {r["id"]: r for r in recs.get("action_start", [])}, {r["id"]: r for r in recs.get("action", [])}
    out = []
    for a in recs.get("ask", []):
        if a.get("mode") != "real":
            continue
        trig, n = a["trigger"], a["attempt"]
        d, start, res = decisions.get(f"{trig}:D{n}") or {}, starts.get(f"{trig}:X{n}"), results.get(f"{trig}:R{n}")
        out.append(dict(ms=to_ms(a.get("time")), answered_ms=to_ms(d.get("answered_at")) or to_ms(a.get("time")), attempt=n,
                        why=_reasons((triggers.get(trig) or {}).get("reasons") or d.get("trigger_reasons")), seen=triggers.get(trig) or {},
                        said=d.get("decision"), outcome=d.get("outcome"), code=d.get("code"), problem=one_line(d.get("why")), reason=one_line(d.get("model_reason")),
                        own_price=num(d.get("stop_price")), wanted=bool(d.get("act")), start=start, result=res))
    return sorted(out, key=lambda c: c["ms"] or 0)


def _open_facts(env: str, t: dict, opened: dict, recs: dict) -> dict:
    d = 1 if (num(t.get("dir")) or 0) > 0 or t.get("side") == "long" else -1
    entry = num(t.get("entry_price"))
    notional = num(t.get("notional"))
    qty = num(t.get("qty"))
    if qty is None and entry and notional:
        qty = notional / entry
    if notional is None and entry and qty:
        notional = entry * qty
    entry_ms = to_ms(t.get("entry_ms")) or to_ms(t.get("entry_time")) or to_ms(opened.get("entry_time"))
    # the first stop-loss and take-profit: from before the first change, else what the trade had all along
    stops, targets = _stop_moves(recs), _target_moves(recs)
    first = next((num(o.get("triggerPrice")) for o in recs.get("order", []) if o.get("kind") == "stop_loss" and str(o["client_id"]).startswith("S-")), None)
    final_sl, final_tp = num(t.get("sl")), num(t.get("tp"))
    sl0 = first if first is not None else stops[0]["old"] if stops else final_sl if final_sl is not None else num(opened.get("sl_price") or opened.get("sl"))
    before = [num(a.get("target_from")) for a in recs.get("action_start", []) + recs.get("action", []) if num(a.get("target_from")) is not None]
    tp0 = targets[0]["old"] if targets else before[0] if before else final_tp
    coin = str(t.get("coin") or opened.get("coin") or "")
    return dict(env=env, env_label=LABEL[env], symbol=t.get("symbol") or f"{coin}USDT", side="LONG" if d > 0 else "SHORT",
                strategy=one_line(t.get("strategy") or t.get("name") or "not recorded"), dir=d, entry_price=entry, qty=qty, notional=notional, leverage=LEVERAGE,
                opened_ms=entry_ms, initial_sl=sl0, initial_tp=tp0, final_sl=final_sl, final_tp=final_tp)


def _result(net) -> str:
    return "RESULT NOT KNOWN" if net is None else "PROFIT" if net > 0 else "LOSS" if net < 0 else "BREAK-EVEN"


def tell(env: str, trade_id: str, recs: dict, notices=(), funding_missing: bool = False) -> dict:
    """The story of one closed trade. recs: source -> records (store.records). notices: the safety notices about it.
    funding_missing: it was waited for long enough, and the last funding payment is still not certain."""
    t, opened = recs["closed"][-1], (recs.get("opened") or [{}])[-1]
    s = _open_facts(env, t, opened, recs)
    exit_ms = exit_time(t)
    net, gross, funding = num(t.get("net_pnl")), num(t.get("gross_pnl")), num(t.get("funding"))
    fees = num(t.get("fees"))
    if fees is None and net is not None and gross is not None:
        fees = gross - net + (funding or 0.0)
    code, by = str(t.get("reason") or ""), str(t.get("closed_by") or "")
    how = " + ".join(CLOSED_BY.get(x.strip(), x.strip()) for x in by.replace(" (found on recovery)", "").split("+") if x.strip() and x.strip() != "unknown")
    s.update(trade_id=trade_id, closed_ms=exit_ms, exit_price=num(t.get("exit_price")), held_ms=None if s["opened_ms"] is None else max(exit_ms - s["opened_ms"], 0),
             reason_code=code, reason=REASON.get(code, f"Closed: {one_line(code) or 'reason not recorded'}"), closed_by=how, gross=gross, fees=fees,
             funding=None if env == "PAPER" else funding, net=net, result=_result(net),
             pnl_percent=None if net is None or not s["notional"] else 100 * net / s["notional"],
             result_from="simulated trade, costs are estimated" if env == "PAPER" else RESULT_FROM.get(t.get("pnl_source"), str(t.get("pnl_source") or "not recorded")))
    notes = []
    if env == "PAPER":
        notes.append("Paper trade: simulated, no order was sent to an exchange.")
    if "recovery" in by:
        notes.append("Binance closed it while the bot was not watching: the closing time is when the bot found it.")
    if funding_missing:
        notes.append("A last funding payment may still be missing from the net result.")
    if t.get("correction_note"):
        notes.append(f"Corrected from the exchange: {one_line(t['correction_note'])}")
    s["notes"] = notes
    calls, lines = _calls(recs), []
    s["ai"] = _ai_summary(calls, recs, env)
    s["calls"] = calls

    # ---------------------------------------------------------------- the timeline
    if s["opened_ms"] is not None:
        levels = [f"SL {price(s['initial_sl'])}"] * (s["initial_sl"] is not None) + [f"TP {price(s['initial_tp'])}"] * (s["initial_tp"] is not None)
        lines.append(_Line(s["opened_ms"], 0, f"Trade opened: {s['side']} at {price(s['entry_price'])}" + (f" with {' and '.join(levels)}" if levels else "")))
    carried = {r.get("milestone") for tr in recs.get("trigger", []) for r in tr.get("reasons") or [] if isinstance(r, dict) and r.get("type") == "milestone"}
    for m in recs.get("milestone", []):
        ms = to_ms(m.get("time"))
        if ms is not None:
            lines.append(_Line(ms, 1, f"Profit reached +{str(m.get('milestone') or '').lstrip('M')}%", minor=True, file_only=bool(calls) and m.get("milestone") in carried))
    for c in calls:
        lines += _call_lines(c, exit_ms)
    for d in recs.get("decision", []):
        if d.get("outcome") == "skipped" and d.get("mode") == "real" and d.get("code") != "merged" and to_ms(d.get("time")) is not None:
            lines.append(_Line(to_ms(d["time"]), 2, f"Claude not asked ({_reasons(d.get('trigger_reasons')) or 'a trigger'}): "
                               + {"budget": "daily budget used up", "call_cap": "daily limit for this trade reached", "call_target": "daily target for this trade reached"}
                               .get(d.get("code"), one_line(d.get("why")) or "no reason recorded"), minor=True))
    lines += _change_lines(recs, calls)
    for o in recs.get("order", []):
        if o.get("kind") == "stop_loss" and not str(o["client_id"]).startswith("S-") and not _REPLACES.search(str(o.get("note") or "")) and o.get("status") in ("ACK", "FILLED") \
                and not any(m.get("new_id") == o["client_id"] for m in recs.get("stop_move", [])):
            lines.append(_Line(to_ms(o.get("time")), 4, f"Stop-loss put back on Binance at {price(o.get('triggerPrice'))}"))
    for n in notices:
        lines.append(_Line(to_ms(n["time"]), 4, "Alert: " + one_line(re.sub(r"^(CRITICAL )?[\w:]+: (CRITICAL )?([\w]+:[\w]+: )?", "", str(n.get("text"))))))
    for c in (t.get("closings") or [])[:-1]:                             # closed in parts: the last part is the closing itself
        if to_ms(c.get("ms")) is not None:
            lines.append(_Line(to_ms(c["ms"]), 5, f"Part closed: {quantity(c.get('qty'))} at {price(c.get('px'))}"))
    for f in t.get("funding_events") or []:
        if to_ms(f.get("ms")) is not None:
            lines.append(_Line(to_ms(f["ms"]), 1, f"Funding {'received' if (num(f.get('amount')) or 0) > 0 else 'paid'}: {money(f.get('amount'), True)}", file_only=True))
    lines.append(_Line(exit_ms, 9, f"Trade closed at {price(s['exit_price'])}: {s['reason']}" + (f" ({how})" if how else "")))
    s["timeline"] = sorted((x for x in lines if x.ms is not None), key=lambda x: (x.ms, x.rank))
    return s


def _call_lines(c: dict, exit_ms: int) -> list[_Line]:
    head = f"Claude called{' again (second try)' if c['attempt'] > 1 else ''}" + (f" ({c['why']})" if c["why"] else "")
    seen = c["seen"]
    more = "" if seen.get("price") is None else f"The trade stood at {percent(100 * (num(seen.get('profit')) or 0))}, price {price(seen['price'])}."
    said, out = SAID.get(c["said"], c["said"] or "nothing usable"), []
    if c["said"] == "UPDATE_STOP_LOSS" and c["own_price"] is not None:
        said = f"MOVE SL to {price(c['own_price'])}"
    if c["outcome"] == "accepted":
        text = f"{head}: {said}"
        if (c["result"] or {}).get("result") == "kept":
            text += ", SL and TP kept (new ones would not have been better)"
        elif c["said"] != "HOLD" and c["result"] is None and c["start"] is None:
            text += " (recorded only, the bot did not act on it)"
    elif c["outcome"] == "rejected":
        text = f"{head}: {said}, not used" + (" (the trade had already closed)" if c["code"] == "trade_closed" else f" ({c['problem'] or c['code']})" if c["problem"] or c["code"] else "")
    elif c["outcome"] == "failed":
        text = f"{head}: no answer ({ {'timeout': 'time limit', 'interrupted': 'the bot was restarted'}.get(c['code'], c['problem'] or c['code'] or 'error') })"
    else:
        text = f"{head}: no answer was recorded"
    out.append(_Line(c["ms"], 2, text, more=more, quote=c["reason"]))
    r = c["result"]
    if r is not None and not r.get("done"):
        ms = to_ms(r.get("time")) or c["answered_ms"]
        what = {"HOLD": "New SL/TP not set", "EXIT": "Closing not carried out"}.get(c["said"], "New SL not set")
        out.append(_Line(ms, 3, f"{what}: {one_line(r.get('why') or r.get('code') or r.get('result')) or 'no reason recorded'}"))
    return out


def _change_lines(recs: dict, calls: list[dict]) -> list[_Line]:
    """SL and TP changes that really happened, old and new value, together when they were made together, with the reason where the records give one."""
    stops, targets = _stop_moves(recs), _target_moves(recs)
    groups: list[dict] = []
    for kind, moves in (("SL", stops), ("TP", targets)):
        for m in moves:
            g = next((g for g in groups if abs(g["ms"] - m["ms"]) <= 60_000 and kind not in g), None)
            if g is None:
                groups.append(g := dict(ms=m["ms"]))
            g[kind], g["ms"] = m, max(g["ms"], m["ms"])
    out = []
    for g in groups:
        cause = _cause(g, calls)
        parts = [f"{k} {price(g[k]['old'])} → {price(g[k]['new'])}" if g[k]["old"] is not None else f"{k} set to {price(g[k]['new'])}" for k in ("SL", "TP") if k in g]
        after = {"HOLD": "after Claude's HOLD", "UPDATE_STOP_LOSS": "suggested by Claude"}.get(cause["said"], "") if cause else ""
        more = ""
        if cause and cause["said"] == "HOLD" and num((cause["start"] or {}).get("atr")) is not None:
            more = f"The bot calculated them: 1.5 x and 3 x ATR ({price(cause['start']['atr'])}) from the price {price(cause['start'].get('price'))}."
        out.append(_Line(g["ms"], 3, "Moved " + ", ".join(parts) + (f" ({after})" if after else ""), more=more))
    return out


def _cause(g: dict, calls: list[dict]) -> dict | None:
    """The Claude call this change belongs to: the bot started an action for exactly this new price. (A price only ever moves one way, so a value is
    reached once.)"""
    for c in calls:
        for k, field in (("SL", "stop_to"), ("TP", "target_to")):
            if k in g and any(_near(num((x or {}).get(field)), g[k]["new"]) for x in (c["start"], c["result"])):
                return c
    return None


def _ai_summary(calls: list[dict], recs: dict, env: str) -> dict:
    """Counts. `done` ones are counted from what really happened, never from what was suggested."""
    count = lambda f: sum(1 for c in calls if f(c))                                                     # noqa: E731
    finished = [c for c in calls if c["outcome"] == "accepted" and c["result"] is not None]
    wanted = [c for c in calls if (c["said"] == "UPDATE_STOP_LOSS" and c["own_price"] is not None)
              or (c["said"] == "HOLD" and c["start"] is not None and (num(c["start"].get("stop_to")) is not None or num(c["start"].get("target_to")) is not None))]
    sl_done = sum(1 for m in _stop_moves(recs) if _cause(dict(ms=m["ms"], SL=m), calls) is not None)
    tp_done = sum(1 for m in _target_moves(recs) if _cause(dict(ms=m["ms"], TP=m), calls) is not None)
    return dict(calls=len(calls), hold=count(lambda c: c["said"] == "HOLD"), close=count(lambda c: c["said"] == "EXIT"),
                move_sl=count(lambda c: c["said"] == "UPDATE_STOP_LOSS"), accepted=count(lambda c: c["outcome"] == "accepted"),
                rejected=count(lambda c: c["outcome"] == "rejected"), no_answer=count(lambda c: c["outcome"] not in ("accepted", "rejected")),
                proposed=len(wanted), sl_done=sl_done, tp_done=tp_done,
                close_done=sum(1 for c in finished if c["said"] == "EXIT" and c["result"].get("done")),
                failed=sum(1 for c in finished if not c["result"].get("done")),
                not_asked=sum(1 for d in recs.get("decision", []) if d.get("outcome") == "skipped" and d.get("mode") == "real" and d.get("code") != "merged"))

