"""Phase 5: the advisor works on a side worker and can never hold up, or reach into, monitoring, the emergency stop or the stops.

Checked: a worker that never answers costs the loop nothing and is abandoned at the deadline; abandoned workers cannot pile up; a late
answer is never used; in the real monitor loop (real executor, fake exchange) safety, reconciliation and stop handling run every cycle
whatever the advisor does; and the only thing Phase 5 ever sends is one read-only GET.

PYTHON CANNOT KILL A THREAD. These tests therefore never claim a stuck worker is stopped: they prove it is harmless and bounded.
"""
import ast
import json
import threading
import time
from decimal import Decimal

import pytest

from src.live import advisor as ad
from src.live import stop_check as sc
from src.live import tracking as tk
from src.live.settings import AIConfig
from tests.p3_helpers import MIN, SEC, T1, TID, px, trade
from tests.p5_helpers import TRG, UPDATE, Hang, lines, look, setup5
from tests.test_live_orders import ALGO, ORDER
from tests.test_p3_isolation import SRC, World
from tests.test_p4_decisions import Scripted

ROOT = SRC.parents[1]


def workers():
    return [t for t in threading.enumerate() if t.name.startswith("advisor-") and t.is_alive()]


@pytest.fixture(autouse=True)
def no_worker_is_left_behind():
    """Every hanging advisor of a test is released at its end, so one test cannot disturb the next."""
    made = []
    real = Hang.__init__

    def init(self, *a, **k):
        real(self, *a, **k)
        made.append(self)
    Hang.__init__ = init
    yield
    Hang.__init__ = real
    for h in made:
        h.go.set()
    for t in workers():
        t.join(5)


def trades(n):
    return [trade(sl=97.0, tid=f"E-{i}-BTC-L-26122210-V2", key=f"{i}:BTC") for i in range(1, n + 1)]


# ====================================================================== a worker that never answers
def test_a_worker_that_never_answers_does_not_slow_the_loop_and_is_abandoned_at_the_deadline(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20, reserve_per_call_usd=0.1)
    t0 = time.monotonic()
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    for i in range(1, 30):                                                    # 29 more cycles while it hangs
        e.clock.t += 0.5
        st = look(e, T1 + i * SEC, 101.2 + i * 0.01)
    assert time.monotonic() - t0 < 3.0                                        # 30 cycles in well under a tenth of a second each
    assert st["best_observed"] == pytest.approx(101.49) and lines(tmp_path) == [] and len(hang.asked) == 1      # tracking went on; one question, not 30
    assert e.m.view()["ai"]["waiting_for_answers"] == 1 and e.m.view()["ai"]["stuck_workers"] == 0
    e.clock.t = 1000.0 + 20.0
    look(e, T1 + 40 * SEC, 101.2)
    assert lines(tmp_path) == []                                              # exactly at the limit it may still answer
    e.clock.t += 0.1
    look(e, T1 + 41 * SEC, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "timeout" and "abandoned" in r["why"] and r["charged"] == 0.1 and r["stop_kept"] == 97.0
    assert r["actionable"] is False and r["executed"] is False and e.layer.flights == {}
    assert e.m.view()["ai"]["stuck_workers"] == 1 and len(workers()) == 1     # it is still alive: Python cannot kill it. It is only counted


def test_the_answer_of_an_abandoned_worker_is_never_used(tmp_path):
    hang = Hang(UPDATE)                                                       # a perfectly good answer, far too late
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    e.clock.t += 21
    look(e, T1 + 21 * SEC, 101.2)
    before = (tmp_path / "state" / tk.DECISION_FILE).read_bytes()
    hang.go.set()
    for t in workers():
        t.join(5)
    assert workers() == []
    for i in range(3):
        look(e, T1 + (30 + i) * SEC, 101.2)
    assert (tmp_path / "state" / tk.DECISION_FILE).read_bytes() == before      # (its own stop read, a GET on its own thread, leads nowhere)
    (r,) = lines(tmp_path)
    assert r["code"] == "timeout" and r["decision"] is None and not r["actionable"] and e.m.view()["ai"]["stuck_workers"] == 0
    hold = Scripted(dict(decision="HOLD"))
    e.layer.advisor = hold                                                    # the one retry asks afresh; it does not dig out the old answer
    look(e, T1 + 16 * MIN, 101.2)
    assert [(x["attempt"], x["decision"]) for x in lines(tmp_path)] == [(1, None), (2, "HOLD")] and len(hold.asked) == 1


def test_an_answer_that_was_ready_in_time_but_is_collected_late_is_accepted_without_a_mark(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20, max_answer_age_seconds=60)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    e.clock.t += 3                                                            # it answers after 3 seconds ...
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    e.clock.t += 40                                                           # ... and the loop comes back 40 seconds later
    look(e, T1 + 43 * SEC, 101.2)
    (r,) = lines(tmp_path)                                                    # Phase 6: the stop was read by the side worker when the answer came,
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "stop_read_old"      # 40 s ago: too old to act on
    assert r["valid_until_wall"] is None and not e.layer.mark_alive(r)


def test_an_answer_collected_after_the_age_limit_is_old(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20, max_answer_age_seconds=60)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    e.clock.t += 3
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    e.clock.t += 61
    look(e, T1 + 64 * SEC, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "old_answer" and not r["actionable"] and r["stop_seen"] is None


def test_stuck_workers_cannot_pile_up(tmp_path):
    hang = Hang()
    ts = trades(6)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20, max_stuck_workers=2, max_in_flight=1, pause_after_failures=20)
    base = len(workers())
    for i in range(40):                                                       # six trades with questions owed, 40 cycles, the advisor never answers
        e.m.step(T1 + i * 30 * SEC, ts, px(101.2), True, None)
        e.clock.t += 30                                                       # every cycle is past the deadline of the one before
        assert len(workers()) - base <= 2 + 1                                 # never more than the two abandoned ones and one that is out
    assert len(hang.asked) == 2 and e.m.view()["ai"]["stuck_workers"] == 2    # after two abandoned workers NOTHING more was sent
    assert "have still not come back" in e.layer.deferred and len(workers()) - base == 2
    rs = lines(tmp_path)
    assert [r["code"] for r in rs] == ["timeout", "timeout"] and len(lines(tmp_path, "ask")) == 2          # and nothing was recorded for the held-back ones
    owed = sum(len(st["to_decide"]) for st in e.m.store.trades.values())
    assert owed == 6                                                          # nothing was dropped: four first attempts and two retries are still owed
    hang.go.set()                                                             # the stuck calls return at last
    for t in workers():
        t.join(5)
    e.layer.advisor = good = Scripted(*[dict(decision="HOLD")] * 6)
    for i in range(40, 60):
        e.m.step(T1 + i * 30 * SEC, ts, px(101.2), True, None)
    assert e.m.view()["ai"]["stuck_workers"] == 0 and len(good.asked) == 6 and sum(len(st["to_decide"]) for st in e.m.store.trades.values()) == 0


def test_one_question_per_trade_and_a_cap_on_how_many_are_out_at_once(tmp_path):
    hang = Hang()
    ts = trades(5)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, max_in_flight=3)
    for i in range(5):
        e.m.step(T1 + i * 20 * SEC, ts, px(101.2 + i), True, None)            # more milestones arrive while the first questions are out
    assert len(hang.asked) == 3 and len(e.layer.flights) == 3 and len({f.trade["id"] for f in e.layer.flights.values()}) == 3
    assert "busy" in e.layer.deferred and len(lines(tmp_path, "ask")) == 3 and lines(tmp_path) == []
    assert e.layer.evaluate(trigger="other:T9", attempt=1, trade=ts[0], reasons=[], picture={}, now=T1, stop=97.0, price=101.2, hours_held=1.0) is None
    assert len(hang.asked) == 3                                               # a second question about a trade that already has one out: held back


def test_the_worker_gets_a_copy_and_holds_nothing_of_the_bot(tmp_path):
    got = {}

    class Meddler(Scripted):
        def ask(self, request):
            got["names"] = sorted(request)
            got["thread"] = threading.current_thread().name
            request["picture"]["position"]["stop"] = 1.0                     # it scribbles all over what it was given
            request["reasons"].clear()
            request["stop"] = 1.0
            return super().ask(request)
    e = setup5(tmp_path, Meddler(UPDATE))
    st = look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert got["thread"].startswith("advisor-") and threading.current_thread().name != got["thread"]
    assert [x["type"] for x in e.m.store.logged[TRG]["reasons"]] == ["milestone"]                 # the bot's own records were out of its reach
    assert got["names"] == ["answer_format", "attempt", "breakeven", "estimate", "history", "hold", "min_hold_hours", "picture", "reasons", "rules", "sent_at",
                            "stop", "tick", "trade", "trigger"]
    assert r["outcome"] == "accepted" and r["stop_kept"] == 97.0 and r["trigger_reasons"] == ["milestone"] and e.trade["sl"] == 97.0
    assert "moved the stop from 97" in r["would_do"].replace("would move", "moved") and st["milestones"]["M1"]["state"] == "logged"
    src = ast.parse((SRC / "advisor.py").read_text(encoding="utf-8"))
    work = next(n for n in src.body if isinstance(n, ast.FunctionDef) and n.name == "_work")
    assert [a.arg for a in work.args.args] == ["advisor", "request", "box", "done", "timer", "t0", "verify"]     # ALL a worker is ever handed
    assert "reader.read()" in (SRC / "advisor.py").read_text(encoding="utf-8").split("def _verify")[1].split("def mark_alive")[0]      # verify = a read-only look
    names = {n.id for n in ast.walk(work) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(work) if isinstance(n, ast.Attribute)}
    assert not names & {"log", "reader", "safety", "legs", "store", "client", "flights", "self"}


@pytest.mark.parametrize("failure", [RuntimeError("down"), SystemExit(3), KeyboardInterrupt(), MemoryError(), TimeoutError("slow")])
def test_whatever_the_advisor_throws_stays_in_the_worker(tmp_path, failure):
    adv = Scripted(failure, UPDATE)
    e = setup5(tmp_path, adv)
    st = look(e, T1, 101.2)                                                   # did not raise here
    (r,) = lines(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == ("timeout" if isinstance(failure, TimeoutError) else "advisor_error") and r["stop_kept"] == 97.0
    assert st["to_decide"][0]["attempt"] == 2 and e.layer.error == "" and workers() == []


def test_when_no_worker_can_be_started_it_is_a_technical_failure_and_nothing_hangs(tmp_path, monkeypatch):
    e = setup5(tmp_path, Scripted(UPDATE))
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("can't start new thread")))
    st = look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "advisor_error" and "can't start" in r["why"] and e.layer.flights == {} and e.layer.stuck == []
    assert st["to_decide"][0]["attempt"] == 2 and e.layer.advisor.asked == []


def test_the_loop_waits_for_an_answer_no_longer_than_the_short_inline_wait(tmp_path):
    class Slow(Scripted):
        def ask(self, request):
            time.sleep(0.6)
            return super().ask(request)
    e = setup5(tmp_path, Slow(UPDATE), inline_wait_seconds=0.05)
    e.layer.timer = time.monotonic                                            # the real stopwatch for this one
    t0 = time.monotonic()
    look(e, T1, 101.2)
    assert time.monotonic() - t0 < 0.4 and lines(tmp_path) == []              # the loop was back long before the answer
    time.sleep(0.8)
    look(e, T1 + 20 * SEC, 101.2)
    assert lines(tmp_path)[0]["outcome"] == "accepted"
    for bad in (1.01, 5, -0.1, True):
        with pytest.raises(ValueError):
            AIConfig.from_config(dict(mode="mock", inline_wait_seconds=bad))  # it can never be set to a long wait


def test_a_trade_that_closes_while_its_question_is_out(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    e.m.step(T1 + 20 * SEC, [], px(101.2), True, None)                        # the trade is gone (its stop fired, say); the question is still out
    assert lines(tmp_path) == [] and TRG in e.layer.flights
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    e.m.step(T1 + 40 * SEC, [], px(101.2), True, None)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "old_answer" and r["actionable"] is False and r["stop_seen"] is None and e.layer.flights == {}
    hang2 = Hang()
    e2 = setup5(tmp_path / "b", hang2, inline_wait_seconds=0.0, timeout_seconds=20)       # ... and one that never answers after the trade closed
    look(e2, T1, 101.2)
    e2.clock.t += 21
    e2.m.step(T1 + 21 * SEC, [], px(101.2), True, None)
    assert lines(tmp_path / "b")[0]["code"] == "timeout" and e2.layer.flights == {}


# ====================================================================== in the real monitor loop, on the fake exchange
class FxClient:
    """The read-only demo client over the fake exchange: the open conditional orders, nothing else. Every call is remembered."""

    def __init__(self, fx):
        self.fx, self.calls = fx, []

    def _signed(self, venue, path, params=None):
        self.calls.append((venue, path))
        return [dict(a) for a in self.fx.algos.values() if a["algoStatus"] == "NEW"]


def world(tmp_path, advisor=None, **ai):
    w = World(tmp_path)
    cfg = AIConfig(mode="mock", **ai)
    w.reads = FxClient(w.fx)
    w.layer = ad.DecisionLayer(cfg, tmp_path / "state", advisor or ad.MockAdvisor(cfg), lambda coin: Decimal("0.1"), 4.0,
                               reader=sc.StopReader(w.reads), exit_fee_rate=0.0005,
                               safety=lambda: dict(halted=w.guard.halted() is not None, block=sc.safety_block(w.guard, lambda: w.m.last_reconcile)),
                               funding_state=lambda: dict(checked_until=w.now.timestamp() * 1000, error=None))
    w.manager.decider = w.layer
    from tests.test_live_orders import T0
    w.ex.legs["1:BTC"]["fill_time"] = T0.isoformat()
    w.cycle()
    return w


def decisions(tmp_path):
    return lines(tmp_path)


def stops(w):
    return {c: (a["quantity"], a["triggerPrice"]) for c, a in w.fx.algos.items() if a["algoStatus"] == "NEW"}


def test_an_actionable_decision_changes_nothing_on_the_exchange_or_in_the_records(tmp_path):
    w = world(tmp_path)
    sent, before, leg = w.writes(), stops(w), json.dumps(w.ex.legs, sort_keys=True, default=str)
    assert [p for _, p in sent] == [ORDER, ALGO]                              # the entry and its stop, from before
    for price in (45500.0, 45950.0, 46400.0):
        w.cycle(price=price, seconds=16 * 60)
    rs = decisions(tmp_path)
    assert [(r["decision"], r["outcome"], r["actionable"], r["executed"]) for r in rs] == [("UPDATE_STOP_LOSS", "accepted", True, False)] * 3
    assert all(r["stop_seen"]["id"] == w.ex.legs["1:BTC"]["ids"]["S"] and float(r["stop_seen"]["price"]) == 44260.0 for r in rs)
    assert all(r["stop_kept"] == 44260.0 and "not done" in r["would_do"] for r in rs) and len(w.reads.calls) == 3
    assert w.writes() == sent and stops(w) == before                          # not one request that changes anything; the stop is where it was
    assert json.loads(json.dumps(w.ex.legs, sort_keys=True, default=str))["1:BTC"]["sl_price"] == json.loads(leg)["1:BTC"]["sl_price"]
    assert not w.ex.legs["1:BTC"].get("replacing") and w.ex.legs["1:BTC"]["state"] == "OPEN" and not w.guard.halted()
    assert set(w.reads.calls) == {("futures", "/fapi/v1/openAlgoOrders")}


def test_the_exchange_shows_a_different_stop_than_the_records(tmp_path):
    w = world(tmp_path)
    sid = w.ex.legs["1:BTC"]["ids"]["S"]
    w.layer.safety = lambda: dict(halted=False, block="")                     # (reconciliation would notice too; here the stop check stands alone)
    real = w.reads._signed
    w.reads._signed = lambda *a: [dict(r, quantity="0.999") if r["clientAlgoId"] == sid else r for r in real(*a)]
    sent = w.writes()
    w.cycle(price=45500.0, seconds=16 * 60)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "stop_qty_differs" and w.writes() == sent


def test_the_stop_fired_on_the_exchange_just_before_the_answer_was_checked(tmp_path):
    hang = Hang(dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1))
    w = world(tmp_path, hang, inline_wait_seconds=0.0)
    w.cycle(price=45500.0)
    assert hang.started.wait(5)
    w.layer.safety = lambda: dict(halted=False, block="")
    w.manager.step = (lambda real: lambda now, trades, *a: real(now, trades, *a))(w.manager.step)
    stale = [dict(t) for t in __import__("src.live.triggers", fromlist=["x"]).trades_from_legs(w.ex.legs)]
    w.fx.trigger(w.ex.legs["1:BTC"]["ids"]["S"])                              # it fires on Binance; the bot's records have not caught up yet
    hang.go.set()
    w.layer.flights[next(iter(w.layer.flights))].done.wait(5)
    w.now += 20 * __import__("pandas").Timedelta(seconds=1)
    w.manager.step(w.now, stale, __import__("src.live.venue", fromlist=["x"]).VenuePrices("demo", {"BTC": 45500.0}), True, None)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "stop_not_on_exchange"       # the read saw the truth


def test_a_stuck_advisor_changes_nothing_about_safety_reconciliation_or_a_stop_loss(tmp_path):
    hang = Hang()
    w = world(tmp_path, hang, inline_wait_seconds=0.0, timeout_seconds=20)
    n = w.reconciled
    t0 = time.monotonic()
    for i in range(5):
        snap = w.cycle(price=45500.0 + i)
        assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"] and snap["error"] == "" and snap["manage"]["error"] == ""
    assert time.monotonic() - t0 < 5.0 and w.reconciled == n + 5 and hang.started.is_set() and decisions(tmp_path) == []
    assert snap["manage"]["ai"]["waiting_for_answers"] == 1
    sent = w.writes()
    w.fx.trigger(w.ex.legs["1:BTC"]["ids"]["S"])                              # the real stop-loss fires while the advisor is still silent
    w.cycle(price=44000.0)
    assert "1:BTC" not in w.ex.legs and w.ex.trades[-1]["reason"] == "sl" and w.ex.trades[-1]["closed_by"] == "exchange order"
    assert w.writes() == sent and not w.guard.halted() and w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"]


def test_a_stuck_advisor_does_not_stop_a_real_halt_and_the_halt_silences_the_advisor(tmp_path):
    hang = Hang(dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1))
    w = world(tmp_path, hang, inline_wait_seconds=0.0)
    w.cycle(price=45500.0)
    assert hang.started.wait(5)
    w.fx.positions[("BTCUSDT", "LONG")] = 9.0                                 # the account suddenly holds something V2 does not know
    w.cycle(price=45500.0)
    assert w.guard.halted()                                                   # reconciliation saw it and halted, advisor or no advisor
    hang.go.set()
    w.layer.flights[next(iter(w.layer.flights))].done.wait(5)
    sent = w.writes()
    w.cycle(price=45500.0)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "halted" and not r["actionable"] and r["stop_seen"] is None
    for _ in range(3):
        w.cycle(price=46400.0)                                                # new milestones during the halt: recorded, but nobody is asked
    assert len(hang.asked) == 1 and len(decisions(tmp_path)) == 1 and w.writes() == sent
    assert "halted" in w.m.snapshot()["manage"]["ai"]["held_back"]


def test_a_broken_stop_read_or_safety_view_breaks_nothing_else(tmp_path):
    w = world(tmp_path)
    w.reads._signed = lambda *a: 1 / 0
    snap = w.cycle(price=45500.0)
    (r,) = decisions(tmp_path)
    assert r["actionable"] is False and r["actionable_code"] == "stop_read_failed" and snap["error"] == "" and snap["manage"]["error"] == ""
    w.layer.safety = lambda: 1 / 0
    snap = w.cycle(price=45950.0, seconds=16 * 60)
    assert snap["error"] == "" and not w.guard.halted() and len(decisions(tmp_path)) == 1 and "cannot be read" in w.layer.deferred
    assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"] and w.ex.legs["1:BTC"]["state"] == "OPEN"


def test_a_recorder_that_breaks_on_collecting_does_not_stop_the_loop(tmp_path, monkeypatch):
    w = world(tmp_path)
    monkeypatch.setattr(ad.DecisionLayer, "collect", lambda *a, **k: 1 / 0)
    snap = w.cycle(price=45500.0)
    assert snap["error"] == "" and snap["manage"]["ai"]["error"] and not w.guard.halted() and decisions(tmp_path) == []
    sent = w.writes()
    w.fx.trigger(w.ex.legs["1:BTC"]["ids"]["S"])
    w.cycle(price=44000.0)
    assert "1:BTC" not in w.ex.legs and w.ex.trades[-1]["reason"] == "sl" and w.writes() == sent


# ====================================================================== who knows whom
def imports(path):
    mods = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods |= {(n.module or "") + "." + a.name for a in n.names} | {n.module or ""}
    return mods


@pytest.mark.parametrize("name", ["advisor.py", "decisions.py", "stop_check.py", "breakeven.py", "triggers.py", "tracking.py"])
def test_the_management_files_import_no_order_code_no_executor_no_safety_and_no_network(name):
    bad = ("orders", "executor", "execution", "safety", "book", "demo", "monitor", "httpx", "requests", "urllib", "socket", "ccxt", "anthropic", "openai",
           "subprocess", "multiprocessing")
    mods = imports(SRC / name)
    assert not [m for m in mods if any(part in bad for part in m.split("."))], mods


def test_breakeven_py_is_arithmetic_only():
    assert imports(SRC / "breakeven.py") <= {"__future__", "__future__.annotations", "decimal", "decimal.Decimal", "decimal.InvalidOperation",
                                              "decimal.ROUND_CEILING", "decimal.ROUND_FLOOR"}


def test_safety_orders_executor_book_and_the_emergency_stop_do_not_know_the_advisor():
    # Phase 6: monitor.py is no longer in this list. It hands a checked decision to ai_actions.py (see test_p6_isolation.py for how narrow
    # that door is). Everything that sends orders, keeps the books or guards the account still knows nothing of the advisor.
    files = [SRC / n for n in ("executor.py", "orders.py", "execution.py", "safety.py", "book.py", "venue.py", "demo.py", "feed.py", "signals.py",
                               "instance.py", "accounting.py", "desk.py", "server.py")]
    files += [ROOT / "scripts" / "emergency_stop.py", ROOT / "scripts" / "arm_execution.py", ROOT / "src" / "engine.py", ROOT / "src" / "indicators.py",
              *sorted((ROOT / "src" / "strategies").glob("*.py"))]
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert not any(w in text for w in ("stop_check", "breakeven", "StopReader", "mark_alive", "actionable", "advisor", "DecisionLayer")), f.name


def test_only_the_actor_acts_on_an_actionable_mark_and_only_it_calls_the_stop_replacement():
    """Phase 6: exactly one file may act on a decision (ai_actions.py), and it is the only caller of the executor's stop replacement."""
    users = sorted(f.name for f in list(SRC.glob("*.py")) + list((ROOT / "scripts").glob("*.py"))
                   if any(w in f.read_text(encoding="utf-8") for w in ("mark_alive", "valid_until", "actionable")))
    assert users == ["advisor.py", "ai_actions.py", "settings.py", "stop_check.py"]
    callers = [f.name for f in sorted(SRC.glob("*.py")) if "replace_stop(" in f.read_text(encoding="utf-8")]
    assert callers == ["ai_actions.py", "executor.py"]
    closers = [f.name for f in sorted(SRC.glob("*.py")) if "close_by_decision(" in f.read_text(encoding="utf-8")]
    assert closers == ["ai_actions.py", "book.py"]


def test_run_live_gives_the_layer_read_only_views_and_never_swaps_the_advisors():
    text = (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert "StopReader(DemoClient(s, timeout=min(3.0, s.ai.stop_fresh_seconds)))" in text and text.count("StopReader(") == 1
    assert "OrderClient" not in text and "replace_stop" not in text and text.count("MockAdvisor(") == 1 and "import anthropic" not in text
    real = text[text.index('if s.ai.mode == "real":                          # real Claude'):text.index("advisor = MockAdvisor(s.ai)")]
    assert "build(s)" in real and "raise StartRefused(" in real and "MockAdvisor" not in real   # a real-mode problem stops the start; no fallback
    stop = text[text.index("except StartRefused as e:"):text.index("mon = Monitor(")]
    assert "return 2" in stop and "build_management(" not in stop                           # ... and main() ends there, with no second try
    assert 'if s.ai.mode == "real" and s.ai_problem():' in text
    assert "if s.ai.acts:" in text and text.count("Actor(") == 1                            # nothing acts unless execute is on AND the advisor is real
    assert "if s.ai.acts and s.hold.extension_enabled:" in text and text.count("HoldPolicy(") == 1   # ... and nothing is held longer either
    assert "s.ai.execute:" not in text.replace("if s.ai.execute and not s.ai.acts:", "").replace('if not s.ai.execute else', "")


def test_the_only_modes_are_off_mock_and_real():
    from src.live.settings import AI_MODES
    assert AI_MODES == ("off", "mock", "real")
    for mode in ("live", "claude", "on", "", None):
        with pytest.raises(ValueError):
            AIConfig.from_config(dict(mode=mode))
    with pytest.raises(ValueError):
        ad.DecisionLayer(AIConfig(mode="off"), ROOT / "nowhere", ad.MockAdvisor(AIConfig()), lambda c: None, 4.0)

    class Real:
        name = "claude"
    with pytest.raises(ValueError):
        ad.DecisionLayer(AIConfig(mode="mock"), ROOT / "nowhere", Real(), lambda c: None, 4.0)


@pytest.mark.parametrize("name, bad", [("max_in_flight", 0), ("max_in_flight", 21), ("max_stuck_workers", 0), ("max_stuck_workers", 2.5),
                                       ("pause_after_failures", 0), ("pause_minutes", 0), ("reserve_per_call_usd", -1), ("breakeven_slippage", 0.06),
                                       ("funding_max_age_seconds", 10), ("stop_fresh_seconds", 6)])
def test_the_new_settings_are_checked(name, bad):
    with pytest.raises(ValueError):
        AIConfig.from_config({"mode": "mock", name: bad})
    assert TID and MIN                                                        # (helpers imported for the tests above)
