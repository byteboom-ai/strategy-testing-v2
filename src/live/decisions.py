"""Phase 4: check an advisor's answer before anything may be done with it. Pure Python: no network, no files, no order code.

The answer must be exactly ONE JSON object:
    {"trigger": "<the trigger id it answers>", "decision": "HOLD" | "UPDATE_STOP_LOSS" | "EXIT",
     "stop_price": <number, only with UPDATE_STOP_LOSS>, "reason": "<short text>"}

`check()` returns a verdict. A rejection always means: keep the stop that is confirmed on Binance, do nothing.
There is no way to ask for a stop to be removed or loosened: the format has no word for it and the rules refuse the price.
"""
from __future__ import annotations

import json
import math
from decimal import Decimal, InvalidOperation

HOLD, UPDATE, EXIT = "HOLD", "UPDATE_STOP_LOSS", "EXIT"
DECISIONS = (HOLD, UPDATE, EXIT)
FIELDS = ("trigger", "decision", "stop_price", "reason")
MAX_PRICE = Decimal("1e12")
FORMAT = ('Answer with exactly one JSON object and nothing else: {"trigger": "<trigger id>", "decision": "HOLD" | "UPDATE_STOP_LOSS" | "EXIT", '
          '"stop_price": <number, only with UPDATE_STOP_LOSS>, "reason": "<short text>"}')


class _Bad(ValueError):
    def __init__(self, code: str, why: str):
        super().__init__(why)
        self.code, self.why = code, why


def _no_constant(name):
    raise _Bad("bad_json", f"{name} is not a number an answer may contain")


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    twice = sorted({k for k in keys if keys.count(k) > 1})
    if twice:
        raise _Bad("contradiction", f"the answer gives {', '.join(twice)} more than once")
    return dict(pairs)


def parse(text) -> dict:
    """The answer as a dict with exact numbers, or _Bad. Nothing is repaired: no text is cut away, no quote is fixed."""
    if not isinstance(text, str):
        raise _Bad("bad_json", f"the answer is not text ({type(text).__name__})")
    if not text.strip():
        raise _Bad("bad_json", "the answer is empty")
    try:
        obj = json.loads(text, parse_float=Decimal, parse_int=Decimal, parse_constant=_no_constant, object_pairs_hook=_pairs)
    except _Bad:
        raise
    except (ValueError, RecursionError, InvalidOperation) as e:
        raise _Bad("bad_json", f"the answer is not valid JSON ({type(e).__name__})") from e
    if not isinstance(obj, dict):
        raise _Bad("bad_format", "the answer is not one JSON object")
    return obj


def _fields(obj: dict, max_reason: int) -> tuple[str, Decimal | None, str]:
    unknown = sorted(k for k in obj if k not in FIELDS)
    if unknown:
        raise _Bad("bad_format", "unknown field(s): " + ", ".join(map(str, unknown))[:120])
    for k in ("trigger", "decision", "reason"):
        if k not in obj:
            raise _Bad("bad_format", f"'{k}' is missing")
        if not isinstance(obj[k], str):
            raise _Bad("bad_format", f"'{k}' is not text")
    decision, reason, price = obj["decision"], obj["reason"], obj.get("stop_price")
    if decision not in DECISIONS:
        raise _Bad("bad_decision", f"'{decision[:40]}' is not one of {', '.join(DECISIONS)}")
    if not reason.strip():
        raise _Bad("bad_format", "the reason is empty")
    if len(reason) > max_reason:
        raise _Bad("bad_format", f"the reason is longer than {max_reason} characters")
    if decision != UPDATE and price is not None:
        raise _Bad("contradiction", f"{decision} must not come with a stop price")
    if decision == UPDATE:
        if price is None:
            raise _Bad("contradiction", f"{UPDATE} without a stop price")
        if isinstance(price, bool) or not isinstance(price, Decimal):
            raise _Bad("bad_price", "the stop price is not a number")
        if not price.is_finite() or price <= 0 or price > MAX_PRICE:
            raise _Bad("bad_price", "the stop price is not a positive, finite number a market could have")
    return decision, price, reason.strip()


def check(text, *, trigger: str, direction: int, sent_at: float, now: float, trade_open: bool, stop_at_request, stop_now, price_now,
          hours_held: float, tick, min_hold_hours: float, max_age: float, min_gap: float, max_reason: int, elapsed: float | None = None) -> dict:
    """Judge one answer.

    trigger / sent_at / stop_at_request   what was asked: the trigger id, when (seconds), and the confirmed stop at that moment
    now / trade_open / stop_now / price_now / hours_held   the trade as it is at this moment. stop_now is the stop CONFIRMED on Binance
                                          (None = no confirmed stop); price_now is the current Binance DEMO price (None = not known)
    tick                                  the exchange's price step for this coin (Decimal; None = not known)
    elapsed                               seconds since the question was sent by the STOPWATCH (time.monotonic), or None. The wall clock
                                          can be set back or forward while the bot runs; the older of the two ages is the one that counts

    Returns dict(accepted, code, why, decision, stop_price, reason). On a rejection `decision` and `stop_price` still show what was
    asked for (when it could be read), but `accepted` is False and nothing may be done with them.
    """
    out = dict(accepted=False, code="", why="", decision=None, stop_price=None, reason="")
    try:
        obj = parse(text)
        decision, price, reason = _fields(obj, max_reason)
        out.update(decision=decision, stop_price=None if price is None else float(price), reason=reason)
        if obj["trigger"] != trigger:
            raise _Bad("old_answer", "the answer is for another trigger")
        age = now - sent_at
        if elapsed is not None:
            age = max(age, float(elapsed)) if math.isfinite(age) and age >= 0 and float(elapsed) >= 0 else float("nan")
        if not math.isfinite(age) or age < 0 or age > max_age:
            raise _Bad("old_answer", f"the answer is {age:.0f} seconds old; the limit is {max_age:g}")
        if not trade_open:
            raise _Bad("old_answer", "the trade is no longer open")
        if stop_at_request != stop_now:
            raise _Bad("old_answer", "the confirmed stop changed after the question was asked")
        if decision == EXIT and not hours_held >= min_hold_hours:
            raise _Bad("exit_too_early", f"an exit by judgement is allowed after {min_hold_hours:g} hours; the trade is {hours_held:.2f} hours old")
        if decision == UPDATE:
            if stop_now is None:
                raise _Bad("no_confirmed_stop", "there is no confirmed stop on Binance to compare with")
            if price_now is None or not price_now > 0:
                raise _Bad("no_price", "there is no current demo price to compare with")
            if tick is None or not Decimal(tick) > 0:
                raise _Bad("grid_unknown", "the exchange's price step for this coin is not known")
            if price % Decimal(str(tick)) != 0:
                raise _Bad("off_grid", f"{price} is not a multiple of the price step {tick}; it is not rounded")
            new = float(price)
            if not direction * (new - float(stop_now)) > 0:
                raise _Bad("stop_not_better", f"the stop may only move in the trade's favour: {new:g} is not better than the confirmed {float(stop_now):g}")
            gap = direction * (float(price_now) - new) / float(price_now)
            if not gap >= min_gap:
                raise _Bad("stop_too_close", f"the stop would be {gap * 100:.3f}% from the current price; at least {min_gap * 100:g}% is required")
        out["accepted"] = True
    except _Bad as e:
        out.update(accepted=False, code=e.code, why=e.why)
    except Exception as e:  # noqa: BLE001   (an answer the checks themselves cannot digest is not a good answer)
        out.update(accepted=False, code="check_error", why=f"the answer could not be checked ({type(e).__name__})")
    return out
