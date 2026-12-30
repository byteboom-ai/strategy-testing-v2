"""The gaps the review of the stop-loss watch found, closed. Fake exchange, no network.

  * the stop-loss of every open trade is looked up by its own id every 20 seconds: a stop cancelled by hand, a stop that fired and a stop of
    the wrong size are found without waiting for the next account reading, and the time without a stop counts from when it was last seen;
  * while a trade has no stop, the monitor looks every 5 seconds instead of every 20;
  * a closing trade that has no stop is tried again every 15 seconds at the most, never after minutes;
  * an error in one trade does not stop the work for the others;
  * "not there" straight after an unclear answer is asked a second time before it counts;
  * a stop that Binance accepted but does not show is not counted as protection, and is not doubled while it is waited for;
  * a new stop that Binance did not take (no clear answer, and it is not there) is placed again, the trade is not closed;
  * the time without a stop is counted from the cancel also when the program ends in between.
"""
import json
import threading
import time

import pandas as pd
import pytest

from src.live import executor as exm
from src.live import monitor as mon
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_exit_recovery import POS, SEC, T4, exit_posts, live_algos, tick
from tests.test_live_orders import ALGO, ORDER, T0, open_trade, rig, sig, step
from tests.test_p1_shared_positions import M
from tests.test_p2_replace_stop import A, B, NEW, OLD, PRICE, Crash, a_stops, close_orders, q, setup, writes
from tests.test_s1_stop_watch import FIRST, b_is_untouched, since

NOT_THERE = ("http", 400, -2013)
B_FIRST = "S-2-BTC-L-26122210-V2"


def look_now(ex, key, last_seen=25.0):
    """Pretend the last look at this trade's stop was more than 20 seconds ago, and that it was last seen active `last_seen` seconds ago."""
    s = ex._stop_seen[key]
    s["asked"], s["seen"] = time.time() - exm.STOP_CHECK_S - 1, time.time() - last_seen


def running(tmp_path):
    """Two trades sharing one BTC position, and the program has looked at both stops once."""
    ex, fx, g = setup(tmp_path)
    ex.retry_pending(T0 + M)
    return ex, fx, g


def events(g, kind):
    return [e["text"] for e in g.events() if e["kind"] == kind]


# ====================================================================== the look at every stop by its own id
def test_the_limits_of_the_look():
    assert (exm.STOP_CHECK_S, exm.UNCONFIRMED_WAIT_S, exm.UNPROTECTED_RETRY_S, exm.ABSENT_RECHECK_S, mon.WATCH_LOOK_SECONDS) == (20.0, 15.0, 15, 2.0, 5.0)


def test_a_protected_trade_costs_no_request_between_two_looks(tmp_path):
    ex, fx, g = running(tmp_path)
    n = len(fx.requests)
    for i in range(5):
        ex.retry_pending(T0 + (2 + i) * M)
    assert len(fx.requests) == n
    look_now(ex, A), look_now(ex, B)
    ex.retry_pending(T0 + 8 * M)
    assert [(m, p) for m, p, _ in fx.requests[n:]] == [("GET", ALGO), ("GET", ALGO)] and not g.halted()       # one question per trade, nothing else


def test_a_stop_cancelled_by_hand_is_found_by_its_own_id_and_put_back_without_an_account_reading(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.algos[FIRST]["algoStatus"] = "CANCELED"                                                      # a person cancels trade A's stop on Binance
    ex.retry_pending(T0 + 2 * M)
    assert not a_stops(fx) and ex.legs[A]["protect"]["S"] == "NEW"                                  # not asked yet: the last look was a moment ago
    look_now(ex, A, last_seen=25)
    n = len(fx.requests)
    ex.retry_pending(T0 + 3 * M)
    (cid, a), = a_stops(fx).items()
    assert cid.startswith("S1-") and float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == OLD
    assert ex.legs[A]["ids"]["S"] == cid and ex.legs[A]["protect"]["S"] == "NEW" and ex.legs[A]["state"] == "OPEN"
    assert writes(fx, n) == [("POST", ALGO)] and not close_orders(fx)                               # one new stop, no close, nothing for B
    b_is_untouched(ex, fx)
    assert ex.gaps["count"] == 1 and ex.gaps["last"]["seconds"] >= 25                               # counted from when it was last seen active
    assert any(FIRST in t and "not by this program" in t for t in events(g, "stop-gone")) and events(g, "stop-gap")
    assert "uncovered_since" not in ex.legs[A]


def test_a_stop_that_fired_is_found_by_the_look_booked_once_and_nothing_is_sent(tmp_path):
    ex, fx, g = running(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.trigger(FIRST)
    look_now(ex, A)
    n = len(fx.requests)
    ex.retry_pending(T0 + 2 * M)
    assert A not in ex.legs and ex.trades[-1]["reason"] == "sl" and float(ex.trades[-1]["qty"]) == pytest.approx(qa)
    assert not writes(fx, n) and fx.positions[POS] == pytest.approx(qb) and ex.gaps["count"] == 0  # a fired stop is no time without a stop
    b_is_untouched(ex, fx)


@pytest.mark.parametrize("delta", [-0.001, -0.0005])
def test_a_stop_for_the_wrong_quantity_is_replaced_by_one_of_the_right_size_cancel_first(tmp_path, delta):
    ex, fx, g = running(tmp_path)
    fx.algos[FIRST]["quantity"] = str(round(q(ex, A) + delta, 4))
    look_now(ex, A)
    n = len(fx.requests)
    ex.retry_pending(T0 + 2 * M)
    (cid, a), = a_stops(fx).items()
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)] and fx.algos[FIRST]["algoStatus"] == "CANCELED"
    assert cid.startswith("S1-") and float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == OLD and not close_orders(fx)
    ex.retry_pending(T0 + 3 * M)
    assert ex.gaps["count"] == 1 and "uncovered_since" not in ex.legs[A] and ex.legs[A]["protect"]["S"] == "NEW"
    b_is_untouched(ex, fx)


@pytest.mark.parametrize("answer", [NOT_THERE, "timeout_unprocessed", ("http", 500, -1000)])
def test_a_look_without_a_clear_answer_changes_nothing(tmp_path, answer):
    ex, fx, g = running(tmp_path)
    look_now(ex, A)
    fx.script.append(("GET", ALGO, answer))
    n = len(fx.requests)
    ex.retry_pending(T0 + 2 * M)
    assert not writes(fx, n) and ex.legs[A]["protect"]["S"] == "NEW" and "uncovered_since" not in ex.legs[A] and list(a_stops(fx)) == [FIRST]


def test_after_a_restart_the_first_look_asks_nothing_and_later_looks_do(tmp_path):
    ex, fx, g = running(tmp_path)
    ex2, _, _ = rig(tmp_path, fx=fx)
    n = len(fx.requests)
    ex2.retry_pending(T0 + 2 * M)
    assert len(fx.requests) == n and set(ex2._stop_seen) == {A, B}
    fx.algos[FIRST]["algoStatus"] = "CANCELED"
    look_now(ex2, A)
    ex2.retry_pending(T0 + 3 * M)
    assert len(a_stops(fx)) == 1 and ex2.legs[A]["protect"]["S"] == "NEW"


# ====================================================================== an error in one trade never stops the others
def test_an_error_in_the_watch_of_one_trade_does_not_stop_the_watch_of_the_next(tmp_path, monkeypatch):
    ex, fx, g = running(tmp_path)
    fx.guard = None
    fx.algos[B_FIRST]["algoStatus"] = "CANCELED"                                                    # B needs work; A (looked at first) will fail
    look_now(ex, B)
    real = ex._watch_one

    def broken(leg, now):
        if leg["key"] == A:
            raise RuntimeError("a mistake in the program")
        return real(leg, now)

    monkeypatch.setattr(ex, "_watch_one", broken)
    ex.retry_pending(T0 + 2 * M)
    b = [a for c, a in fx.algos.items() if a["algoStatus"] == "NEW" and "-2-BTC-" in c]
    assert len(b) == 1 and float(b[0]["quantity"]) == pytest.approx(q(ex, B)) and ex.legs[B]["protect"]["S"] == "NEW"
    assert "internal error in the stop-loss watch (RuntimeError)" in g.alerts()[A]["text"] and g.halted()["source"] == "system"
    assert list(a_stops(fx)) == [FIRST] and ex.legs[A]["state"] == "OPEN"                           # A itself was not touched
    monkeypatch.setattr(ex, "_watch_one", real)
    ex.retry_pending(T0 + 3 * M)
    assert A not in g.alerts() and "alert" not in ex.legs[A] and g.halted()["source"] == "system"   # the alert goes, the halt is for a person


def test_an_error_in_the_exit_of_one_trade_does_not_stop_the_exit_of_the_next(tmp_path, monkeypatch):
    ex, fx, g = running(tmp_path)
    fx.guard = None
    qa = q(ex, A)
    for k in (A, B):
        ex.legs[k].update(state="CLOSING", book_reason="time", next_try=None)
    real = ex._exit_leg

    def broken(leg, now):
        if leg["key"] == A:
            raise ValueError("a mistake in the program")
        return real(leg, now)

    monkeypatch.setattr(ex, "_exit_leg", broken)
    ex.retry_pending(T0 + 2 * M)
    assert B not in ex.legs and fx.positions[POS] == pytest.approx(qa) and ex.trades[-1]["key"] == B
    assert ex.legs[A]["state"] == "CLOSING" and "internal error in the exit (ValueError)" in g.alerts()[A]["text"]
    assert fx.algos[FIRST]["algoStatus"] == "NEW"                                                   # A still has its stop
    monkeypatch.setattr(ex, "_exit_leg", real)
    ex.retry_pending(T0 + 3 * M)
    assert not ex.legs and not fx.positions and not g.alerts()


def test_an_error_while_carrying_on_a_stop_move_does_not_stop_the_other_work(tmp_path, monkeypatch):
    ex, fx, g = running(tmp_path)
    fx.guard = None
    ex.legs[A]["replacing"] = dict(old_cid=FIRST, old_price=str(OLD), new_price=str(NEW), stage="planned", at=T0.isoformat())
    ex.legs[B].update(state="CLOSING", book_reason="time", next_try=None)
    monkeypatch.setattr(ex, "_resume_replace", lambda leg, now: (_ for _ in ()).throw(KeyError("a mistake")))
    ex.retry_pending(T0 + 2 * M)
    assert B not in ex.legs and "internal error in the stop-loss replacement (KeyError)" in g.alerts()[A]["text"]
    assert fx.algos[FIRST]["algoStatus"] == "NEW"


# ====================================================================== "not there" is asked twice
def test_an_entry_that_shows_up_a_moment_after_an_unclear_answer_is_found_and_gets_its_stop(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.script += [("POST", ORDER, "timeout_processed"), ("GET", ORDER, NOT_THERE)]                  # filled, no answer, and not shown at the first look
    slept = []
    ex.sleep = slept.append
    step(ex, T0, sig())
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "OPEN" and leg["protect"]["S"] == "NEW" and len(fx.posts(ORDER)) == 1 and exm.ABSENT_RECHECK_S in slept
    assert fx.positions[POS] == pytest.approx(float(leg["qty"])) and len(live_algos(fx)) == 1 and not g.halted()


def test_an_entry_that_is_not_there_twice_is_not_placed_and_never_sent_again(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.script.append(("POST", ORDER, "timeout_unprocessed"))
    step(ex, T0, sig())
    looks = [r for r in fx.requests if r[:2] == ("GET", ORDER)]
    assert not ex.legs and not fx.positions and len(looks) == 2 and len(fx.posts(ORDER)) == 1
    assert ex.journal.get("E-1-BTC-L-26122210-V2")["status"] == "NOT_PLACED" and "asked twice" in ex.journal.get("E-1-BTC-L-26122210-V2")["error"]
    step(ex, T0 + M, sig())
    assert len(fx.posts(ORDER)) == 1


def test_a_new_stop_that_shows_up_a_moment_after_an_unclear_answer_is_taken_over_not_doubled_and_the_trade_stays(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: fx.script.extend([("POST", ALGO, "timeout_processed"), ("GET", ALGO, NOT_THERE)]))
    assert ex.replace_stop(A, NEW, T0 + 2 * M, PRICE) == "replaced"
    (cid, a), = a_stops(fx).items()
    assert float(a["triggerPrice"]) == NEW and float(a["quantity"]) == pytest.approx(q(ex, A)) and ex.legs[A]["ids"]["S"] == cid
    assert len([w for w in writes(fx) if w == ("POST", ALGO)]) == 3 and not close_orders(fx)       # two first stops and this one: no second try
    b_is_untouched(ex, fx)


# ====================================================================== Binance did not take the new stop: tried again, the trade is not closed
def test_a_new_stop_that_binance_did_not_take_after_an_unclear_answer_is_placed_again_and_the_trade_is_not_closed(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: fx.script.append(("POST", ALGO, "timeout_unprocessed")))
    assert ex.replace_stop(A, NEW, T0 + 2 * M, PRICE) == "unsure"
    leg = ex.legs[A]
    assert leg["state"] == "OPEN" and leg["replacing"]["stage"] == "cancelled" and not a_stops(fx) and not close_orders(fx)
    assert "no clear answer and the new stop-loss is not there" in g.alerts()[A]["text"] and leg["protect"]["S"] == "CANCELLED"
    assert ex.needs_look()
    ex.retry_pending(T0 + 3 * M)
    (cid, a), = a_stops(fx).items()
    assert float(a["triggerPrice"]) == NEW and float(a["quantity"]) == pytest.approx(q(ex, A)) and leg["ids"]["S"] == cid and cid.startswith("S2-")
    assert leg["protect"]["S"] == "NEW" and not leg.get("replacing") and not close_orders(fx) and ex.gaps["count"] == 1 and A not in g.alerts()
    b_is_untouched(ex, fx)


def test_a_missing_stop_whose_replacement_binance_did_not_take_is_placed_again_and_the_trade_is_not_closed(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.algos[FIRST]["algoStatus"] = "CANCELED"
    look_now(ex, A, last_seen=5)
    fx.script.append(("POST", ALGO, "timeout_unprocessed"))
    ex.retry_pending(T0 + 2 * M)
    leg = ex.legs[A]
    assert leg["state"] == "OPEN" and not a_stops(fx) and not close_orders(fx) and leg["protect"]["S"] == "CANCELLED" and leg.get("uncovered_since")
    ex.retry_pending(T0 + 3 * M)
    (cid, a), = a_stops(fx).items()
    assert cid.startswith("S2-") and float(a["quantity"]) == pytest.approx(q(ex, A)) and leg["protect"]["S"] == "NEW" and not close_orders(fx)


def test_a_new_stop_that_binance_really_refuses_still_closes_only_that_trade(tmp_path):
    ex, fx, g = running(tmp_path)
    qb = q(ex, B)
    fx.reject_algo = {"STOP_MARKET"}
    assert ex.replace_stop(A, NEW, T0 + 2 * M, PRICE) == "closed"
    assert A not in ex.legs and fx.positions[POS] == pytest.approx(qb) and len(close_orders(fx)) == 1
    b_is_untouched(ex, fx)


# ====================================================================== accepted, but not shown: that is not protection
def unseen(fx, n=5):
    """Binance accepts the next stop-loss and then answers "does not exist" to the next n questions about it."""
    fx.on = (lambda m, p: (m, p) == ("POST", ALGO), lambda: fx.script.extend([("GET", ALGO, NOT_THERE)] * n))


def test_a_stop_binance_accepted_but_does_not_show_is_not_counted_as_protection_and_is_not_doubled_while_waited_for(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.algos[FIRST]["algoStatus"] = "CANCELED"
    look_now(ex, A, last_seen=25)
    unseen(fx)
    ex.retry_pending(T0 + 2 * M)
    leg = ex.legs[A]
    assert leg.get("stop_unconfirmed") and not ex._covered(leg) and leg.get("uncovered_since") and ex.gaps["count"] == 0
    assert "NO STOP-LOSS on Binance" in g.alerts()[A]["text"] and g.halted()["source"] == "protection"   # 25 seconds: a person is told
    posts = len([w for w in writes(fx) if w == ("POST", ALGO)])
    fx.script.append(("GET", ALGO, NOT_THERE))                                                          # still not shown, a moment later
    ex.retry_pending(T0 + 2 * M + SEC(5))
    assert len([w for w in writes(fx) if w == ("POST", ALGO)]) == posts and not close_orders(fx)       # waited for, not doubled
    ex.retry_pending(T0 + 2 * M + SEC(10))                                                              # now Binance shows it
    assert ex._covered(leg) and "stop_unconfirmed" not in leg and "uncovered_since" not in leg and ex.gaps["count"] == 1 and A not in g.alerts()
    assert len(a_stops(fx)) == 1 and len([w for w in writes(fx) if w == ("POST", ALGO)]) == posts


def test_a_stop_binance_accepted_and_never_shows_is_replaced_after_the_wait(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.algos[FIRST]["algoStatus"] = "CANCELED"
    look_now(ex, A, last_seen=5)
    unseen(fx)
    ex.retry_pending(T0 + 2 * M)
    leg = ex.legs[A]
    lost = leg["ids"]["S"]
    fx.algos.pop(lost)                                                                                  # Binance never knew it after all
    ex.retry_pending(T0 + 2 * M + SEC(5))
    assert not a_stops(fx)                                                                              # inside the wait: nothing new
    leg["stop_unconfirmed"] = time.time() - exm.UNCONFIRMED_WAIT_S - 1
    ex.retry_pending(T0 + 2 * M + SEC(20))
    (cid, a), = a_stops(fx).items()
    assert cid != lost and float(a["quantity"]) == pytest.approx(q(ex, A)) and ex._covered(leg) and not close_orders(fx)


# ====================================================================== a closing trade without a stop is not left for minutes
def test_a_closing_trade_that_has_no_stop_is_tried_again_every_15_seconds_however_often_it_failed(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit, fx.reject_algo = True, {"STOP_MARKET"}                                              # neither the exit nor a new stop goes through
    now, waits = T4, []
    for _ in range(8):
        tick(ex, now)
        nt = pd.Timestamp(ex.legs["1:BTC"]["next_try"])
        waits.append((nt - now).total_seconds())
        now = nt
    assert waits == [15] * 8 and ex.legs["1:BTC"]["protect"]["S"] == "MISSING" and ex.needs_look()
    since(ex, "1:BTC", 45)
    tick(ex, now)
    assert "PROTECTION COULD NOT BE RESTORED" in g.alerts()["1:BTC"]["text"] and "without a stop-loss for 4" in g.alerts()["1:BTC"]["text"]
    fx.reject_exit, fx.reject_algo = False, set()
    tick(ex, pd.Timestamp(ex.legs["1:BTC"]["next_try"]))
    assert not fx.positions and not ex.legs and ex.gaps["long"] == 1


def test_a_closing_trade_that_got_its_stop_back_keeps_the_slower_schedule(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    now, waits = T4, []
    for _ in range(6):
        tick(ex, now)
        nt = pd.Timestamp(ex.legs["1:BTC"]["next_try"])
        waits.append((nt - now).total_seconds())
        now = nt
    assert waits == [15, 30, 60, 120, 300, 300] and len(live_algos(fx)) == 1 and not ex.needs_look()


# ====================================================================== the monitor looks every 5 seconds while a trade has no stop
def bare(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: setattr(fx, "positions_error", True))
    assert ex.replace_stop(A, NEW, T0 + 2 * M, PRICE) == "unsure" and not a_stops(fx)
    return ex, fx, g


def test_only_a_trade_without_a_stop_asks_for_the_quick_look_and_only_for_five_minutes(tmp_path):
    ex, fx, g = running(tmp_path)
    assert not ex.needs_look()
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: setattr(fx, "positions_error", True))
    ex.replace_stop(A, NEW, T0 + 2 * M, PRICE)
    assert ex.needs_look()
    since(ex, A, exm.FAST_LOOK_S + 1)
    assert not ex.needs_look()                                                                          # a problem that lasts: every cycle, not a tight loop
    since(ex, A, 30)
    ex.frozen_sides = {POS}
    assert not ex.needs_look()                                                                          # nothing is sent on a frozen side anyway


def test_between_two_cycles_the_monitor_looks_at_a_trade_without_a_stop_and_does_nothing_else(tmp_path, monkeypatch):
    ex, fx, g = bare(tmp_path)
    m = Monitor(settings(execution_mode="demo", state_dir=tmp_path / "state"), feed=_NoFeed(), executor=ex, safety=g)
    assert m._watch_busy()
    fx.positions_error = False
    n = len(fx.requests)
    m._watch_look()
    (cid, a), = a_stops(fx).items()
    assert float(a["triggerPrice"]) == NEW and ex.legs[A]["protect"]["S"] == "NEW" and not m._watch_busy()
    assert writes(fx, n) == [("POST", ALGO)] and not [r for r in fx.requests[n:] if r[:2] == ("POST", ORDER)]


def test_the_loop_looks_every_few_seconds_while_a_trade_has_no_stop_and_not_otherwise(tmp_path, monkeypatch):
    ex, fx, g = bare(tmp_path)
    s = settings(execution_mode="demo", state_dir=tmp_path / "state")
    m = Monitor(s, feed=_NoFeed(), executor=ex, safety=g)
    monkeypatch.setattr(mon, "WATCH_LOOK_SECONDS", 0.05)
    object.__setattr__(s, "poll_seconds", 0.6) if hasattr(type(s), "__dataclass_fields__") else setattr(s, "poll_seconds", 0.6)
    looks, cycles, stop = [], [], threading.Event()
    monkeypatch.setattr(m, "cycle", lambda: (cycles.append(1), stop.set() if len(cycles) >= 2 else None))
    monkeypatch.setattr(m, "_watch_look", lambda: looks.append(time.monotonic()))
    m.run_forever(stop)
    assert len(cycles) == 2 and len(looks) >= 3                                                         # several looks inside one cycle
    looks.clear(), cycles.clear(), stop.clear()
    ex.legs[A].pop("uncovered_since")
    m.run_forever(stop)
    assert len(cycles) == 2 and not looks                                                               # every trade has its stop: no extra look


def test_a_failed_quick_look_is_shown_and_never_ends_the_loop(tmp_path, monkeypatch):
    ex, fx, g = bare(tmp_path)
    m = Monitor(settings(execution_mode="demo", state_dir=tmp_path / "state"), feed=_NoFeed(), executor=ex, safety=g)
    monkeypatch.setattr(ex, "retry_pending", lambda now: (_ for _ in ()).throw(RuntimeError("boom")))
    m._watch_look()
    assert "RuntimeError" in m.last_cycle_error


# ====================================================================== the time without a stop, when the program ends in between
def on_disk(ex, key):
    return json.loads(ex.legs_path.read_text(encoding="utf-8"))["legs"][key]


def test_the_time_of_the_cancel_is_on_disk_before_the_cancel_is_sent(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.crash = ("before", lambda m, p: (m, p) == ("DELETE", ALGO))
    t = time.time()
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + 2 * M, PRICE)
    d = on_disk(ex, A)
    assert d["replacing"]["stage"] == "planned" and t <= d["replacing"]["cancel_sent"] <= time.time() and t <= d["cancel_at"] <= time.time()


def test_a_stop_move_that_ended_right_after_the_cancel_counts_the_time_from_the_cancel_not_from_the_restart(tmp_path):
    ex, fx, g = running(tmp_path)
    fx.crash = ("after", lambda m, p: (m, p) == ("DELETE", ALGO))
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + 2 * M, PRICE)
    d = json.loads(ex.legs_path.read_text(encoding="utf-8"))
    d["legs"][A]["replacing"]["cancel_sent"] -= 40                                                      # the program was off for 40 seconds
    d["legs"][A]["cancel_at"] -= 40
    ex.legs_path.write_text(json.dumps(d), encoding="utf-8")
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.retry_pending(T0 + 3 * M)
    (cid, a), = a_stops(fx).items()
    assert float(a["triggerPrice"]) == NEW and ex2.gaps["count"] == 1 and ex2.gaps["last"]["seconds"] >= 40 and ex2.gaps["long"] == 1
    assert ex2.legs[A]["stop_moves"][-1]["uncovered_s"] >= 40 and events(g2, "stop-gap")


def test_an_exit_that_ended_between_the_cancel_and_the_sale_counts_the_time_without_a_stop(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.crash = None
    real = fx.handler

    def crash_after_cancel(req):
        resp = real(req)
        if req.method == "DELETE":
            raise Crash()
        return resp

    ex2, _, _ = rig(tmp_path, fx=fx)
    import httpx

    from src.live import orders as od
    ex2.client = od.OrderClient(settings(execution_mode="demo"), ex2.gate, transport=httpx.MockTransport(crash_after_cancel))
    with pytest.raises(Crash):
        tick(ex2, T4)
    d = json.loads(ex2.legs_path.read_text(encoding="utf-8"))
    assert d["legs"]["1:BTC"]["state"] == "CLOSING" and d["legs"]["1:BTC"]["cancel_at"] and not live_algos(fx)
    d["legs"]["1:BTC"]["cancel_at"] -= 50                                                               # the program was off for 50 seconds
    ex2.legs_path.write_text(json.dumps(d), encoding="utf-8")
    ex3, _, g3 = rig(tmp_path, fx=fx)
    ex3.resolve_unfinished_orders(T4 + SEC(50))
    ex3.retry_pending(T4 + SEC(50))
    assert not ex3.legs and not fx.positions and ex3.gaps["count"] == 1 and ex3.gaps["last"]["seconds"] >= 50 and events(g3, "stop-gap")


def test_a_normal_exit_is_not_counted_as_a_time_without_a_stop(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    tick(ex, T4)
    assert not ex.legs and ex.gaps["count"] == 0 and not events(g, "stop-gap")
