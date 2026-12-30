"""Moving a stop-loss: the old one is cancelled FIRST, then the new one is placed (Binance cannot change a stop order).

Two trades (A = strategy 1, B = strategy 2) share one BTC long position. After EVERY request the fake exchange checks the two rules of this file:
  * the active stops never add up to more than the position that is really open;
  * trade B keeps its own stop, for exactly its own quantity, whatever happens to A.
"""
import json
import time

import pandas as pd
import pytest

from src.live import orders as od
from tests.test_live_exit_recovery import POS, two_legs
from tests.test_live_orders import ALGO, ORDER, T0, FakeExchange, rig, sig
from tests.test_p1_shared_positions import M, ON, books_agree, ms, run

A, B = "1:BTC", "2:BTC"
OLD, NEW, PRICE = 44260.0, 44600.0, 45000.0          # A's stop (1.5 x ATR under its fill), where it is moved to, the market
GAPS: list = []                                      # (seconds, requests) without a stop for A in the replacements that succeeded
POSITIONS = "/fapi/v3/positionRisk"


class Crash(BaseException):
    """The program ends at this very request."""


class Watch(FakeExchange):
    def __init__(self):
        super().__init__()
        self.guard, self.crash, self.on, self.gaps, self._open = None, None, None, [], None

    def stops(self):
        return {c: float(a["quantity"]) for c, a in self.algos.items() if a["algoStatus"] == "NEW"}

    def check(self):
        pos, stops = sum(self.positions.values()), self.stops()
        for side in ("LONG", "SHORT"):
            mine = sum(float(a["quantity"]) for a in self.algos.values() if a["algoStatus"] == "NEW" and a["positionSide"] == side)
            assert mine <= self.positions.get(("BTCUSDT", side), 0.0) + 1e-9, f"{side} stops {stops} are more than the position {self.positions}"
        if self.guard:
            assert stops.get(self.guard[0]) == pytest.approx(self.guard[1], abs=1e-9), "trade B lost its stop"
        if pos - sum(stops.values()) > 1e-9:
            self._open = self._open or [time.perf_counter(), -1]
            self._open[1] += 1
        elif self._open:
            self.gaps.append((time.perf_counter() - self._open[0], self._open[1]))
            self._open = None

    def handler(self, req):
        m, p = req.method, req.url.path
        for when in ("before", "after"):
            if when == "after":
                try:
                    if self.on and self.on[0](m, p):
                        fn, self.on = self.on[1], None
                        fn()
                    resp = super().handler(req)
                finally:
                    self.check()
            if self.crash and self.crash[0] == when and self.crash[1](m, p):
                self.crash = None
                raise Crash()
        return resp


def setup(tmp_path):
    ex, fx, g = two_legs(tmp_path, Watch())
    fx.guard = (ex.legs[B]["ids"]["S"], float(ex.legs[B]["qty"]))
    fx.check()
    fx.gaps.clear()                                                                              # (the moment between an entry and its first stop)
    return ex, fx, g


def q(ex, key):
    return float(ex.legs[key]["qty"])


def a_stops(fx):
    return {c: a for c, a in fx.algos.items() if a["algoStatus"] == "NEW" and "-1-BTC-" in c}


def writes(fx, since=0):
    return [(m, p) for m, p, _ in fx.requests[since:] if m in ("POST", "DELETE")]


def moved(ex, fx, qty):
    """A has exactly one stop: the new one, for its own quantity, at the new price; the old one is cancelled."""
    (cid, a), = a_stops(fx).items()
    assert cid[:3] in ("S1-", "S2-") and float(a["quantity"]) == pytest.approx(qty) and float(a["triggerPrice"]) == NEW
    assert fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] == "CANCELED"
    leg = ex.legs[A]
    assert leg["ids"]["S"] == cid and float(leg["sl_price"]) == NEW and not leg.get("replacing") and leg["protect"]["S"] == "NEW"
    assert ex.book.positions[A]["sl"] == NEW


def untouched(ex, fx, qty):
    (cid, a), = a_stops(fx).items()
    assert cid == "S-1-BTC-L-26122210-V2" and float(a["quantity"]) == pytest.approx(qty) and float(a["triggerPrice"]) == OLD
    assert float(ex.legs[A]["sl_price"]) == OLD and ex.book.positions[A]["sl"] == pytest.approx(OLD) and not ex.legs[A].get("replacing")


def restart(tmp_path, fx, now):
    ex, _, g = rig(tmp_path, fx=fx)
    ex.resolve_unfinished_orders(now)
    return ex, g


def only_a_was_sold(ex, fx, qa, qb):
    assert fx.positions[POS] == pytest.approx(qb) and A not in ex.legs and float(ex.legs[B]["qty"]) == pytest.approx(qb)
    t = ex.trades[-1]
    assert t["key"] == A and sum(float(c["qty"]) for c in t["closings"]) == pytest.approx(qa) and not a_stops(fx)


# ====================================================================== the normal case
def test_the_old_stop_is_cancelled_and_confirmed_gone_before_the_new_one_is_placed(tmp_path):
    ex, fx, g = setup(tmp_path)
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)]
    seq = [(m, p) for m, p, _ in fx.requests[n:]]
    cancel, place = seq.index(("DELETE", ALGO)), seq.index(("POST", ALGO))
    assert ("GET", ALGO) in seq[cancel + 1:place] and ("GET", ALGO) in seq[place + 1:]          # looked up after the cancel, and after the new one
    moved(ex, fx, q(ex, A))
    assert not g.halted() and len(fx.gaps) == 1 and ex.legs[A]["stop_moves"][-1]["new"] == "44600"
    GAPS.extend(fx.gaps)
    again, _ = restart(tmp_path, fx, T0 + 2 * M)                                                 # and it is all on disk
    moved(again, fx, q(again, A))


def test_a_short_trade_moves_its_stop_down(tmp_path):
    ex, fx, g = rig(tmp_path, fx=Watch())
    ex.step(T0, [sig(w=-1.0)], {"BTC": PRICE}, {}, prices_ok=True)
    fx.gaps.clear()
    old = float(ex.legs[A]["sl_price"])
    assert ex.replace_stop(A, old + 100, T0 + M, PRICE) == "refused" and ex.replace_stop(A, PRICE - 100, T0 + M, PRICE) == "refused"
    assert ex.replace_stop(A, old - 300, T0 + M, PRICE) == "replaced"
    (cid, a), = fx.stops().items()
    assert float(fx.algos[cid]["triggerPrice"]) == old - 300 and a == pytest.approx(q(ex, A)) and fx.algos[cid]["side"] == "BUY"
    GAPS.extend(fx.gaps)


@pytest.mark.parametrize("new, price", [(OLD, PRICE), (OLD - 0.1, PRICE), (44000.0, PRICE), (45100.0, PRICE), (PRICE, PRICE), (float("nan"), PRICE),
                                        (NEW, float("nan")), (NEW, None), ("x", PRICE), (0, PRICE), (-5, PRICE), (float("inf"), PRICE)])
def test_a_stop_is_never_loosened_removed_or_put_on_the_wrong_side_of_the_price(tmp_path, new, price):
    ex, fx, g = setup(tmp_path)
    n = len(fx.requests)
    assert ex.replace_stop(A, new, T0 + M, price) == "refused" and ex.replace_stop("7:BTC", NEW, T0 + M, PRICE) == "refused"
    assert len(fx.requests) == n and not g.halted()                                              # not even a question was sent
    untouched(ex, fx, q(ex, A))


def test_two_replacements_in_a_row_each_leave_exactly_one_stop(tmp_path):
    ex, fx, g = setup(tmp_path)
    for i, price in enumerate((44400.0, 44600.0, 44800.0)):
        assert ex.replace_stop(A, price, T0 + (i + 1) * M, PRICE) == "replaced"
        (cid, a), = a_stops(fx).items()
        assert cid.startswith(f"S{i + 1}-") and float(a["triggerPrice"]) == price and float(a["quantity"]) == pytest.approx(q(ex, A))
    assert ex.replace_stop(A, 44700.0, T0 + 5 * M, PRICE) == "refused"                           # back down: never
    GAPS.extend(fx.gaps)


# ====================================================================== 1. the cancel request times out
def test_cancel_timed_out_and_did_not_arrive_the_old_stop_stays_and_nothing_is_placed(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.script.append(("DELETE", ALGO, "timeout_unprocessed"))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "kept_old"
    seq = [(m, p) for m, p, _ in fx.requests[n:]]
    assert writes(fx, n) == [("DELETE", ALGO)] and ("GET", ALGO) in seq[seq.index(("DELETE", ALGO)) + 1:]      # it asked what the old stop is
    untouched(ex, fx, q(ex, A))
    assert ex.replace_stop(A, NEW, T0 + 2 * M, PRICE) == "replaced"                              # and it can simply be asked again
    moved(ex, fx, q(ex, A))


def test_cancel_timed_out_but_did_arrive_the_new_stop_follows_only_after_the_lookup(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.script.append(("DELETE", ALGO, "timeout_processed"))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    seq = [(m, p) for m, p, _ in fx.requests[n:]]
    assert ("GET", ALGO) in seq[seq.index(("DELETE", ALGO)) + 1:seq.index(("POST", ALGO))]
    moved(ex, fx, q(ex, A))


def test_cancel_timed_out_and_the_lookup_fails_too_nothing_is_placed_until_binance_answers(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO),
             lambda: fx.script.extend([("DELETE", ALGO, "timeout_processed"), ("GET", ALGO, "timeout_unprocessed"), ("GET", ALGO, "timeout_unprocessed")]))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    assert writes(fx, n) == [("DELETE", ALGO)] and g.halted() and "replacement stopped" in ex.legs[A]["alert"]
    assert ex.legs[A]["replacing"]["stage"] == "planned"
    assert ex.replace_stop(A, 44700.0, T0 + M, PRICE) == "refused"                               # no second one on top
    ex.retry_pending(T0 + 2 * M)                                                                 # next cycle: Binance answers "cancelled"
    moved(ex, fx, q(ex, A))
    assert not ex.legs[A].get("alert")


def test_a_cancel_that_arrives_late_after_all_is_repaired_at_the_old_price(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.script.append(("DELETE", ALGO, "timeout_unprocessed"))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "kept_old"
    fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] = "CANCELED"                                 # Binance carried it out later
    fx.check()
    run(ex, fx, T0 + 2 * M)
    (cid, a), = a_stops(fx).items()
    assert cid.startswith("S1-") and float(a["triggerPrice"]) == OLD and float(a["quantity"]) == pytest.approx(q(ex, A))


# ====================================================================== 2. + 3. the program ends in the middle
def test_crash_after_the_plan_was_written_and_before_the_cancel_the_old_stop_simply_stays(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.crash = ("before", lambda m, p: (m, p) == ("DELETE", ALGO))
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + M, PRICE)
    saved = json.loads((tmp_path / "state" / "exec" / "exec_legs.json").read_text(encoding="utf-8"))["legs"][A]["replacing"]
    assert saved["stage"] == "planned" and saved["new_price"] == "44600" and saved["old_price"] == "44260"
    n = len(fx.requests)
    ex2, g2 = restart(tmp_path, fx, T0 + 2 * M)
    run(ex2, fx, T0 + 2 * M)
    assert not writes(fx, n) and not g2.halted()
    untouched(ex2, fx, q(ex2, A))


@pytest.mark.parametrize("when, request_", [("after", ("DELETE", ALGO)), ("before", ("GET", POSITIONS)), ("before", ("POST", ALGO)),
                                            ("after", ("POST", ALGO)), ("after", ("GET", ALGO))],
                         ids=["cancel-answer-lost", "before-position-check", "before-new-stop", "new-stop-answer-lost", "before-confirmation"])
def test_crash_after_the_cancel_and_before_the_new_stop_is_confirmed_the_restart_finishes_it_once(tmp_path, when, request_):
    ex, fx, g = setup(tmp_path)
    cancelled = lambda: fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] == "CANCELED"            # noqa: E731
    fx.crash = (when, lambda m, p: (m, p) == request_ and (cancelled() or request_ == ("DELETE", ALGO)))
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + M, PRICE)
    assert cancelled()
    ex2, g2 = restart(tmp_path, fx, T0 + 2 * M)
    run(ex2, fx, T0 + 2 * M)
    moved(ex2, fx, q(ex2, A))
    assert len([c for c in fx.algos if "-1-BTC-" in c]) == 2                                     # the old one and ONE new one ever existed
    assert len(fx.posts(ORDER)) == 2                                                             # and no market order: only the two entries


def test_crash_in_the_gap_and_the_price_fell_through_the_new_level_meanwhile(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.crash = ("before", lambda m, p: (m, p) == ("POST", ALGO))
    with pytest.raises(Crash):
        ex.replace_stop(A, NEW, T0 + M, PRICE)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))                                       # "would trigger immediately"
    fx.price["BTCUSDT"] = 44500.0
    ex2, g2 = restart(tmp_path, fx, T0 + 2 * M)
    ex2.retry_pending(T0 + 2 * M)
    only_a_was_sold(ex2, fx, qa, qb)


# ====================================================================== 4. + 6. the new stop is refused or cannot be confirmed
def close_orders(fx):
    return [r for m, p, r in fx.requests if (m, p) == ("POST", ORDER) and r["newClientOrderId"].startswith("X")]


def test_new_stop_refused_only_trade_a_is_closed_for_exactly_its_own_quantity(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "closed"
    (x,) = close_orders(fx)
    assert float(x["quantity"]) == pytest.approx(qa) and x["newClientOrderId"].startswith("X-1-BTC-")
    only_a_was_sold(ex, fx, qa, qb)
    assert ex.trades[-1]["reason"] == "protection_failed" and A not in ex.book.positions and B in ex.book.positions


def test_new_stop_accepted_but_binance_does_not_know_it_afterwards_trade_a_is_closed(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.on = (lambda m, p: (m, p) == ("GET", ALGO) and any(c.startswith("S1-") for c in fx.algos),
             lambda: [fx.algos.pop(c) for c in list(fx.algos) if c.startswith("S1-")])
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "closed"
    (x,) = close_orders(fx)
    assert float(x["quantity"]) == pytest.approx(qa)
    only_a_was_sold(ex, fx, qa, qb)


def test_new_stop_sent_without_any_answer_nothing_else_is_sent_until_it_is_known(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("POST", ALGO),
             lambda: fx.script.extend([("POST", ALGO, "timeout_processed")] + [("GET", ALGO, "timeout_unprocessed")] * 12))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)] and g.halted() and "does not say whether it exists" in ex.legs[A]["alert"]
    fx.script.clear()
    ex.retry_pending(T0 + 2 * M)                                                                 # Binance answers again: it is there, taken over
    moved(ex, fx, q(ex, A))
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)]


def test_the_fallback_close_is_refused_too_a_gets_a_stop_for_its_own_quantity_and_is_closed_later(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))
    fx.reject_exit_count = 1
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "closing"
    (cid, a), = a_stops(fx).items()
    assert float(a["quantity"]) == pytest.approx(qa) and g.halted() and fx.positions[POS] == pytest.approx(qa + qb)
    ex.retry_pending(T0 + 2 * M)
    assert all(float(x["quantity"]) == pytest.approx(qa) for x in close_orders(fx))
    only_a_was_sold(ex, fx, qa, qb)


def test_the_fallback_close_fills_only_in_part_the_rest_of_a_is_closed_and_never_more(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.script.append(("POST", ALGO, ("http", 400, -2021)))
    fx.exit_partial = 0.5
    ex.replace_stop(A, NEW, T0 + M, PRICE)
    for i in range(4):
        fx.check()
        ex.retry_pending(T0 + (2 + i) * M)
    assert sum(float(fx.by_id[i]["executedQty"]) for i in fx.by_id if fx.by_id[i].get("clientOrderId", "").startswith("X")) == pytest.approx(qa)
    only_a_was_sold(ex, fx, qa, qb)


# ====================================================================== 5. the old stop fires (in part) during the replacement
@pytest.mark.parametrize("part", [0.25, 0.5, 1.0])
def test_old_stop_fires_while_it_is_being_cancelled_it_is_booked_once_and_no_new_stop_is_placed(tmp_path, part):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.now_ms = ms(T0 + M)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: fx.trigger("S-1-BTC-L-26122210-V2", part=part))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "stopped"
    assert ("POST", ALGO) not in writes(fx, n)
    only_a_was_sold(ex, fx, qa, qb)
    t = ex.trades[-1]
    by_stop = sum(float(c["qty"]) for c in t["closings"] if c["id"].startswith("S-"))
    assert t["reason"] == "sl" and 0 < by_stop == pytest.approx(qa * part, abs=1.01e-4)
    rest = close_orders(fx)
    assert (not rest) if part == 1.0 else float(rest[0]["quantity"]) == pytest.approx(qa - by_stop)


def test_old_stop_fired_in_part_just_before_the_replacement_was_asked_for(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.trigger("S-1-BTC-L-26122210-V2", part=0.5)
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "stopped"
    assert not [w for w in writes(fx, n) if w[1] == ALGO]
    only_a_was_sold(ex, fx, qa, qb)


def test_old_stop_fired_and_its_order_is_still_working_nothing_is_sent_until_it_is_final(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.stop_order_working = True
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: fx.trigger("S-1-BTC-L-26122210-V2", part=0.5))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    ex.retry_pending(T0 + 2 * M)
    assert writes(fx, n) == [("DELETE", ALGO)] and A in ex.legs                                  # still only the cancel attempt
    fx.stop_order_working = False
    ex.retry_pending(T0 + 3 * M)
    only_a_was_sold(ex, fx, qa, qb)


def test_new_stop_fires_in_part_right_after_it_was_placed(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.on = (lambda m, p: (m, p) == ("GET", ALGO) and any(c.startswith("S1-") for c in fx.algos),
             lambda: fx.trigger(next(c for c in fx.algos if c.startswith("S1-")), part=0.5))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "stopped"
    only_a_was_sold(ex, fx, qa, qb)
    assert len([1 for m, p, r in fx.requests if (m, p) == ("POST", ALGO)]) == 3                  # two first stops and ONE new one


# ====================================================================== 7. unclear or inconsistent state: no order, an alert
def bad_position_read(fx):
    fx.positions_error = True


def position_too_small(fx):
    fx.positions[POS] = round(fx.positions[POS] - 0.004, 8)
    fx.guard = None                                                                              # (this is the broken situation itself)


def stop_has_another_size(fx):
    fx.algos["S-1-BTC-L-26122210-V2"]["quantity"] = "0.0100"


def status_word_nobody_knows(fx):
    fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] = "REVIEWING"


def stop_lookup_fails(fx):
    fx.script += [("GET", ALGO, ("http", 500, -1000))] * 3


@pytest.mark.parametrize("broken", [bad_position_read, position_too_small, stop_has_another_size, status_word_nobody_knows, stop_lookup_fails],
                         ids=lambda f: f.__name__)
def test_an_unclear_state_before_the_start_touches_nothing_and_tells_a_person(tmp_path, broken):
    ex, fx, g = setup(tmp_path)
    check, fx.check = fx.check, lambda: None                                                     # (the broken state is not a state of ours)
    broken(fx)
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    assert not writes(fx, n) and g.halted() and "replacement stopped" in ex.legs[A]["alert"] and not ex.legs[A].get("replacing")
    assert fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] != "CANCELED" and float(ex.legs[A]["sl_price"]) == OLD
    assert fx.algos[ex.legs[B]["ids"]["S"]]["algoStatus"] == "NEW"


@pytest.mark.parametrize("broken", [bad_position_read, position_too_small], ids=lambda f: f.__name__)
def test_an_unclear_position_in_the_gap_sends_no_order_and_says_that_a_has_no_stop(tmp_path, broken):
    ex, fx, g = setup(tmp_path)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: broken(fx))
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    assert writes(fx, n) == [("DELETE", ALGO)] and g.halted() and "NO stop-loss" in ex.legs[A]["alert"]
    ex.retry_pending(T0 + 2 * M)
    assert writes(fx, n) == [("DELETE", ALGO)]                                                   # still nothing, as long as it is unclear
    if broken is bad_position_read:
        fx.positions_error = False
        ex.retry_pending(T0 + 3 * M)                                                             # readable again: the new stop follows at once
        moved(ex, fx, q(ex, A))


def test_the_whole_position_is_gone_in_the_gap_no_stop_is_placed_for_something_that_is_not_there(tmp_path):
    ex, fx, g = rig(tmp_path, fx=Watch())
    ex.step(T0, [sig()], {"BTC": PRICE}, {}, prices_ok=True)
    fx.on = (lambda m, p: (m, p) == ("DELETE", ALGO), lambda: fx.positions.clear())
    n = len(fx.requests)
    assert ex.replace_stop(A, NEW, T0 + 5 * M, PRICE) == "unsure"
    assert writes(fx, n) == [("DELETE", ALGO)] and g.halted() and ex.legs[A]["state"] == "UNEXPLAINED" and not fx.stops()


# ====================================================================== afterwards everything still works and adds up
def test_after_a_replacement_the_new_stop_fires_and_the_other_trade_and_the_accounts_are_right(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    fx.now_ms = ms(T0 + 3 * M)
    fx.trigger(ex.legs[A]["ids"]["S"])
    run(ex, fx, T0 + 4 * M)
    only_a_was_sold(ex, fx, qa, qb)
    assert ex.trades[-1]["reason"] == "sl" and ex.trades[-1]["exit_price"] == pytest.approx(NEW) and float(ex.trades[-1]["sl"]) == NEW
    fx.guard = None
    run(ex, fx, T0 + pd.Timedelta(hours=5), [sig(sid=2, w=0.0, was=0.5)])
    books_agree(ex, fx)


def test_zz_the_time_without_a_stop_in_the_replacements_that_succeeded():
    assert len(GAPS) >= 5
    worst = max(GAPS)
    print(f"\nREPLACEMENTS {len(GAPS)}  longest time without a stop {worst[0] * 1000:.1f} ms  most requests in that time {max(n for _, n in GAPS)}")
    assert max(n for _, n in GAPS) == 2                                                          # between the cancel and the new stop: "did it fire?", "is the position there?"
