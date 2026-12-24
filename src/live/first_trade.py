"""The first real DEMO trade: ONE minimum-size BTC long with stop-loss and take-profit, then closed again.

It uses exactly the same executor code as the strategies (entry -> SL/TP from the real fill -> cancel + exit), outside the Book, so
the whole order path can be checked with a tiny position before any strategy is allowed to trade. Run by
scripts/first_test_trade.py only, and only with --yes-place-demo-order.
"""
from __future__ import annotations

import math
from decimal import Decimal

import pandas as pd

from .executor import DemoExecutor, load_arm

SYMBOL, COIN = "BTCUSDT", "BTC"
SL_PCT, TP_PCT = 0.015, 0.03          # test stop 1.5% below, target 3% above the entry price
DEFAULT_HOLD_SECONDS = 300.0           # a few minutes, so the orders can be inspected on Binance
MAX_HOLD_SECONDS = 600.0               # hard cap: never hold the test position longer than 10 minutes


def plan(ex: DemoExecutor, price: float) -> dict:
    arm = load_arm(ex.state_dir)
    if arm is None or SYMBOL not in arm.symbols:
        raise RuntimeError("not armed for BTCUSDT")
    r = ex.rules[SYMBOL]
    target = max(float(r.min_notional) * 1.2, 60.0)
    want = (Decimal(repr(target / price)) / r.step).to_integral_value(rounding="ROUND_CEILING") * r.step
    # The executor re-derives the quantity from the notional we hand it (qty_down(notional / price)). Round that notional UP to the cent and
    # check with the executor's own function, so the quantity shown here is exactly the quantity that will be sent (never one step less).
    notional = math.ceil(float(want) * price * 100) / 100
    for _ in range(200):
        qty = r.qty_down(notional / price)
        if qty >= want:
            break
        notional = round(notional + 0.01, 2)
    if qty != want:
        raise RuntimeError(f"cannot size the test order exactly (wanted {want}, the executor would send {qty})")
    if notional > arm.max_order_notional:
        raise RuntimeError(f"test notional {notional:.2f} is above the armed per-order cap {arm.max_order_notional:.2f}")
    return dict(qty=str(qty), notional=round(notional, 2), price=price, sl=round(price * (1 - SL_PCT), 1), tp=round(price * (1 + TP_PCT), 1))


def verify_on_exchange(ex: DemoExecutor, leg: dict, sleep, tries: int = 5, wait: float = 2.0) -> dict:
    """Ask Binance Demo (read-only GETs) whether the long position exists and BOTH protective orders are active. The demo can take a
    moment to show new orders, so look a few times; anything still unconfirmed afterwards counts as NOT confirmed."""
    out = dict(ok=False, position_qty=0.0, sl=dict(status="unknown", algo_id=None), tp=dict(status="unknown", algo_id=None),
               sl_active=False, tp_active=False, problems=[])
    for attempt in range(tries):
        if attempt:
            sleep(wait)
        out["problems"] = []
        try:
            rows = ex.client._signed("futures", "/fapi/v3/positionRisk")
            out["position_qty"] = sum(float(r["positionAmt"]) for r in rows if r.get("symbol") == SYMBOL and r.get("positionSide") == "LONG")
        except Exception as e:  # noqa: BLE001
            out["position_qty"] = 0.0
            out["problems"].append(f"position read failed ({type(e).__name__})")
        if abs(out["position_qty"] - float(leg["qty"])) > 1e-9:
            out["problems"].append(f"position on exchange {out['position_qty']} != filled {leg['qty']}")
        for which, k in (("S", "sl"), ("T", "tp")):
            st, body = ex._algo_state(leg, which)
            out[k] = dict(status=str(body.get("algoStatus") or body.get("status") or st).upper(), algo_id=body.get("algoId"),
                          client_id=leg["ids"][which], trigger=body.get("triggerPrice"))
            out[k + "_active"] = st == "open"
            if st != "open":
                out["problems"].append(f"{'stop-loss' if which == 'S' else 'take-profit'} not active on exchange (state {st})")
        if not out["problems"]:
            out["ok"] = True
            break
    return out


def final_status(ex: DemoExecutor) -> dict:
    """Read-only look at what is left on the exchange after the test."""
    rows = ex.client._signed("futures", "/fapi/v3/positionRisk")
    return dict(open_positions=[(r["symbol"], r.get("positionSide"), r["positionAmt"]) for r in rows if float(r["positionAmt"]) != 0],
                open_orders=len(ex.client._signed("futures", "/fapi/v1/openOrders")),
                conditional_orders=len(ex.client._signed("futures", "/fapi/v1/openAlgoOrders")))


def run(ex: DemoExecutor, price: float, now: pd.Timestamp, hold_seconds: float = DEFAULT_HOLD_SECONDS, sleep=None, say=print) -> dict:
    import time

    sleep = sleep or time.sleep
    pl = plan(ex, price)
    p = dict(key="0:BTC", sid=0, name="First test trade", coin=COIN, dir=1, side="long", entry_price=price, notional=pl["notional"],
             sl=pl["sl"], tp=pl["tp"], carry=False, manual=True, entry_time=now.isoformat(),
             entry_key=f"0:{COIN}:1:{now.floor('1h').isoformat()}")
    out = dict(plan=pl)
    say(f"1. entry: BUY LONG {pl['qty']} BTCUSDT (~{pl['notional']} USDT) with stop {pl['sl']} / target {pl['tp']} from the real fill")
    try:
        opened = ex.open_leg(p, now)
    except Exception as e:  # noqa: BLE001   (open_leg closes by itself; this is the belt-and-braces for anything it did not expect)
        say(f"   unexpected error during entry ({type(e).__name__}): emergency close")
        leg = ex.legs.get("0:BTC")
        if leg is not None:
            ex._emergency_close(leg, pd.Timestamp.now(tz="UTC"), f"{type(e).__name__} during the test entry")
        out.update(opened=False, aborted=True, closed="0:BTC" not in ex.legs, trade=ex.trades[-1] if ex.trades else None)
        return out
    leg = ex.legs.get("0:BTC")
    out["opened"] = bool(opened and leg and leg["state"] == "OPEN")
    if not out["opened"]:
        # open_leg already did the emergency close + flat check + halt when the entry had filled; say what happened
        out.update(aborted=True, closed="0:BTC" not in ex.legs, trade=ex.trades[-1] if ex.trades else None)
        say("   entry did NOT complete safely:", (leg or {}).get("state", "no leg left (closed or never placed)"),
            "| halted:", bool(ex.safety and ex.safety.halted()))
        return out
    say(f"   filled {leg['qty']} at {leg['entry_price']}; stop {leg['sl_price']} ({leg['protect']['S']}), target {leg['tp_price']} ({leg['protect']['T']})")
    hold = min(max(float(hold_seconds), 0.0), MAX_HOLD_SECONDS)
    try:                                                    # whatever happens (failed check, Ctrl+C, error), the test position is closed
        out["verify"] = verify_on_exchange(ex, leg, sleep)
        out["stop_visible_on_exchange"] = out["verify"]["sl_active"]
        if not out["verify"]["ok"]:                         # position or either protective order not confirmed: no hold, emergency close + halt
            say("   NOT CONFIRMED on Binance Demo:", out["verify"]["problems"], "-> emergency close and halt, no hold")
            ex._abort_leg(leg, pd.Timestamp.now(tz="UTC"), "test trade: position/SL/TP not confirmed on exchange (" + "; ".join(out["verify"]["problems"]) + ")")
            out["aborted"] = True
        else:
            v = out["verify"]
            say(f"   CONFIRMED on Binance Demo: position {v['position_qty']} BTC LONG; stop {v['sl']['status']} (algoId {v['sl']['algo_id']}), "
                f"target {v['tp']['status']} (algoId {v['tp']['algo_id']})")
            say(f"   holding for {hold:.0f}s so the stop and target can be inspected on Binance (hard cap {MAX_HOLD_SECONDS:.0f}s)")
            waited = 0.0
            while waited < hold:
                step = min(10.0, hold - waited)
                sleep(step)
                waited += step
                if int(waited) % 60 == 0 and waited < hold:
                    say(f"   ... {hold - waited:.0f}s left")
    finally:
        if "0:BTC" in ex.legs:
            say("2. closing: cancel stop and target, then market exit")
            ex.close_leg(dict(key="0:BTC", reason="test"), pd.Timestamp.now(tz="UTC"))
    out["closed"] = "0:BTC" not in ex.legs
    out["trade"] = ex.trades[-1] if ex.trades else None
    if out["trade"]:
        t = out["trade"]
        say(f"   closed at {t['exit_price']}: gross {t['gross_pnl']}, fees {t['fees']}, net {t['net_pnl']} ({t['pnl_source']}); entry slippage {t['entry_slippage_usd']} USDT")
    return out
