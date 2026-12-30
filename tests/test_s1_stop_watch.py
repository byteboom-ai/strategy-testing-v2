"""The time a trade has no stop-loss on Binance is measured, shown, alarmed, and acted on. Fake exchange, no network.

Moving a stop-loss means: cancel the old one, then place the new one. In between the trade has no stop on Binance. Normally that is under
two seconds. This file is about the cases where it is not, and about every other way a trade can be without a stop:
  * the time is counted from the confirmed cancel, kept on disk, and survives a restart;
  * after 10 seconds: a critical alert and no new trades;
  * after 60 seconds: the last resort (a stop for what Binance shows of the trade), and never an order while the state is unclear;
  * when the stop is back, or the trade is closed, the time is recorded; a long one is written into the safety events.
"""
import time

import pandas as pd
import pytest

from src.live import executor as exm
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_exit_recovery import POS, T4, tick
from tests.test_live_orders import ALGO, ORDER, T0, open_trade, rig
from tests.test_p1_shared_positions import M, run
from tests.test_p2_replace_stop import A, B, NEW, OLD, PRICE, Crash, a_stops, bad_position_read, close_orders, moved, q, setup, writes

FIRST = "S-1-BTC-L-26122210-V2"                      # trade A's first stop-loss


def stuck(tmp_path, broken):
    """Trade A's old stop is cancelled, and then something stops the new one from being placed: A has no stop-loss on Binance."""
    ex, fx, g = setup(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: broken(fx))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure" and ex.legs[A]["replacing"]["stage"] == "cancelled" and not a_stops(fx)
    return ex, fx, g


def part_gone(fx):
    """Somebody closed a part of the shared position on the exchange: Binance now shows less than the two trades own together."""
    fx.positions[POS] = round(fx.positions[POS] - 0.001, 8)


def new_stop_never_answered(fx):
    fx.on = (lambda m, p: (m, p) == ("POST", ALGO), lambda: fx.script.extend([("POST", ALGO, "timeout_processed")] + [("GET", ALGO, "timeout_unprocessed")] * 60))


def since(ex, key, seconds):
    """Pretend the trade has been without a stop-loss for this long already."""
    ex.legs[key]["uncovered_since"] = time.time() - seconds
    ex._save()


def b_is_untouched(ex, fx):
    b = fx.algos[ex.legs[B]["ids"]["S"]]
    assert b["algoStatus"] == "NEW" and float(b["quantity"]) == pytest.approx(q(ex, B)) and ex.legs[B]["protect"]["S"] == "NEW"


# ====================================================================== the normal case is measured
def test_a_normal_replacement_is_counted_with_its_time_and_the_count_survives_a_restart(tmp_path):
    ex, fx, g = setup(tmp_path)
    assert ex.gaps["count"] == 0 and ex.protection_view()["without_stop"] == []
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    v = ex.protection_view()
    assert v["gaps"] == 1 and v["long_gaps"] == 0 and 0 <= v["longest_gap_s"] < 5 and v["without_stop"] == [] and v["open_trades"] == 2
    assert v["last_gap"]["key"] == A and "moved" in v["last_gap"]["cause"] and "uncovered_since" not in ex.legs[A]
    assert ex.legs[A]["stop_moves"][-1]["uncovered_s"] == pytest.approx(v["last_gap"]["seconds"], abs=0.5)
    assert not g.halted() and not [e for e in g.events() if e["kind"] == "stop-gap"]                 # short: nothing to report
    ex2, _, _ = rig(tmp_path, fx=fx)
    assert ex2.protection_view()["gaps"] == 1 and ex2.summary()["protection"]["last_gap"]["key"] == A


def test_a_replacement_that_ended_before_the_cancel_was_never_without_a_stop(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.crash = ("before", lambda m, p: (m, p) == ("DELETE", ALGO))
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + M, PRICE)
    ex2, _, _ = rig(tmp_path, fx=fx)
    ex2.retry_pending(T0 + 2 * M)
    assert "uncovered_since" not in ex2.legs[A] and ex2.gaps["count"] == 0 and fx.algos[FIRST]["algoStatus"] == "NEW"


# ====================================================================== stuck without a stop: seen, timed, alarmed
def test_a_trade_without_a_stop_is_shown_at_once_with_the_time_it_has_lasted(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)
    (bare,) = ex.protection_view()["without_stop"]
    assert bare["key"] == A and 0 <= bare["seconds"] < 5
    row, other = (next(r for r in ex.open_rows({"BTC": PRICE}) if r["qty"] == ex.legs[k]["qty"]) for k in (A, B))     # (the two trades differ in size)
    assert row["without_stop_s"] is not None and not row["protected"] and "NO stop-loss" in row["alert"]
    assert other["without_stop_s"] is None and other["protected"]


def test_under_ten_seconds_nothing_new_is_said_and_after_ten_seconds_a_critical_alert_names_the_time_and_the_reason(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)
    n = len(fx.requests)
    ex.retry_pending(T0 + 2 * M)
    assert "NO STOP-LOSS on Binance for" not in ex.legs[A]["alert"]
    since(ex, A, 15)
    ex.retry_pending(T0 + 3 * M)
    text = g.alerts()[A]["text"]
    assert "NO STOP-LOSS on Binance for more than 10 seconds" in text and "could not be read" in text and text == ex.legs[A]["alert"]
    assert g.halted() and not writes(fx, n) and ex.legs[A]["state"] == "OPEN"                         # an alert, never a blind order
    b_is_untouched(ex, fx)


def test_when_binance_answers_again_the_stop_is_placed_the_alert_goes_and_the_long_time_is_on_record(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)
    since(ex, A, 15)
    ex.retry_pending(T0 + 2 * M)
    assert A in g.alerts()
    fx.positions_error = False
    ex.retry_pending(T0 + 3 * M)
    moved(ex, fx, q(ex, A))
    v = ex.protection_view()
    assert v["without_stop"] == [] and v["gaps"] == 1 and v["long_gaps"] == 1 and v["longest_gap_s"] >= 15
    assert "alert" not in ex.legs[A] and A not in g.alerts() and g.halted()                           # the halt itself stays for a person
    assert any(e["kind"] == "stop-gap" and A in e["text"] and "without a stop-loss" in e["text"] for e in g.events())
    b_is_untouched(ex, fx)


def test_the_time_without_a_stop_is_kept_across_a_restart(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)
    since(ex, A, 30)
    was = ex.legs[A]["uncovered_since"]
    ex2, _, g2 = rig(tmp_path, fx=fx)
    assert ex2.legs[A]["uncovered_since"] == was and ex2.protection_view()["without_stop"][0]["seconds"] >= 30
    ex2.retry_pending(T0 + 2 * M)
    assert "NO STOP-LOSS on Binance for more than 10 seconds" in ex2.legs[A]["alert"]


# ====================================================================== after a minute: the last resort
def test_after_a_minute_binance_showing_less_than_the_trade_gets_a_stop_for_what_is_there_and_never_for_more(tmp_path):
    ex, fx, g = stuck(tmp_path, part_gone)
    qa, n = q(ex, A), len(fx.requests)
    ex.retry_pending(T0 + 2 * M)
    assert not writes(fx, n) and not a_stops(fx)                                                      # inside the first minute: nothing, as before
    since(ex, A, 61)
    ex.retry_pending(T0 + 3 * M)
    assert writes(fx, n) == [("POST", ALGO)]
    (cid, a), = a_stops(fx).items()
    assert float(a["quantity"]) == pytest.approx(qa - 0.001) and float(a["triggerPrice"]) == NEW and a["positionSide"] == "LONG"
    assert sum(float(x["quantity"]) for x in fx.algos.values() if x["algoStatus"] == "NEW") <= fx.positions[POS] + 1e-9
    leg = ex.legs[A]
    assert leg["ids"]["S"] == cid and leg["protect"]["S"] == "NEW" and not leg.get("replacing") and "uncovered_since" not in leg
    assert "Binance shows only" in leg["alert"] and "protected again" in leg["alert"] and g.halted()  # the difference stays for a person
    assert ex.protection_view()["without_stop"] == [] and ex.protection_view()["long_gaps"] == 1
    b_is_untouched(ex, fx)
    ex.retry_pending(T0 + 4 * M)
    assert writes(fx, n) == [("POST", ALGO)]                                                          # once, not every cycle


def test_after_a_minute_a_stop_for_what_is_there_that_binance_refuses_ends_in_closing_that_trade_only(tmp_path):
    ex, fx, g = stuck(tmp_path, part_gone)
    qb = q(ex, B)
    since(ex, A, 61)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))
    ex.retry_pending(T0 + 2 * M)
    assert ex.legs.get(A) is None or ex.legs[A]["state"] == "CLOSING"
    assert all(r["newClientOrderId"].startswith("X-1-BTC-") for r in close_orders(fx)) and close_orders(fx)
    assert fx.positions[POS] + 1e-9 >= qb and float(ex.legs[B]["qty"]) == pytest.approx(qb)
    b_is_untouched(ex, fx)


@pytest.mark.parametrize("broken", [bad_position_read, new_stop_never_answered], ids=lambda f: f.__name__)
def test_after_a_minute_an_unclear_state_still_sends_no_order_and_the_alert_says_how_long(tmp_path, broken):
    ex, fx, g = stuck(tmp_path, broken) if broken is bad_position_read else setup(tmp_path)
    if broken is new_stop_never_answered:
        broken(fx)
        assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure" and ex.legs[A]["restoring"]["S"]
    n = len(fx.requests)
    since(ex, A, 130)
    ex.retry_pending(T0 + 4 * M)
    assert not writes(fx, n) and ex.legs[A]["state"] == "OPEN" and "replacing" in ex.legs[A]
    assert "NO STOP-LOSS on Binance for more than 2 minutes" in g.alerts()[A]["text"] and g.halted()
    b_is_untouched(ex, fx)
    fx.positions_error = False
    fx.script.clear()
    ex.retry_pending(T0 + 5 * M)                                                                      # Binance answers again: finished by itself
    moved(ex, fx, q(ex, A))
    assert not writes(fx, n)[1:] and ex.protection_view()["without_stop"] == [] and A not in g.alerts()


def test_a_coin_and_side_that_holds_something_unexplained_is_left_alone_by_the_watch_too(tmp_path):
    ex, fx, g = stuck(tmp_path, part_gone)
    ex.frozen_sides = {("BTCUSDT", "LONG")}
    since(ex, A, 300)
    n, alert = len(fx.requests), ex.legs[A]["alert"]
    ex.retry_pending(T0 + 9 * M)
    assert len(fx.requests) == n and ex.legs[A]["alert"] == alert and not a_stops(fx)


# ====================================================================== the other ways a trade can be without a stop
def test_a_stop_that_is_active_on_binance_while_the_record_says_it_was_only_sent_is_taken_over_without_an_order(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex.legs["1:BTC"]["protect"]["S"] = "SENT"                                                         # the program ended before the answer was stored
    ex._save()
    ex2, _, g2 = rig(tmp_path, fx=fx)
    n = len(fx.requests)
    ex2.retry_pending(T0 + M)
    assert ex2.legs["1:BTC"]["protect"]["S"] == "NEW" and not writes(fx, n) and not g2.halted()
    assert ex2.protection_view()["without_stop"] == [] and ex2.protection_view()["gaps"] == 1


def test_a_stop_that_somebody_cancelled_on_the_exchange_is_put_back_and_the_time_is_counted(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.algos[FIRST]["algoStatus"] = "CANCELED"
    run(ex, fx, T0 + 2 * M)
    (cid, a), = a_stops(fx).items()
    assert cid == "S1-1-BTC-L-26122210-V2" and float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == OLD
    v = ex.protection_view()
    assert v["gaps"] == 1 and "missing on Binance" in v["last_gap"]["cause"] and v["without_stop"] == []
    b_is_untouched(ex, fx)


def test_a_trade_that_is_closed_because_no_stop_could_be_placed_ends_its_time_without_a_stop(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "closed"
    v = ex.protection_view()
    assert v["gaps"] == 1 and v["last_gap"]["key"] == A and "closed" in v["last_gap"]["cause"] and v["without_stop"] == [] and v["open_trades"] == 1


def test_an_exit_that_failed_and_left_no_stop_is_shown_until_the_trade_is_closed(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit, fx.reject_algo = True, {"STOP_MARKET"}
    tick(ex, T4)
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "CLOSING" and leg["protect"]["S"] != "NEW" and "COULD NOT BE RESTORED" in leg["alert"]
    (bare,) = ex.protection_view()["without_stop"]
    assert bare["key"] == "1:BTC" and ex.open_rows({"BTC": 45000.0})[0]["without_stop_s"] is not None
    fx.reject_exit, fx.reject_algo = False, set()
    tick(ex, T4 + pd.Timedelta(seconds=16))
    assert "1:BTC" not in ex.legs and not fx.positions
    v = ex.protection_view()
    assert v["without_stop"] == [] and v["gaps"] == 1 and "closed" in v["last_gap"]["cause"]


def test_an_exit_that_failed_and_got_its_stop_back_is_not_shown_as_unprotected(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    tick(ex, T4)
    assert ex.legs["1:BTC"]["protect"]["S"] == "NEW" and ex.protection_view()["without_stop"] == [] and ex.protection_view()["gaps"] == 1


# ====================================================================== the dashboard
def test_the_dashboard_has_a_row_that_says_whether_every_open_trade_has_its_stop(tmp_path):
    ex, fx, g = stuck(tmp_path, bad_position_read)
    m = Monitor(settings(execution_mode="demo", state_dir=tmp_path / "state"), feed=_NoFeed(), executor=ex, safety=g)
    snap = m.build_snapshot()
    row = next(c for c in snap["connections"] if c["name"] == "Stop-loss protection")
    assert row["status"] == "blocked" and "NO STOP-LOSS on Binance" in row["detail"] and A in row["detail"]
    assert snap["execution"]["protection"]["without_stop"][0]["key"] == A
    fx.positions_error = False
    ex.retry_pending(T0 + 2 * M)
    row = next(c for c in m.build_snapshot()["connections"] if c["name"] == "Stop-loss protection")
    assert row["status"] == "connected" and "no open trade is without a stop-loss (2 open)" in row["detail"] and "1 time(s) without a stop so far" in row["detail"]


def test_the_limits_are_ten_seconds_for_the_alert_and_a_minute_for_the_last_resort():
    assert (exm.UNCOVERED_ALERT_S, exm.UNCOVERED_CLOSE_S) == (10.0, 60.0)
