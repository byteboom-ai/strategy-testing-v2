"""Phase 6: what PYTHON does with a decision of the advisor. The real executor and the real monitor loop on the stateful fake exchange.

The advisor here is a scripted stand-in that carries the real advisor's name (tests/p6_helpers.Said). NOT Claude, and nothing leaves
this machine. These tests prove the checks and the use of the existing stop replacement and exit. They prove nothing about how the
real Binance DEMO or the real Claude behave: that is what the demo procedure in docs/V2_DESIGN.md is for.
"""
import json
import time

import pytest

from src.live import ai_actions as act
from src.live import advisor as ad
from src.live import stop_check as sc
from src.live import triggers as tg
from src.live.settings import AIConfig
from tests.p6_helpers import Said, actions, go, records, stops, wait, world6
from tests.test_live_orders import ALGO, ORDER

UP = dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1)          # entry 45010, stop 44260, breakeven with costs 45073.1
OLD = {"S-1-BTC-L-26122210-V2": ("0.0123", "44260")}
H4 = 4 * 3600 + 600


def decide_only(w, price, seconds=20):
    """The decision is recorded and waits to be acted on, but the actor has not run yet (as if between two looks)."""
    w.m.actor = None
    go_no_act(w, price, seconds)
    w.m.actor = w.actor
    (did,) = w.layer.outbox
    return w.layer.log.logged[did]


def go_no_act(w, price, seconds):
    w.cycle(price=price, seconds=seconds)
    wait(w.layer)
    w.manager.answers(w.now, tg.trades_from_legs(w.ex.legs), w.m._demo_prices().copy(), True)


def sent_since(w, n):
    return w.writes()[n:]


# ====================================================================== HOLD, UPDATE, EXIT
def test_hold_leaves_the_stop_and_everything_else_untouched(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"))
    n = len(w.writes())
    go(w, price=45500.0)
    (r,) = records(tmp_path)
    assert r["decision"] == "HOLD" and r["outcome"] == "accepted" and r["mode"] == "real" and not r.get("act")
    assert sent_since(w, n) == [] and stops(w) == OLD and actions(tmp_path) == []        # (a trade without take-profit)


def test_a_valid_update_moves_the_stop_with_the_existing_cancel_first_replacement(tmp_path):
    w = world6(tmp_path, UP)
    n = len(w.writes())
    go(w, price=45500.0)
    (r,), (a,) = records(tmp_path), actions(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is True and r["act"] is True and r["executed"] is False       # the decision record is never rewritten
    assert a["done"] is True and a["result"] == "replaced" and a["decision_id"] == r["id"] and (a["stop_from"], a["stop_to"]) == (44260.0, 45073.1)
    assert sent_since(w, n) == [("DELETE", ALGO), ("POST", ALGO)]                          # cancel FIRST, then the new stop: never two at once
    assert stops(w) == {"S1-1-BTC-L-26122210-V2": ("0.0123", "45073.1")}                   # one stop, the trade's own quantity, better than before
    leg = w.ex.legs["1:BTC"]
    assert leg["sl_price"] == "45073.1" and leg["state"] == "OPEN" and leg["stop_moves"][0]["new"] == "45073.1" and not leg.get("replacing")
    assert w.ex.book.positions["1:BTC"]["sl"] == 45073.1 and not w.guard.halted()
    assert set(a["checks"]) == {"reconcile_age_s", "clock_offset_s", "price", "breakeven"} and a["checks"]["reconcile_age_s"] < 90
    start = records(tmp_path, act.ACTION_FILE, "action_start")
    assert [s["id"] for s in start] == [r["trigger"] + ":X1"]                              # written before anything was sent
    assert w.layer.history_of(r["trade"])[0]["done"] == "done: replaced"                   # and the next question will say so


def test_the_stop_never_moves_backwards_whatever_is_asked(tmp_path):
    w = world6(tmp_path, UP, dict(decision="UPDATE_STOP_LOSS", stop_price=44900.0), dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1))
    go(w, price=45500.0)
    n = len(w.writes())
    go(w, price=45950.0, seconds=16 * 60)                                                  # asks for a LOWER stop than the one it has now
    go(w, price=46400.0, seconds=16 * 60)                                                  # asks for the SAME stop again
    rs = records(tmp_path)
    assert [(r["outcome"], r["code"]) for r in rs] == [("accepted", ""), ("rejected", "stop_not_better"), ("rejected", "stop_not_better")]
    assert sent_since(w, n) == [] and stops(w) == {"S1-1-BTC-L-26122210-V2": ("0.0123", "45073.1")} and len(actions(tmp_path)) == 1


@pytest.mark.parametrize("answer, code", [(dict(decision="UPDATE_STOP_LOSS", stop_price=45073.15), "off_grid"),
                                          (dict(decision="UPDATE_STOP_LOSS", stop_price=44500.0), "below_breakeven"),
                                          (dict(decision="UPDATE_STOP_LOSS", stop_price=45480.0), "stop_too_close"),
                                          (dict(decision="UPDATE_STOP_LOSS", stop_price=46000.0), "stop_too_close"),
                                          ("close everything now", "bad_json")])
def test_an_invalid_decision_changes_nothing(tmp_path, answer, code):
    w = world6(tmp_path, answer)
    n = len(w.writes())
    go(w, price=45500.0)
    (r,) = records(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == code and sent_since(w, n) == [] and stops(w) == OLD and actions(tmp_path) == []


def test_exit_after_four_hours_closes_that_trade_through_the_existing_exit_path(tmp_path):
    w = world6(tmp_path, dict(decision="EXIT"))
    n = len(w.writes())
    go(w, price=45500.0, seconds=H4)
    (r,), (a,) = records(tmp_path), actions(tmp_path)
    assert r["decision"] == "EXIT" and r["outcome"] == "accepted" and a["done"] is True and a["result"] == "closed"
    assert sent_since(w, n) == [("DELETE", ALGO), ("POST", ORDER)]                         # its stop is cancelled, its own quantity is sold
    assert stops(w) == {} and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0 and "1:BTC" not in w.ex.book.positions
    (t,) = w.ex.trades
    assert t["key"] == "1:BTC" and t["reason"] == "ai" and not w.guard.halted()


def test_exit_of_a_young_trade_is_carried_out_at_once(tmp_path):
    w = world6(tmp_path, dict(decision="EXIT"))
    n = len(w.writes())
    go(w, price=45500.0)                                                                   # minutes after the fill, not hours
    (a,), (t,) = actions(tmp_path), w.ex.trades
    assert a["done"] is True and a["result"] == "closed" and sent_since(w, n) == [("DELETE", ALGO), ("POST", ORDER)]
    assert t["key"] == "1:BTC" and t["reason"] == "ai" and t["hold_hours"] < 1 and stops(w) == {}


def test_exit_closes_only_the_intended_trade_on_a_shared_position(tmp_path):
    w = world6(tmp_path, second_trade=True)
    w.said.default = lambda q: dict(decision="EXIT") if q["trade"].startswith("E-1-") else dict(decision="HOLD")
    other = w.ex.legs["2:BTC"]
    own, his = w.ex.legs["1:BTC"]["qty"], other["qty"]
    assert w.fx.positions[("BTCUSDT", "LONG")] == pytest.approx(float(own) + float(his)) and len(stops(w)) == 2
    go(w, price=45500.0, seconds=H4)
    done = [a for a in actions(tmp_path) if a["done"]]
    assert [a["key"] for a in done] == ["1:BTC"] and [t["key"] for t in w.ex.trades] == ["1:BTC"]
    assert w.fx.positions[("BTCUSDT", "LONG")] == pytest.approx(float(his))                # exactly the other trade's quantity is left
    assert other["state"] == "OPEN" and stops(w) == {other["ids"]["S"]: (his, str(other["sl_price"]))}      # with its own stop, untouched
    assert "2:BTC" in w.ex.book.positions and not w.guard.halted()


def test_an_update_on_a_shared_position_touches_only_that_trades_stop(tmp_path):
    w = world6(tmp_path, second_trade=True)
    w.said.default = lambda q: UP if q["trade"].startswith("E-1-") else dict(decision="HOLD")
    other = dict(w.ex.legs["2:BTC"])
    go(w, price=45500.0)
    s = stops(w)
    assert s[other["ids"]["S"]] == (other["qty"], str(other["sl_price"])) and s["S1-1-BTC-L-26122210-V2"] == (w.ex.legs["1:BTC"]["qty"], "45073.1")
    assert len(s) == 2 and w.ex.legs["2:BTC"]["sl_price"] == other["sl_price"]


# ====================================================================== the actor's own checks, made at the moment of acting
def test_with_execute_off_a_decision_is_recorded_and_nothing_at_all_is_done(tmp_path):
    w = world6(tmp_path, UP, execute=False)
    n = len(w.writes())
    go(w, price=45500.0)
    (r,) = records(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is True and not r.get("act") and "recorded only" in r["would_do"]
    assert w.layer.outbox == [] and sent_since(w, n) == [] and stops(w) == OLD and not (tmp_path / "state" / act.ACTION_FILE).exists()
    assert w.m.snapshot()["manage"]["ai"]["records_only"] is True


def refused(tmp_path, w, n, code):
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == code and a["result"] == "not_done", a
    assert sent_since(w, n) == [] and stops(w) == OLD and w.ex.legs["1:BTC"]["sl_price"] in ("44260", 44260, 44260.0)
    assert records(tmp_path, act.ACTION_FILE, "action_start") == []                        # refused BEFORE the "about to act" line: nothing was started
    return a


def test_a_stale_decision_is_not_acted_on(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    n, real = len(w.writes()), w.layer.timer
    w.layer.timer = lambda: real() + 6.0                                                   # six seconds later by the stopwatch: the mark is dead
    w.actor.step(w.now)
    refused(tmp_path, w, n, "mark_expired")


def test_a_wall_clock_set_back_cannot_keep_a_mark_alive(tmp_path):
    w = world6(tmp_path, UP)
    rec = decide_only(w, 45500.0)
    real_t, real_c = w.layer.timer, w.layer.clock
    w.layer.timer, w.layer.clock = (lambda: real_t() + 60.0), (lambda: real_c() - 3600.0)  # the wall clock jumped back an hour
    assert sc.mark_alive(rec, w.layer.clock()) and not w.layer.mark_alive(rec)             # the wall clock alone would be fooled; the stopwatch is not
    n = len(w.writes())
    w.actor.step(w.now)
    refused(tmp_path, w, n, "mark_expired")


def test_a_changed_position_quantity_invalidates_the_decision(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    n = len(w.writes())
    w.ex.legs["1:BTC"]["remaining"] = "0.0100"                                             # part of the trade is gone since the decision
    w.actor.step(w.now)
    assert "0.0100" in refused(tmp_path, w, n, "qty_changed")["why"]


def test_a_stop_that_is_no_longer_the_one_the_decision_was_about_invalidates_it(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    n = len(w.writes())
    w.ex.legs["1:BTC"]["ids"]["S"] = "S9-1-BTC-L-26122210-V2"
    w.actor.step(w.now)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "stop_changed" and sent_since(w, n) == []


def test_a_decision_for_a_trade_that_has_closed_is_ignored(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    n = len(w.writes())
    w.ex.legs["1:BTC"]["state"] = "CLOSING"
    w.actor.step(w.now)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "trade_closed" and sent_since(w, n) == []


@pytest.mark.parametrize("how, code", [("halt", "halted"), ("stale_reconciliation", "safety_block"), ("unclean_reconciliation", "safety_block"),
                                       ("clock_off", "clock_unsure"), ("clock_unknown", "clock_unsure"), ("clock_old", "clock_unsure"),
                                       ("not_armed", "not_armed"), ("no_price", "no_price"), ("price_moved", "stop_too_close"),
                                       ("costs_grew", "below_breakeven"), ("costs_unknown", "breakeven_unknown")])
def test_every_safety_condition_is_checked_again_at_the_moment_of_acting(tmp_path, how, code):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    n = len(w.writes())
    if how == "halt":
        w.guard.halt("emergency stop pressed", "manual")
    elif how == "stale_reconciliation":
        w.m.reconcile_read_mono = time.monotonic() - 200                                   # the last comparison with Binance is 200 s old
    elif how == "unclean_reconciliation":
        w.safety = lambda: dict(halted=False, block="the last reconciliation was not clean", reconcile_age=1.0)
    elif how == "clock_off":
        w.time.skew = 5.0
        w.watch.sample()
    elif how == "clock_unknown":
        w.watch.state = dict(offset=None, rtt=None, at=None, error="no answer")
    elif how == "clock_old":
        w.watch.state["at"] -= 500
    elif how == "not_armed":
        w.actor.armed = lambda: False
    elif how == "no_price":
        w.actor.price_of = lambda symbol: (_ for _ in ()).throw(TimeoutError("slow"))
    elif how == "price_moved":
        w.client.price = 45100.0                                                           # the market fell since the decision: 45073.1 is now too close
    elif how == "costs_grew":
        w.ex.legs["1:BTC"]["funding"] = -2.0                                               # funding was charged: breakeven is higher now
    elif how == "costs_unknown":
        w.layer.funding_state = lambda: dict(checked_until=None, error="funding read failed")
    w.actor.step(w.now)
    a = refused(tmp_path, w, n, code)
    if how == "stale_reconciliation":
        assert "200 seconds old" in a["why"]


def test_a_reconciliation_that_is_too_old_already_stops_the_mark(tmp_path):
    w = world6(tmp_path, UP)
    w.recon_age_extra = 500.0                                                              # every exchange reading from now on is 500 s old
    n = len(w.writes())
    go(w, price=45500.0)
    (r,), (a,) = records(tmp_path), actions(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "safety_block" and "seconds old" in r["actionable_why"]
    assert a["done"] is False and a["code"] == "safety_block" and "seconds old" in a["why"] and sent_since(w, n) == [] and stops(w) == OLD


def test_an_account_mismatch_halts_trading_and_the_advisor_changes_nothing(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    w.fx.positions[("BTCUSDT", "LONG")] = 9.0                                              # Binance suddenly shows something V2 does not know
    w.m.actor, w.said.default = w.actor, UP
    n = len(w.writes())
    w.cycle(price=45500.0)
    assert w.guard.halted() and actions(tmp_path)[0]["code"] == "halted" and sent_since(w, n) == [] and stops(w) == OLD
    go(w, price=45950.0, seconds=16 * 60)                                                  # and while halted nobody is even asked
    assert len(w.said.asked) == 1 and sent_since(w, n) == []


def test_one_decision_is_acted_on_at_most_once(tmp_path):
    w = world6(tmp_path, UP)
    go(w, price=45500.0)
    n = len(w.writes())
    (r,) = records(tmp_path)
    w.layer.outbox += [r["id"], r["id"]]
    w.actor.step(w.now)
    assert sent_since(w, n) == [] and len(actions(tmp_path)) == 1


# ====================================================================== failures and restarts
def test_when_the_new_stop_cannot_be_placed_the_executors_fail_safe_closes_the_trade_rather_than_leave_it_unprotected(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    w.fx.reject_algo = {"STOP_MARKET"}                                                     # Binance refuses the new stop after the old one is cancelled
    w.actor.step(w.now)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["result"] in ("closed", "closing") and a["code"] == "replace_" + a["result"]
    assert stops(w) == {} and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0              # no position is left without a stop
    assert w.ex.trades[-1]["reason"] == "protection_failed"


def test_when_the_cancel_does_not_happen_the_old_stop_simply_stays(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    w.fx.script += [("DELETE", ALGO, ("http", 400, -1111))] * 3                            # Binance refuses the cancel
    w.actor.step(w.now)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["result"] in ("kept_old", "unsure") and a["code"] == "replace_" + a["result"]
    assert stops(w) == OLD and w.ex.legs["1:BTC"]["state"] == "OPEN" and w.fx.positions[("BTCUSDT", "LONG")] > 0     # the old stop still protects it


def restart(w, tmp_path):
    """A new program on the same folder: a new decision layer and a new actor. Nothing in memory survives."""
    cfg = w.cfg
    layer = ad.DecisionLayer(cfg, tmp_path / "state", Said(), w.layer.tick_of, reader=w.layer.reader, exit_fee_rate=0.0005,
                             safety=lambda: w.safety(), funding_state=w.layer.funding_state)
    actor = act.Actor(cfg, tmp_path / "state", w.ex, layer, safety=lambda: w.safety(), clock_watch=w.watch, price_of=lambda s: w.client.price,
                      armed=lambda: True)
    return layer, actor


def test_a_decision_from_before_a_restart_is_never_carried_out(tmp_path):
    w = world6(tmp_path, UP)
    rec = decide_only(w, 45500.0)                                                          # accepted, actionable, about to be acted on ... and the program ends
    n = len(w.writes())
    layer, actor = restart(w, tmp_path)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "restart" and a["decision_id"] == rec["id"] and layer.outbox == []
    layer.outbox.append(rec["id"])                                                         # even if something put it back
    actor.step(w.now)
    assert sent_since(w, n) == [] and stops(w) == OLD and len(actions(tmp_path)) == 1 and not layer.mark_alive(rec)
    restart(w, tmp_path)
    assert len(actions(tmp_path)) == 1                                                     # and a second restart writes nothing new


def test_a_restart_in_the_middle_of_acting_is_recorded_and_not_done_again(tmp_path):
    w = world6(tmp_path, UP)
    rec = decide_only(w, 45500.0)
    w.ex.replace_stop = lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt())         # the program dies inside the replacement
    with pytest.raises(KeyboardInterrupt):
        w.actor.step(w.now)
    assert len(records(tmp_path, act.ACTION_FILE, "action_start")) == 1 and actions(tmp_path) == []
    n = len(w.writes())
    layer, actor = restart(w, tmp_path)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "interrupted" and "executor" in a["why"]
    layer.outbox.append(rec["id"])
    actor.step(w.now)
    assert sent_since(w, n) == [] and len(actions(tmp_path)) == 1                          # (an unfinished replacement is the executor's to finish)


def test_an_advisor_that_is_down_never_interrupts_monitoring_reconciliation_or_the_stop(tmp_path):
    w = world6(tmp_path)
    w.said.default = RuntimeError("the AI provider is down")
    n, before = len(w.writes()), w.reconciled
    for i, price in enumerate((45500.0, 45950.0, 46400.0, 45000.0)):
        go(w, price=price, seconds=16 * 60)
        assert w.calls[:3] == ["_safety_tick", "_executor_cycle", "_manage_tick"] or "_executor_cycle" in w.calls
    assert w.reconciled >= before + 4 and sent_since(w, n) == [] and stops(w) == OLD and not w.guard.halted()
    rs = records(tmp_path)
    assert {r["outcome"] for r in rs} == {"failed", "skipped"} and all(r["stop_kept"] == 44260.0 for r in rs) and actions(tmp_path) == []
    assert {r["code"] for r in rs if r["outcome"] == "skipped"} <= {"merged", "paused"}
    assert w.m.snapshot()["manage"]["error"] == ""


def test_an_error_inside_the_actor_is_recorded_and_the_loop_goes_on(tmp_path):
    w = world6(tmp_path, UP)
    decide_only(w, 45500.0)
    w.actor._check = lambda *a, **k: 1 / 0
    n = len(w.writes())
    w.cycle(price=45500.0)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "error" and sent_since(w, n) == [] and stops(w) == OLD and not w.guard.halted()
    assert "_executor_cycle" in w.calls


def test_the_emergency_stop_still_works_with_the_advisor_in_the_loop(tmp_path):
    from src.live.safety import flatten_plan

    w = world6(tmp_path, UP)
    go(w, price=45500.0)
    w.guard.halt("emergency stop", "manual")
    w.said.default = UP
    n = len(w.writes())
    go(w, price=46400.0, seconds=16 * 60)
    assert sent_since(w, n) == [] and len(w.said.asked) == 1                               # halted: not asked, nothing changed
    plan = flatten_plan(dict(w.fx.state(), ok=True))
    assert any(p for p in plan) and "ai" not in json.dumps(plan).lower().replace("btcusdt", "")       # the flatten plan knows nothing of the advisor


# ====================================================================== the clock watch
def test_the_clock_watch_measures_the_difference_and_refuses_what_it_cannot_measure_well():
    from tests.p6_helpers import TimeServer

    srv = TimeServer(skew=0.4)
    cw = act.ClockWatch(srv)
    assert cw.view(2.0, 120)["ok"] is False                                                # never measured
    cw.sample()
    v = cw.view(2.0, 120)
    assert v["ok"] and abs(v["offset"] - 0.4) < 0.2
    srv.skew = -7.0
    cw.sample()
    assert cw.view(2.0, 120)["ok"] is False and "7.0 seconds" in cw.view(2.0, 120)["why"].replace("-", "").replace("+", "")
    srv.skew, srv.fail = 0.0, RuntimeError("no answer")
    cw.sample()                                                                            # a failed read keeps the last (bad) measurement
    assert cw.view(2.0, 120)["ok"] is False
    srv.fail = None
    cw.sample()
    assert cw.view(2.0, 120)["ok"] is True
    cw.state["at"] -= 121
    assert cw.view(2.0, 120)["ok"] is False and "old" in cw.view(2.0, 120)["why"]
    cw.state.update(at=cw.timer(), rtt=3.0)
    assert cw.view(2.0, 120)["ok"] is False                                                # a slow answer measures nothing exactly


def test_the_settings_for_acting_are_checked():
    for bad in (dict(execute=1), dict(reconcile_max_age_seconds=1000), dict(max_clock_offset_seconds=60), dict(clock_max_age_seconds=1),
                dict(stop_must_clear_breakeven="yes")):
        with pytest.raises(ValueError):
            AIConfig.from_config(dict(mode="real", **bad))
    c = AIConfig()
    assert c.execute is False and c.stop_must_clear_breakeven is True and c.reconcile_max_age_seconds == 90 and c.max_clock_offset_seconds == 2.0
