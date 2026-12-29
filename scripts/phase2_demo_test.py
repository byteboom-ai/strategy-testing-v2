"""Phase 2 test on Binance DEMO: two trades (A, B) share one BTCUSDT long position. NEVER run without approval of the exact plan.

Own folder state_v2/demo_exec_p2_test/, own safety guard, strategy ids 96 (A) and 97 (B). Hard limits for the whole test, counted on disk:
2 entries, 2 market exits, 6 stop orders, and never more than 0.005 BTC (the arm caps).

    python scripts/phase2_demo_test.py prepare       first-start check (account must be empty) + arm BTCUSDT with the test caps
    python scripts/phase2_demo_test.py open          A 0.003 + stop 2% under its fill, B 0.002 + stop 3% under its fill
    python scripts/phase2_demo_test.py status        read-only: our records next to what Binance shows
    python scripts/phase2_demo_test.py restart       a fresh executor from the files, every write blocked: it must want to send nothing
    python scripts/phase2_demo_test.py replace       A's stop to 1% under its fill (cancel first, then the new one)
    python scripts/phase2_demo_test.py fire          A's stop to 0.15% under the market, then wait (30 min at most) until it fires
    python scripts/phase2_demo_test.py lostanswer    B's exit; its answer is thrown away on purpose and found again by lookup only
    python scripts/phase2_demo_test.py cleanup       close what is left of A and B, cancel their stops, check flat, disarm

All commands except status / restart need V2_EXECUTION_MODE=demo in front.
"""
import dataclasses
import json
import sys
import time
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import ExecConfig  # noqa: E402
from src.live import restart_drill as rd  # noqa: E402
from src.live.demo import DemoClient, _exchange_state  # noqa: E402
from src.live.execution import SymbolRules  # noqa: E402
from src.live.executor import ArmState, DemoExecutor, disarm, load_arm, write_arm  # noqa: E402
from src.live.instance import StartupCheck, initialized  # noqa: E402
from src.live.orders import ALGO, ORDER, TRADES, ExecutionDisabled, OrderClient  # noqa: E402
from src.live.safety import SafetyGuard  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402

FOLDER, SYMBOL, SIDE = "demo_exec_p2_test", "BTCUSDT", ("BTCUSDT", "LONG")
A, B = "96:BTC", "97:BTC"
TRADES_PLAN = ((A, 96, "P2 test A", Decimal("0.003"), 0.02), (B, 97, "P2 test B", Decimal("0.002"), 0.03))
LIMITS = dict(entry=2, exit=2, stop=6)
MAX_ORDER, MAX_TOTAL = 160.0, 260.0


def now():
    return pd.Timestamp.now(tz="UTC")


def show(title, obj):
    print(f"--- {title}\n{json.dumps(obj, indent=1, default=str)}", flush=True)


class LoseOneAnswer(httpx.BaseTransport):
    """Sends everything to Binance for real. The answer to ONE market order is thrown away (the bot sees a timeout)."""

    def __init__(self):
        self.inner, self.lost = httpx.HTTPTransport(), []

    def handle_request(self, request):
        resp = self.inner.handle_request(request)
        if request.method == "POST" and request.url.path == ORDER and not self.lost:
            resp.read()
            self.lost.append(resp.status_code)
            resp.close()
            raise httpx.ReadTimeout("answer thrown away by the test", request=request)
        return resp


def build(s, rules, blocked=False, transport=None):
    folder = Path(s.state_dir) / FOLDER
    (folder / "safety").mkdir(parents=True, exist_ok=True)
    guard, tape, counts = SafetyGuard(folder / "safety", loss_limit=s.loss_limit), [], folder / "limits.json"

    def factory(gate):
        def wrapped(kind, params):
            tape.append((kind, params.get("newClientOrderId") or params.get("clientAlgoId"), params.get("quantity"), params.get("triggerPrice")))
            if blocked:
                raise ExecutionDisabled("phase 2 test: this step is write-protected")
            c = json.loads(counts.read_text()) if counts.exists() else {}
            if kind in LIMITS and c.get(kind, 0) >= LIMITS[kind]:
                raise ExecutionDisabled(f"phase 2 test: the approved number of {kind} orders is used up")
            gate(kind, params)
            c[kind] = c.get(kind, 0) + 1
            counts.write_text(json.dumps(c))
        return OrderClient(s, wrapped, transport=transport)

    return DemoExecutor(folder, ExecConfig(), rules, factory, s.state_dir, guard), guard, tape


def mark(cl):
    return float(cl.public("futures", "/fapi/v1/premiumIndex", {"symbol": SYMBOL})["markPrice"])


def algo_raw(ex, cid):
    try:
        return ex.client.request("GET", ALGO, {"clientAlgoId": cid})
    except Exception as e:  # noqa: BLE001
        return dict(error=str(e)[:160])


def picture(ex, title="our records next to Binance"):
    v = rd.exchange_view(ex)
    pos = v["state"]["positions"].get(SIDE, 0.0)
    stops = {a["clientAlgoId"]: (a.get("quantity"), a.get("triggerPrice"), a.get("algoStatus")) for a in v["algo"]}
    legs = {k: dict(state=g["state"], open_qty=str(ex._leg_qty(g)), entry=g.get("entry_price"), stop=g.get("sl_price"), stop_id=g["ids"]["S"],
                    protect=g["protect"], replacing=g.get("replacing"), alert=g.get("alert")) for k, g in ex.legs.items()}
    total = sum(float(q) for q, _, _ in stops.values())
    show(title, dict(binance_position=pos, binance_stops=stops, stops_total=round(total, 8), stops_not_more_than_position=total <= pos + 1e-9,
                     our_trades=legs, other_positions=[p for p in v["positions"] if (p[0], p[1]) != SIDE], open_orders=len(v["open_orders"])))
    return v


def main(argv) -> int:
    cmd = argv[0] if argv else ""
    if cmd not in ("prepare", "open", "status", "restart", "replace", "fire", "lostanswer", "cleanup"):
        print(__doc__)
        return 2
    s = LiveSettings.from_env()
    read_only = cmd in ("status", "restart")
    if s.execution_mode != "demo":
        if not read_only:
            print("Put V2_EXECUTION_MODE=demo in front of this command.")
            return 1
        s = dataclasses.replace(s, execution_mode="demo")            # the executor object needs it; every write is blocked below
    cl = DemoClient(s)
    if cmd == "prepare":
        bal = cl.futures()
        r = StartupCheck(s.state_dir).check(dict(_exchange_state(cl), ok=True, account=cl.account))
        print("first-start check:", r.status, "-", r.text)
        if r.status != "ok":
            return 1
        equity = next((b["wallet"] for b in bal["balances"] if b["asset"] == "USDT"), 0.0)
        write_arm(s.state_dir, ArmState(symbols=[SYMBOL], max_order_notional=MAX_ORDER, max_total_notional=MAX_TOTAL, baseline_equity=round(equity, 2),
                                        capital_per_strategy=100.0, armed_at=now().isoformat()))
        print("armed:", load_arm(s.state_dir))
        return 0
    if not initialized(s.state_dir) or (load_arm(s.state_dir) is None and cmd not in ("status",)):
        print("Run `prepare` first.")
        return 1
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    lose = LoseOneAnswer() if cmd == "lostanswer" else None
    ex, guard, tape = build(s, rules, blocked=read_only, transport=lose)
    r = rules[SYMBOL]

    if cmd == "status":
        picture(ex)
        show("halt of the test's own guard", guard.halted() or "none")
        return 0

    if cmd == "open":
        v = rd.exchange_view(ex)
        if v["positions"] or v["algo"] or v["open_orders"] or ex.legs:
            print("STOP: the account or the test folder is not empty:", v["positions"], len(v["algo"]), len(v["open_orders"]), list(ex.legs))
            return 1
        for key, sid, name, qty, pct in TRADES_PLAN:
            t, px = now(), mark(cl)
            notional = float(qty) * px * 1.0001
            p = dict(key=key, sid=sid, name=name, coin="BTC", dir=1, side="long", entry_price=px, notional=notional, sl=round(px * (1 - pct), 1),
                     carry=False, manual=True, entry_time=t.isoformat(), entry_key=f"{sid}:BTC:1:{t.floor('1h').isoformat()}")
            try:
                ok = ex.open_leg(p, t)
            except BaseException as e:  # noqa: BLE001
                leg = ex.legs.get(key)
                if leg is not None:
                    ex._emergency_close(leg, now(), f"{type(e).__name__} during the test entry")
                raise
            leg = ex.legs.get(key)
            if not ok or leg is None or leg["state"] != "OPEN":
                show(f"{key}: NOT opened", [x for x in ex.journal.records if x.get("position_key") == key])
                picture(ex)
                return 1
            e = ex.journal.get(leg["ids"]["E"])
            show(f"{key}: entry", dict(decided_at=t.isoformat(), mark_at_decision=px, request=e["request"], binance_answer=e.get("response"), fill=e.get("fill"),
                                       fill_time=leg.get("fill_time"), trades=ex.client.request("GET", TRADES, {"symbol": SYMBOL, "orderId": leg["entry_order_id"]})))
            show(f"{key}: stop-loss", dict(request=ex.journal.get(leg["ids"]["S"])["request"], on_binance=algo_raw(ex, leg["ids"]["S"])))
        picture(ex)
        return 0

    if cmd == "restart":
        before = json.dumps(ex.legs, sort_keys=True, default=str)
        t = now()
        ex.resolve_unfinished_orders(t)
        rec = ex.reconcile_and_repair(rd.exchange_view(ex)["state"], t)
        ex.retry_pending(t)
        show("restart with every write blocked", dict(orders_it_wanted_to_send=tape, findings=[(f.kind, f.text) for f in rec.findings],
                                                      records_unchanged=json.dumps(ex.legs, sort_keys=True, default=str) == before,
                                                      trades_found=sorted(ex.legs), halt=guard.halted() or "none"))
        picture(ex)
        return 0

    if cmd == "replace":
        leg = ex.legs[A]
        old_id, px = leg["ids"]["S"], mark(cl)
        new = float(r.price_round(leg["entry_price"] * 0.99))
        t0 = time.time()
        out = ex.replace_stop(A, new, now(), px)
        show("replacement of A's stop", dict(result=out, asked_for=new, mark=px, whole_call_seconds=round(time.time() - t0, 3), orders_sent=tape,
                                             move=(ex.legs.get(A) or {}).get("stop_moves"), old_stop_on_binance=algo_raw(ex, old_id),
                                             new_stop_on_binance=algo_raw(ex, ex.legs[A]["ids"]["S"]) if A in ex.legs else None,
                                             cancel_record=ex.journal.get(f"CANCEL-{old_id}"), halt=guard.halted() or "none"))
        picture(ex)
        return 0 if out == "replaced" else 1

    if cmd == "fire":
        start, moved_again = time.time(), False
        px = mark(cl)
        new = float(r.price_round(px * (1 - 0.0015)))
        out = ex.replace_stop(A, new, now(), px)
        show("A's stop moved next to the market", dict(result=out, new=new, mark=px, orders_sent=list(tape), move=(ex.legs.get(A) or {}).get("stop_moves")))
        if out != "replaced":
            picture(ex)
            return 1
        cid, body, n = ex.legs[A]["ids"]["S"], {}, 0
        while time.time() - start < 30 * 60:
            time.sleep(5)
            n += 1
            body = algo_raw(ex, cid)
            st = str(body.get("algoStatus") or body.get("error"))
            if st != "NEW":
                print("A's stop is no longer NEW:", st, flush=True)
                break
            if n % 12 == 0:
                px = mark(cl)
                print(f"waiting {int(time.time() - start)}s  mark {px:.1f}  stop {body.get('triggerPrice')}  distance {100 * (px / float(body['triggerPrice']) - 1):.3f}%", flush=True)
                if not moved_again and time.time() - start > 15 * 60 and px * (1 - 0.0015) > float(body["triggerPrice"]) + 1:
                    moved_again = True
                    out = ex.replace_stop(A, float(r.price_round(px * (1 - 0.0015))), now(), px)
                    print("moved once more:", out, flush=True)
                    if out != "replaced":
                        break
                    cid = ex.legs[A]["ids"]["S"]
        else:
            print("NOT FIRED within 30 minutes; the stop stays where it is.")
            picture(ex)
            return 1
        show("the fired stop, first look", body)
        for i in range(6):                                           # the bot's own comparison with the account, as in a normal cycle
            time.sleep(3)
            t = now()
            rec = ex.reconcile_and_repair(rd.exchange_view(ex)["state"], t)
            ex.retry_pending(t)
            if A not in ex.legs:
                break
            print("cycle", i + 1, "A still open:", ex.legs[A]["state"], [(f.kind, f.text) for f in rec.findings], flush=True)
        body = algo_raw(ex, cid)
        oid = body.get("actualOrderId")
        order = trades = None
        if oid:
            try:
                order = ex.client.request("GET", ORDER, {"symbol": SYMBOL, "orderId": oid})
                trades = ex.client.request("GET", TRADES, {"symbol": SYMBOL, "orderId": oid})
            except Exception as e:  # noqa: BLE001
                order = dict(error=str(e)[:160])
        show("the fired stop on Binance", dict(algo=body, the_order_it_made=order, its_trades=trades))
        show("what the bot recorded", dict(orders_sent=tape, trade=[x for x in ex.trades if x["key"] == A], halt=guard.halted() or "none"))
        picture(ex, "after A's stop: is B untouched?")
        return 0

    if cmd == "lostanswer":
        px = mark(cl)
        ex.close_leg(dict(key=B, reason="signal", exit_price=px), now())
        xs = [x for x in ex.journal.records if x.get("position_key") == B and x["kind"] in ("exit", "cancel_protective")]
        show("B's exit with its answer thrown away", dict(answers_thrown_away=lose.lost, orders_sent=tape, journal=xs,
                                                          trade=[x for x in ex.trades if x["key"] == B], halt=guard.halted() or "none"))
        picture(ex)
        return 0

    if cmd == "cleanup":
        for key in list(ex.legs):
            if ex.legs[key]["state"] in ("OPEN", "CLOSING"):
                ex.close_leg(dict(key=key, reason="time", exit_price=mark(cl)), now())
        v = rd.exchange_view(ex)
        ours = {x["client_id"] for x in ex.journal.records}
        for a in v["algo"]:
            if a.get("clientAlgoId") in ours and not ex.legs:
                print("cancelling leftover stop of the test:", a["clientAlgoId"], ex.client.request("DELETE", ALGO, {"symbol": SYMBOL, "clientAlgoId": a["clientAlgoId"]}).get("algoStatus"))
        time.sleep(2)
        v = picture(ex, "after cleanup")
        show("summary", dict(orders_sent_now=tape, limits_used=json.loads((Path(s.state_dir) / FOLDER / "limits.json").read_text()),
                             trades=[{k: t.get(k) for k in ("key", "qty", "entry_price", "exit_price", "reason", "closed_by", "gross_pnl", "fees", "funding", "net_pnl", "pnl_source")}
                                     for t in ex.trades], wallet=cl.futures()["balances"], halt=guard.halted() or "none"))
        flat = not v["positions"] and not v["algo"] and not v["open_orders"] and not ex.legs
        print("FLAT, no orders left:", flat, "| disarmed:", disarm(s.state_dir) if flat else "no (not flat)")
        return 0 if flat else 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
