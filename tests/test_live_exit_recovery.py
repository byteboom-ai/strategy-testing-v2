"""Exit failures, restored protection (fresh client ids), partial exits, lost answers, restarts and shared positions.
Everything runs against the stateful fake exchange; nothing touches the network."""
import pandas as pd
import pytest

from src.live import orders as od
from src.live import safety as sf
from tests.test_live_orders import ALGO, ORDER, T0, FakeExchange, open_trade, rig, sig

POS = ("BTCUSDT", "LONG")
T4 = T0 + pd.Timedelta(hours=4)
SEC = lambda n: pd.Timedelta(seconds=n)  # noqa: E731


def tick(ex, now, *signals):
    ex.step(now, list(signals) or [sig(w=0.0)], {"BTC": 45000.0}, {}, prices_ok=True)


def exit_posts(fx):
    return [r for r in fx.posts(ORDER) if r[2]["side"] == "SELL"]


def live_algos(fx):
    return {c for c, a in fx.algos.items() if a["algoStatus"] == "NEW"}


def two_legs(tmp_path, fx=None):
    ex, fx, g = rig(tmp_path, fx=fx)
    ex.step(T0, [sig(sid=1), sig(sid=2, w=0.5)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert sorted(ex.legs) == ["1:BTC", "2:BTC"]
    return ex, fx, g


# ---------------------------------------------------------------------- exit rejected, protection restored, controlled retries
def test_a_rejected_exit_restores_stop_and_target_with_fresh_ids_keeps_the_halt_and_retries_on_a_schedule(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    q = float(ex.legs["1:BTC"]["qty"])
    fx.reject_exit = True
    tick(ex, T4)
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "CLOSING" and fx.positions[POS] == pytest.approx(q)
    assert leg["ids"]["S"] == "S1-1-BTC-L-26122210" and leg["ids"]["T"] == "T1-1-BTC-L-26122210"      # fresh ids, never the old ones
    assert live_algos(fx) == {leg["ids"]["S"], leg["ids"]["T"]}
    assert fx.algos["S-1-BTC-L-26122210"]["algoStatus"] == "CANCELED" and fx.algos["T-1-BTC-L-26122210"]["algoStatus"] == "CANCELED"
    assert all(float(fx.algos[c]["quantity"]) == pytest.approx(q) for c in live_algos(fx))
    assert leg["protect"] == dict(S="NEW", T="NEW")
    assert g.halted()["source"] == "exit-failed"
    assert "CRITICAL" in g.alerts()["1:BTC"]["text"] and "active again" in g.alerts()["1:BTC"]["text"]
    assert ex.open_rows({"BTC": 45000.0})[0]["alert"] and ex.open_rows({"BTC": 45000.0})[0]["protected"]
    n = len(exit_posts(fx))
    for s in (1, 5, 14):                                                                  # inside the retry window: nothing is sent
        tick(ex, T4 + SEC(s))
    assert len(exit_posts(fx)) == n
    fx.reject_exit = False
    tick(ex, T4 + SEC(16))
    assert not fx.positions and "1:BTC" not in ex.legs and not live_algos(fx)
    t = ex.trades[-1]
    assert t["pnl_source"] == "fills" and t["qty"] == f"{q:g}" or float(t["qty"]) == pytest.approx(q)
    assert g.alerts() == {} and g.halted()                                                # alert resolved; the halt stays for a person


def test_retries_are_spaced_never_abandoned_and_each_exit_attempt_has_its_own_id(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    now, gaps = T4, []
    for _ in range(9):                                                                    # far past the old limit of 5 attempts
        tick(ex, now)
        nt = pd.Timestamp(ex.legs["1:BTC"]["next_try"])
        gaps.append((nt - now).total_seconds())
        now = nt
    assert gaps == [15, 30, 60, 120, 300, 300, 300, 300, 300]
    xs = [r[2]["newClientOrderId"] for r in exit_posts(fx)]
    assert len(xs) == 9 and len(set(xs)) == 9 and xs[0].startswith("X-") and xs[1].startswith("X2-") and xs[8].startswith("X9-")
    assert len(live_algos(fx)) == 2 and fx.positions                                      # always exactly one live stop + one live target
    fx.reject_exit = False
    tick(ex, now)
    assert not fx.positions and not live_algos(fx) and len(ex.trades) == 1


def test_a_tight_loop_of_cycles_sends_at_most_one_exit_per_window(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    for i in range(200):
        tick(ex, T4 + pd.Timedelta(milliseconds=50 * i))
    assert len(exit_posts(fx)) == 1


def test_exit_that_never_fails_is_unchanged_one_order_and_no_alert(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    tick(ex, T4)
    assert not fx.positions and len(exit_posts(fx)) == 1 and g.halted() is None and g.alerts() == {}
    assert ex.trades[-1]["reason"] == "signal" and ex.trades[-1]["pnl_source"] == "fills"


# ---------------------------------------------------------------------- answer lost
def test_exit_executed_but_the_answer_was_lost_is_found_by_lookup_and_not_sent_again(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.script.append(("POST", ORDER, "timeout_processed"))
    tick(ex, T4)
    assert not fx.positions and len(exit_posts(fx)) == 1 and "1:BTC" not in ex.legs and g.halted() is None


def test_exit_executed_and_every_lookup_fails_nothing_is_resent_until_binance_can_confirm(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.script.append(("POST", ORDER, "timeout_processed"))
    fx.script += [("GET", ORDER, ("http", 500, -1000))] * 5
    tick(ex, T4)
    assert "1:BTC" in ex.legs and ex.legs["1:BTC"]["state"] == "CLOSING" and not fx.positions   # filled on Binance, not yet confirmed to us
    assert not ex.trades and g.halted() and len(exit_posts(fx)) == 1
    tick(ex, T4 + SEC(16))                                                                # lookup still failing (2 of 5 used up by the first pass)
    assert len(exit_posts(fx)) == 1 and not ex.trades                                     # unknown status: still nothing new is sent
    fx.script.clear()
    tick(ex, T4 + SEC(60))
    assert "1:BTC" not in ex.legs and len(exit_posts(fx)) == 1 and len(ex.trades) == 1
    assert ex.trades[-1]["pnl_source"] == "fills" and ex.trades[-1]["reason"] == "signal"


# ---------------------------------------------------------------------- partial exit
def test_partial_exit_fill_protects_the_rest_then_sells_only_what_is_left(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    q = float(ex.legs["1:BTC"]["qty"])
    fx.exit_partial = 0.5
    tick(ex, T4)
    leg = ex.legs["1:BTC"]
    left = fx.positions[POS]
    assert 0 < left < q and float(leg["remaining"]) == pytest.approx(left) and leg["state"] == "CLOSING" and not ex.trades
    assert live_algos(fx) == {leg["ids"]["S"], leg["ids"]["T"]} and leg["ids"]["S"].startswith("S1-")
    assert all(float(fx.algos[c]["quantity"]) == pytest.approx(left) for c in live_algos(fx))   # protection resized to what is left
    assert g.halted()
    tick(ex, T4 + SEC(16))
    assert not fx.positions and not live_algos(fx) and "1:BTC" not in ex.legs
    sells = exit_posts(fx)
    assert len(sells) == 2 and float(sells[1][2]["quantity"]) == pytest.approx(left)               # the second order is only the remainder
    t = ex.trades[-1]
    assert float(t["qty"]) == pytest.approx(q) and len(t["exit_order_ids"]) == 2 and t["pnl_source"] == "fills"
    realized = sum(float(r["realizedPnl"]) for oid in t["exit_order_ids"] for r in fx.trades[oid])
    fees = sum(float(r["commission"]) for oid in t["exit_order_ids"] + [t["entry_order_id"]] for r in fx.trades[oid])
    assert t["gross_pnl"] == pytest.approx(realized, abs=1e-3) and t["fees"] == pytest.approx(fees, abs=1e-3)


# ---------------------------------------------------------------------- the position read is slow / stale
def test_slow_position_read_is_waited_for_and_the_exit_is_recorded_only_once_flat(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.stale_reads_after_exit = 3
    tick(ex, T4)
    assert not fx.positions and "1:BTC" not in ex.legs and len(ex.trades) == 1 and len(exit_posts(fx)) == 1


def test_a_stale_position_read_never_leads_to_a_second_exit_or_protection_on_a_flat_position(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.stale_reads_after_exit = 22
    before = len(fx.algos)
    now = T4
    tick(ex, now)
    assert "1:BTC" in ex.legs and not ex.trades                                           # Binance still SHOWS the position: not recorded yet
    for _ in range(14):
        now += SEC(301)                                                                   # longer than the longest retry wait
        tick(ex, now)
        if ex.trades:
            break
    assert len(ex.trades) == 1 and len(exit_posts(fx)) == 1 and len(fx.algos) == before   # exactly one exit, no new protective orders
    assert not live_algos(fx) and not fx.positions and g.alerts() == {}


# ---------------------------------------------------------------------- Binance cannot be read / protection cannot be restored
def test_when_binance_cannot_be_read_nothing_is_sent_or_cancelled_and_a_critical_alert_is_raised(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    n = len(fx.writes())
    fx.positions_error = True
    tick(ex, T4)
    assert len(fx.writes()) == n and ex.legs["1:BTC"]["state"] == "CLOSING" and fx.positions
    a = g.alerts()["1:BTC"]["text"]
    assert "CRITICAL" in a and "could not be read" in a and "NOT touched" in a and g.halted()
    fx.positions_error = False
    tick(ex, T4 + SEC(16))
    assert not fx.positions and "1:BTC" not in ex.legs and len(ex.trades) == 1


def test_protection_that_cannot_be_restored_is_reported_as_critical_and_the_exit_keeps_being_retried(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    fx.reject_algo = {"STOP_MARKET", "TAKE_PROFIT_MARKET"}                                # the exchange refuses new protective orders too
    tick(ex, T4)
    leg = ex.legs["1:BTC"]
    assert "PROTECTION COULD NOT BE RESTORED" in g.alerts()["1:BTC"]["text"] and g.halted()
    assert leg["protect"] == dict(S="MISSING", T="MISSING") and not live_algos(fx)
    tick(ex, T4 + SEC(16))                                                                # it tries again, with yet another fresh id
    assert len(exit_posts(fx)) == 2 and ex.legs["1:BTC"]["protect_gen"]["S"] == 2
    fx.reject_exit, fx.reject_algo = False, set()
    tick(ex, T4 + SEC(60))
    assert not fx.positions and "1:BTC" not in ex.legs and len(ex.trades) == 1


# ---------------------------------------------------------------------- restart in the middle of an unfinished exit
def test_restart_during_an_unfinished_exit_continues_it_with_the_restored_protection(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    tick(ex, T4)
    ids = dict(ex.legs["1:BTC"]["ids"])
    ex2, _, g2 = rig(tmp_path, fx=fx)                                                     # the program restarts
    assert ex2.legs["1:BTC"]["state"] == "CLOSING" and ex2.legs["1:BTC"]["ids"] == ids
    ex2.resolve_unfinished_orders(T4 + SEC(5))
    rec = ex2.reconcile_and_repair(fx.state(), T4 + SEC(5))
    assert rec.ok and not rec.findings and g2.halted()                                    # restored ids are recognised as ours; halt persists
    n = len(exit_posts(fx))
    tick(ex2, T4 + SEC(6))
    assert len(exit_posts(fx)) == n                                                       # still inside the retry window after the restart
    fx.reject_exit = False
    tick(ex2, T4 + SEC(20))
    assert not fx.positions and not live_algos(fx) and len(exit_posts(fx)) == n + 1 and len(ex2.trades) == 1


def test_restart_after_an_exit_whose_answer_was_lost_finds_it_and_does_not_send_another(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.script.append(("POST", ORDER, "timeout_processed"))
    fx.script += [("GET", ORDER, ("http", 500, -1000))] * 3
    tick(ex, T4)
    assert "1:BTC" in ex.legs and not fx.positions
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T4 + SEC(10))
    tick(ex2, T4 + SEC(20))
    assert "1:BTC" not in ex2.legs and len(exit_posts(fx)) == 1 and len(ex2.trades) == 1


def test_restart_in_the_middle_of_a_partial_exit_sells_only_the_remainder(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    q = float(ex.legs["1:BTC"]["qty"])
    fx.exit_partial = 0.5
    tick(ex, T4)
    left = fx.positions[POS]
    ex2, _, _ = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T4 + SEC(5))
    tick(ex2, T4 + SEC(20))
    assert not fx.positions and float(exit_posts(fx)[1][2]["quantity"]) == pytest.approx(left)
    assert float(ex2.trades[-1]["qty"]) == pytest.approx(q) and len(ex2.trades[-1]["exit_order_ids"]) == 2


# ---------------------------------------------------------------------- several strategies on the same symbol
def test_one_legs_failed_exit_never_touches_the_other_strategys_protection_or_size(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1, q2 = float(ex.legs["1:BTC"]["qty"]), float(ex.legs["2:BTC"]["qty"])
    ids2 = dict(ex.legs["2:BTC"]["ids"])
    fx.reject_exit_count = 1
    ex.step(T4, [sig(w=0.0, sid=1), sig(sid=2, w=0.5)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert fx.positions[POS] == pytest.approx(q1 + q2)
    assert ex.legs["2:BTC"]["ids"] == ids2 and all(fx.algos[ids2[w]]["algoStatus"] == "NEW" for w in "ST")   # untouched
    assert float(fx.algos[ids2["S"]]["quantity"]) == pytest.approx(q2)
    l1 = ex.legs["1:BTC"]
    assert l1["ids"]["S"].startswith("S1-") and all(float(fx.algos[l1["ids"][w]]["quantity"]) == pytest.approx(q1) for w in "ST")
    ex.step(T4 + SEC(16), [sig(w=0.0, sid=1), sig(sid=2, w=0.5)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert float(exit_posts(fx)[-1][2]["quantity"]) == pytest.approx(q1)                  # only this leg's own size
    assert fx.positions[POS] == pytest.approx(q2) and "1:BTC" not in ex.legs and "2:BTC" in ex.legs
    assert live_algos(fx) == {ids2['S'], ids2['T']}
    assert ex.reconcile_and_repair(fx.state(), T4 + SEC(30)).ok


def test_an_unexplained_extra_position_is_never_closed_with_another_strategys_exit(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1, q2 = float(ex.legs["1:BTC"]["qty"]), float(ex.legs["2:BTC"]["qty"])
    fx.positions[POS] = round(fx.positions[POS] + 0.01, 8)                                # something extra Binance shows on the same side
    ex.step(T4, [sig(w=0.0, sid=1), sig(sid=2, w=0.5)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert float(exit_posts(fx)[-1][2]["quantity"]) == pytest.approx(q1)                  # still only its own size, not q1 + the extra
    assert fx.positions[POS] == pytest.approx(q2 + 0.01) and not ex.trades                # not flat for this leg: NOT recorded as done
    assert "1:BTC" in ex.legs and g.halted() and "1:BTC" in g.alerts()
    assert "2:BTC" in ex.legs and all(fx.algos[ex.legs["2:BTC"]["ids"][w]]["algoStatus"] == "NEW" for w in "ST")


def test_a_position_smaller_than_our_records_is_closed_only_as_far_as_binance_shows_it(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    q = float(ex.legs["1:BTC"]["qty"])
    fx.positions[POS] = round(q / 2, 8)                                                   # half of it was closed by hand
    tick(ex, T4)
    assert float(exit_posts(fx)[0][2]["quantity"]) == pytest.approx(q / 2)                # no oversized order, no reversal attempt
    assert not fx.positions and "1:BTC" not in ex.legs
    assert ex.trades[-1]["pnl_source"] == "fills (incomplete)"


def test_a_position_that_vanished_without_any_explanation_is_not_recorded_as_a_normal_exit(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    tick(ex, T4)
    fx.positions.clear()                                                                  # gone, and none of our exit orders filled
    tick(ex, T4 + SEC(16))
    assert ex.legs["1:BTC"]["state"] == "UNEXPLAINED" and not ex.trades and g.halted()


# ---------------------------------------------------------------------- allow-list and reconciliation know the fresh ids
@pytest.mark.parametrize("cid,ok", [("S1-1-BTC-L-26122210", True), ("T12-9-ETH-S-26122210", True), ("S1234-1-BTC-L-26122210", False),
                                    ("Q1-1-BTC-L-26122210", False), ("S1-1-BTC-L-2612221", False), ("X2-1-BTC-L-26122210", False)])
def test_fresh_protection_ids_pass_the_allow_list_only_in_the_approved_shape(cid, ok):
    params = dict(symbol="BTCUSDT", clientAlgoId=cid)
    if ok:
        assert od.validate_request("DELETE", ALGO, params) == "cancel"
    else:
        with pytest.raises(od.InvalidOrder):
            od.validate_request("DELETE", ALGO, params)


@pytest.mark.parametrize("cid,ok", [("X-1-BTC-L-26122210", True), ("X7-1-BTC-L-26122210", True), ("X123-99-AVAX-L-26122210", True),
                                    ("X1234-1-BTC-L-26122210", False), ("S2-1-BTC-L-26122210", False)])
def test_exit_retry_ids_pass_the_allow_list_only_in_the_approved_shape(cid, ok):
    params = dict(symbol="BTCUSDT", side="SELL", positionSide="LONG", type="MARKET", quantity="0.01", newOrderRespType="RESULT", newClientOrderId=cid)
    if ok:
        assert od.validate_request("POST", ORDER, params) == "exit"
    else:
        with pytest.raises(od.InvalidOrder):
            od.validate_request("POST", ORDER, params)


def test_reconciliation_recognises_restored_ids_and_flags_a_leftover_old_one(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    tick(ex, T4)
    assert ex.reconcile_and_repair(fx.state(), T4 + SEC(5)).ok
    fx.algos["S-1-BTC-L-26122210"]["algoStatus"] = "NEW"                                  # an old stop that should be gone
    kinds = [f.kind for f in ex.reconcile_and_repair(fx.state(), T4 + SEC(6)).findings]
    assert "orphan_protection" in kinds
    assert sf.OUR_ID.match("X2-1-BTC-L-26122210") and sf.PROTECTIVE_ID.match("S3-1-BTC-L-26122210") and not sf.PROTECTIVE_ID.match("E-1-BTC-L-26122210")


def test_the_exit_code_never_sends_anything_but_the_approved_shapes(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit_count = 2
    fx.exit_partial = 0.5
    now = T4
    for _ in range(6):
        tick(ex, now)
        now += SEC(300)
    for m, path, q in fx.requests:                                                        # the fake only ever saw validated requests
        if m != "GET":
            assert od.validate_request(m, path, q) in ("entry", "exit", "stop", "take_profit", "cancel")
    assert all(r[2]["side"] in ("BUY", "SELL") and r[2]["positionSide"] == "LONG" and r[2]["type"] == "MARKET" for r in fx.posts(ORDER))
