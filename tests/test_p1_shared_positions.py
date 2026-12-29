"""Phase 1: several strategies share ONE Binance position. Whatever happens to one trade (its stop fires, fires twice, fires only in part, fires while we
cancel it, is lost, is answered with something unknown ...) must never sell or re-protect a quantity that belongs to another trade.
Everything runs against the stateful fake exchange, which sells from the shared position without knowing who owns what - like Binance."""
import pandas as pd
import pytest

from src.live import safety as sf
from tests.test_live_exit_recovery import POS, SEC, T4, exit_posts, live_algos, two_legs
from tests.test_live_orders import ALGO, ORDER, T0, open_trade, rig, sig

M = pd.Timedelta(minutes=1)
ms = lambda t: int(pd.Timestamp(t).timestamp() * 1000)      # noqa: E731
S1, S2 = "S-1-BTC-L-26122210-V2", "S-2-BTC-L-26122210-V2"
ON = [sig(sid=1), sig(sid=2, w=0.5)]


def qty(ex, key):
    return float(ex.legs[key]["qty"])


def run(ex, fx, now, sigs=None, price=45000.0):
    """One full cycle of the program: the bot's step, then a comparison with what Binance shows at that moment."""
    fx.now_ms = ms(now)
    ex.step(now, sigs or ON, {"BTC": price}, {}, prices_ok=True)
    return ex.reconcile_and_repair(fx.state(), now)


def safe(ex, fx, keys=None):
    """The rule of this phase: what Binance holds is exactly what our open trades own, and no stop is larger than its own trade."""
    own = {k: float(ex._leg_qty(g)) for k, g in ex.legs.items()}
    assert fx.positions.get(POS, 0.0) == pytest.approx(sum(own.values()), abs=1e-9)
    for k, g in ex.legs.items():
        mine = [a for c, a in fx.algos.items() if a["algoStatus"] == "NEW" and c.split("-", 1)[1] == g["ids"]["E"][2:]]
        assert len(mine) == 1 and float(mine[0]["quantity"]) == pytest.approx(own[k], abs=1e-9), k
    assert len(live_algos(fx)) == len(ex.legs)
    assert keys is None or sorted(ex.legs) == sorted(keys)


def books_agree(ex, fx, start=5000.0):
    """When everything is closed, our own records add up to exactly what happened in the account: nothing missing, nothing counted twice."""
    assert not fx.positions and not ex.legs
    assert sum(t["net_pnl"] for t in ex.trades) == pytest.approx(fx.wallet - start, abs=2e-5 * max(len(ex.trades), 1))
    realized = sum(float(r["realizedPnl"]) for rows in fx.trades.values() for r in rows)
    assert sum(t["gross_pnl"] for t in ex.trades) == pytest.approx(realized, abs=1e-4)


# ====================================================================== one stop fires, the other trade is untouched
@pytest.mark.parametrize("seen_by", ["comparison", "price"])
def test_when_one_stop_fires_only_that_trade_ends_and_nothing_is_sent(tmp_path, seen_by):
    ex, fx, g = two_legs(tmp_path)
    q2, sent = qty(ex, "2:BTC"), len(fx.writes())
    fx.now_ms = ms(T0 + 7 * M)
    fx.trigger(S1)
    if seen_by == "comparison":
        ex.reconcile_and_repair(fx.state(), T0 + 8 * M)
    else:
        ex.step(T0 + 8 * M, [sig(sid=1), sig(sid=2, w=0.5, atr=5000.0)], {"BTC": 45000.0}, {}, prices_ok=True)
        ex.reconcile_and_repair(fx.state(), T0 + 8 * M)
    assert len(fx.writes()) == sent                                              # no new stop, no market order, no cancel
    safe(ex, fx, ["2:BTC"])
    assert fx.positions[POS] == pytest.approx(q2) and fx.algos[S2]["algoStatus"] == "NEW" and ex.legs["2:BTC"]["ids"]["S"] == S2
    t = ex.trades[-1]
    assert t["key"] == "1:BTC" and t["reason"] == "sl" and t["closed_by"] == "exchange order" and pd.Timestamp(t["time"]) == T0 + 7 * M
    assert "1:BTC" not in ex.book.positions and "2:BTC" in ex.book.positions and g.halted() is None


def test_a_stop_that_fired_is_never_put_back_even_when_binance_still_shows_the_old_position(tmp_path, monkeypatch):
    """The Version 1 problem: 'stop is not in the list, the position is there' was read as 'the stop is missing'."""
    monkeypatch.setattr(sf, "AUTO_RESUME_AFTER_S", 0)                              # (the guard measures this waiting time with the real clock)
    ex, fx, g = two_legs(tmp_path)
    old = dict(fx.positions)
    placed = len(fx.posts(ALGO))
    fx.trigger(S1)
    stale = dict(fx.state(), positions=old)                                       # the fired stop is gone from the list, the position is not updated yet
    ex.reconcile_and_repair(stale, T0 + SEC(20))
    assert g.halted() is None                                                     # one late reading is normal
    for i in range(4):
        ex.reconcile_and_repair(stale, T0 + (1 + i) * M)
    assert len(fx.posts(ALGO)) == placed and len(exit_posts(fx)) == 0 and len(ex.trades) == 1
    assert g.halted()["source"] == "reconcile"                                    # minutes of a wrong size: new entries stop, and still nothing is sent
    for i in range(5):
        ex.reconcile_and_repair(fx.state(), T0 + (6 + i) * M)
    assert g.halted() is None                                                     # Binance shows the right size again: that halt clears itself
    safe(ex, fx, ["2:BTC"])


def test_repeated_stop_events_and_restarts_book_the_stop_exactly_once(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1, sent = qty(ex, "1:BTC"), len(fx.writes())
    fx.now_ms = ms(T0 + M)
    fx.trigger(S1)
    for i in range(5):
        run(ex, fx, T0 + (2 + i) * M)
    for i in range(3):
        ex, _, g = rig(tmp_path, fx=fx)
        ex.resolve_unfinished_orders(T0 + (10 + i) * M)
        run(ex, fx, T0 + (10 + i) * M)
    assert len(fx.writes()) == sent and g.halted() is None
    assert len([t for t in ex.trades if t["key"] == "1:BTC"]) == 1 and float(ex.trades[0]["qty"]) == pytest.approx(q1)
    safe(ex, fx, ["2:BTC"])


def test_settling_the_same_stop_twice_changes_nothing(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    leg = ex.legs["1:BTC"]
    fx.trigger(S1, part=0.5)
    assert ex._settle_stop(leg, T0 + M) == "settled"
    left = ex._leg_qty(leg)
    for _ in range(4):
        assert ex._settle_stop(leg, T0 + M) == "settled"
    assert ex._leg_qty(leg) == left and len(leg["stop_fills"]) == 1


def test_both_stops_firing_together_gives_two_exact_records(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.now_ms = ms(T0 + M)
    fx.trigger(S1)
    fx.trigger(S2)
    run(ex, fx, T0 + 2 * M)
    assert sorted(t["key"] for t in ex.trades) == ["1:BTC", "2:BTC"] and all(t["reason"] == "sl" and t["pnl_source"] == "fills" for t in ex.trades)
    assert len(exit_posts(fx)) == 0 and g.halted() is None
    books_agree(ex, fx)


def test_a_stop_that_fired_while_the_program_was_off_is_booked_and_the_other_trade_keeps_its_own_stop(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.now_ms = ms(T0 + 30 * M)
    fx.trigger(S2)
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T0 + 90 * M)
    run(ex2, fx, T0 + 90 * M, [sig(sid=1, fresh=False), sig(sid=2, w=0.5, fresh=False)])
    safe(ex2, fx, ["1:BTC"])
    t = ex2.trades[-1]
    assert t["key"] == "2:BTC" and pd.Timestamp(t["time"]) == T0 + 30 * M and t["hold_hours"] == pytest.approx(0.5) and g2.halted() is None


def test_the_other_trade_can_still_be_closed_normally_after_the_stop_of_the_first(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q2 = qty(ex, "2:BTC")
    fx.trigger(S1)
    run(ex, fx, T4, [sig(sid=1, fresh=False), sig(sid=2, w=0.0, was=0.5)])           # the exit is decided before the stop of the other one is booked
    assert [float(r[2]["quantity"]) for r in exit_posts(fx)] == [pytest.approx(q2)]
    assert {t["key"]: t["reason"] for t in ex.trades} == {"1:BTC": "sl", "2:BTC": "signal"} and g.halted() is None
    books_agree(ex, fx)


# ====================================================================== partial fills of the stop
@pytest.mark.parametrize("part", [0.5, 0.9, 0.0])
def test_a_stop_that_sold_only_a_part_closes_exactly_the_rest_of_its_own_trade(tmp_path, part):
    ex, fx, g = two_legs(tmp_path)
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")
    fx.trigger(S1, part=part)
    sold = q1 + q2 - fx.positions[POS]
    run(ex, fx, T0 + M)
    assert [float(r[2]["quantity"]) for r in exit_posts(fx)] == [pytest.approx(q1 - sold)]          # the rest of trade 1, not one unit more
    safe(ex, fx, ["2:BTC"])
    assert fx.positions[POS] == pytest.approx(q2) and fx.algos[S2]["algoStatus"] == "NEW"
    t = ex.trades[-1]
    assert t["key"] == "1:BTC" and t["reason"] == "sl" and float(t["qty"]) == pytest.approx(q1) and t["pnl_source"] == "fills"
    assert sum(float(c["qty"]) for c in t["closings"]) == pytest.approx(q1)
    run(ex, fx, T4, [sig(sid=1, fresh=False), sig(sid=2, w=0.0, was=0.5)])
    books_agree(ex, fx)


def test_a_stop_order_that_is_still_filling_blocks_every_order_on_that_position_until_it_is_final(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.stop_order_working = True
    fx.trigger(S1)
    sent = len(fx.writes())
    now = T4
    run(ex, fx, now, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, was=0.5)])                # both want to close now
    assert len(fx.posts(ORDER)) == 2 and len(fx.posts(ALGO)) == 2                     # only the two entries and their two stops: nothing new was sent
    assert not ex.trades
    fx.stop_order_working = False
    for i in range(1, 5):
        run(ex, fx, now + i * M, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, was=0.5)])
    assert len(exit_posts(fx)) == 1 and sent <= len(fx.writes())
    books_agree(ex, fx)


# ====================================================================== answers we do not know
@pytest.mark.parametrize("status", ["TRIGGERING", "SOMETHING_NEW"])
def test_an_unclear_stop_status_sends_nothing_and_is_reported_after_a_minute(tmp_path, status):
    ex, fx, g = two_legs(tmp_path)
    sent = len(fx.writes())
    fx.trigger(S1, status=status)
    fx.algos[S1]["actualOrderId"] = ""                                            # Binance does not name the real order yet
    run(ex, fx, T0 + M)
    assert len(fx.writes()) == sent and not ex.trades and "1:BTC" in ex.legs and not g.alerts()
    run(ex, fx, T0 + 3 * M)
    assert len(fx.writes()) == sent and "1:BTC" in g.alerts() and g.halted()       # nothing is guessed, a person knows
    fx.algos[S1].update(algoStatus="TRIGGERED", actualOrderId=str(max(fx.by_id)))
    run(ex, fx, T0 + 4 * M)
    assert len(fx.writes()) == sent and ex.trades[-1]["key"] == "1:BTC" and "1:BTC" not in g.alerts()
    safe(ex, fx, ["2:BTC"])


def test_an_order_record_that_is_gone_is_replaced_by_the_fills(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.order_lookup_gone = True
    fx.trigger(S1)
    run(ex, fx, T0 + M)
    assert ex.trades[-1]["key"] == "1:BTC" and ex.trades[-1]["pnl_source"] == "fills"
    safe(ex, fx, ["2:BTC"])


def test_binance_not_answering_about_a_stop_never_leads_to_a_second_one(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    placed = len(fx.posts(ALGO))
    fx.trigger(S1)
    fx.script = [("GET", ALGO, ("http", 500, -1000))] * 50
    for i in range(3):
        run(ex, fx, T0 + (1 + i) * M)
    assert len(fx.posts(ALGO)) == placed and not exit_posts(fx) and not ex.trades
    fx.script = []
    run(ex, fx, T0 + 5 * M)
    safe(ex, fx, ["2:BTC"])


# ====================================================================== the stop fires while we are cancelling it
@pytest.mark.parametrize("part", [1.0, 0.4])
def test_a_stop_that_fires_during_our_exit_is_not_sold_a_second_time(tmp_path, part):
    ex, fx, g = two_legs(tmp_path)
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")

    def fires_first(req):
        if req.method == "DELETE" and fx.algos[S1]["algoStatus"] == "NEW":
            fx.trigger(S1, part=part)

    fx.before = fires_first
    run(ex, fx, T4, [sig(sid=1, w=0.0), sig(sid=2, w=0.5)])
    run(ex, fx, T4 + M, [sig(sid=1, w=0.0), sig(sid=2, w=0.5)])
    sold = sum(float(r[2]["quantity"]) for r in exit_posts(fx))
    assert sold == pytest.approx(0.0 if part == 1.0 else q1 - round(q1 * part, 4), abs=1e-9)
    assert fx.positions[POS] == pytest.approx(q2)
    safe(ex, fx, ["2:BTC"])
    assert ex.trades[-1]["reason"] == "sl"                                        # the stop sold first, whatever the bot was about to do


def test_a_stop_that_sold_before_the_24_hour_exit_is_recorded_as_a_stop_loss(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.now_ms = ms(T0 + pd.Timedelta(hours=23, minutes=59))
    fx.trigger(S1)
    ex.step(T0 + pd.Timedelta(hours=24), [sig()], {"BTC": 45000.0}, {}, prices_ok=True)
    assert not exit_posts(fx) and ex.trades[-1]["reason"] == "sl" and ex.trades[-1]["closed_by"] == "exchange order"


# ====================================================================== a stop that is really missing
def test_a_stop_cancelled_by_hand_is_replaced_once_with_its_own_size(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1 = qty(ex, "1:BTC")
    fx.algos[S1]["algoStatus"] = "CANCELED"
    for i in range(3):
        run(ex, fx, T0 + (1 + i) * M)
    new = ex.legs["1:BTC"]["ids"]["S"]
    assert new.startswith("S1-1-") and float(fx.algos[new]["quantity"]) == pytest.approx(q1) and len(fx.posts(ALGO)) == 3
    assert fx.algos[new]["triggerPrice"] == fx.algos[S1]["triggerPrice"] and not exit_posts(fx) and g.halted() is None
    safe(ex, fx, ["1:BTC", "2:BTC"])


def test_a_missing_stop_that_binance_refuses_closes_only_that_trade(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1 = qty(ex, "1:BTC")
    fx.algos[S1]["algoStatus"] = "CANCELED"
    fx.reject_algo = {"STOP_MARKET"}
    run(ex, fx, T0 + M)
    assert [float(r[2]["quantity"]) for r in exit_posts(fx)] == [pytest.approx(q1)] and g.halted()["source"] == "protection"
    assert ex.trades[-1]["key"] == "1:BTC" and ex.trades[-1]["reason"] == "protection_failed"
    safe(ex, fx, ["2:BTC"])


@pytest.mark.parametrize("extra,recorded", [(0.0, True), (0.01, True), (0.0, False)])
def test_a_leftover_stop_is_cancelled_only_when_it_is_ours_and_the_whole_position_is_explained(tmp_path, extra, recorded):
    ex, fx, g = open_trade(tmp_path)
    stray = "S-7-BTC-L-26122209-V2"
    fx.algos[stray] = dict(fx.algos[S1], clientAlgoId=stray, algoId=77)
    if recorded:
        ex.journal.add(dict(ex.journal.get(S1), client_id=stray))
    fx.positions[POS] = round(fx.positions[POS] + extra, 8)
    ex.reconcile_and_repair(fx.state(), T0 + M)
    ours = recorded and not extra
    assert fx.algos[stray]["algoStatus"] == ("CANCELED" if ours else "NEW") and fx.algos[S1]["algoStatus"] == "NEW"
    assert bool(g.halted()) != ours                                               # something unexplained is there: a person decides


# ====================================================================== records are never overwritten
def test_a_new_entry_waits_until_the_old_trade_of_that_strategy_is_really_finished(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    run(ex, fx, T0 + pd.Timedelta(hours=24), [sig()])                              # the 24h exit is refused: this trade is still open
    old = ex.legs["1:BTC"]["ids"]["E"]
    run(ex, fx, T0 + pd.Timedelta(hours=25), [sig()])                              # a new hour, the signal is still on
    assert ex.legs["1:BTC"]["ids"]["E"] == old and len([r for r in fx.posts(ORDER) if r[2]["side"] == "BUY"]) == 1
    fx.reject_exit = False
    run(ex, fx, T0 + pd.Timedelta(hours=26), [sig(fresh=False)])
    assert len(ex.trades) == 1 and ex.trades[0]["trade_id"] == old
    books_agree(ex, fx)


def test_an_exit_whose_answer_was_lost_gets_no_new_stop_on_a_shared_position(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q2 = qty(ex, "2:BTC")
    fx.script = [("POST", ORDER, "timeout_processed")] + [("GET", ORDER, ("http", 500, -1000))] * 5
    placed = len(fx.posts(ALGO))
    run(ex, fx, T4, [sig(sid=1, w=0.0), sig(sid=2, w=0.5)])
    assert len(fx.posts(ALGO)) == placed and fx.positions[POS] == pytest.approx(q2) and live_algos(fx) == {S2}
    fx.script = []
    run(ex, fx, T4 + M, [sig(sid=1, fresh=False), sig(sid=2, w=0.5)])
    assert len(exit_posts(fx)) == 1 and ex.trades[-1]["key"] == "1:BTC"
    safe(ex, fx, ["2:BTC"])


@pytest.mark.parametrize("body, meaning", [
    (dict(algoStatus="TRIGGERED"), "triggered"), (dict(algoStatus="FINISHED", actualOrderId=""), "triggered"),      # the word alone is enough
    (dict(algoStatus="NEW", actualOrderId="77"), "triggered"), (dict(algoStatus="CANCELED", actualOrderId=77), "triggered"),   # so is the order it made
    (dict(algoStatus="NEW", actualOrderId="0"), "open"), (dict(algoStatus="CANCELED", actualOrderId=""), "cancelled"),
    (dict(algoStatus="A_NEW_WORD"), "unknown"), ({}, "unknown")])
def test_what_an_answer_about_a_stop_means(body, meaning):
    from src.live.executor import _algo_status
    assert _algo_status(body) == meaning
