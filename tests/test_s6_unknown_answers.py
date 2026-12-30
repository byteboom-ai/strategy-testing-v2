"""An error answer from Binance is not always a refusal. Fake exchange, no network.

Two kinds of answer used to be recorded as "Binance refused this order", and neither is one:
  * HTTP 408, or the codes -1000 / -1001 / -1006 / -1007: Binance itself says it does not know whether the request was carried out. The
    order may exist. So it is looked up by its client id, like after a timeout, and never assumed refused;
  * HTTP 429 / 418, or the codes -1003 / -1015 (rate limit): Binance took nothing. That is no judgement about this order. A stop-loss that
    is being put back is tried again at the next cycle; the trade is not closed because of it.
A real refusal (for example -2021, "would trigger immediately") still means what it meant before.
"""
import httpx
import pandas as pd
import pytest

from src.live import executor as exm
from src.live.demo import DemoClient, DemoError
from tests.test_live_exit_recovery import POS, exit_posts, live_algos
from tests.test_live_orders import ALGO, ORDER, T0, FakeExchange, open_trade, rig, sig, step
from tests.test_p1_shared_positions import M, run
from tests.test_p2_replace_stop import A, B, NEW, OLD, PRICE, a_stops, close_orders, moved, q, setup, writes

E1, S1 = "E-1-BTC-L-26122210-V2", "S-1-BTC-L-26122210-V2"
UNKNOWN = [(408, -1007), (400, -1007), (400, -1000), (400, -1001), (400, -1006), (408, None)]
LIMITED = [(429, -1003), (429, -1015), (418, None), (400, -1015), (429, None)]


def answer(status, code):
    return ("http", status, code)


def did_it(status, code):
    """Binance carried the request out and still answered with an error."""
    return ("http_processed", status, code)


def kind_of(status, code):
    with pytest.raises(DemoError) as e:
        DemoClient._parse(httpx.Response(status, json=dict(code=code, msg="x") if code is not None else {}))
    return e.value.kind


# ====================================================================== how an answer is read
@pytest.mark.parametrize("status, code", UNKNOWN)
def test_an_answer_that_says_the_outcome_is_unknown_is_never_read_as_a_refusal(status, code):
    assert kind_of(status, code) in exm.UNKNOWN_KINDS


@pytest.mark.parametrize("status, code", LIMITED)
def test_a_rate_limit_is_its_own_kind_of_answer(status, code):
    assert kind_of(status, code) == "rate_limit" and "rate_limit" not in exm.UNKNOWN_KINDS


@pytest.mark.parametrize("status, code", [(400, -2021), (400, -1111), (400, -2019), (400, -4061)])
def test_a_real_refusal_is_still_a_refusal(status, code):
    assert kind_of(status, code) == "rejected"


# ====================================================================== a new trade
@pytest.mark.parametrize("status, code", UNKNOWN)
def test_an_entry_that_binance_filled_and_answered_unknown_is_found_and_gets_its_stop(tmp_path, status, code):
    fx = FakeExchange()
    fx.script.append(("POST", ORDER, did_it(status, code)))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "OPEN" and leg["protect"] == dict(S="NEW") and fx.positions[POS] == pytest.approx(float(leg["qty"]))
    assert ex.journal.get(E1)["resolved_by_lookup"] is True and ex.journal.get(E1)["status"] == "FILLED" and g.halted() is None
    assert len(fx.posts()) == 1 and live_algos(fx) == {S1}                                           # sent once, protected once


def test_an_entry_answered_unknown_that_binance_never_took_is_confirmed_absent_and_not_sent_again(tmp_path):
    fx = FakeExchange()
    fx.script.append(("POST", ORDER, answer(408, -1007)))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    step(ex, T0 + M, sig())
    assert len(fx.posts()) == 1 and not fx.positions and not ex.legs and ex.journal.get(E1)["status"] == "NOT_PLACED"


def test_an_entry_answered_unknown_that_cannot_be_looked_up_stays_unknown_and_halts(tmp_path):
    fx = FakeExchange()
    fx.script += [("POST", ORDER, did_it(408, -1007))] + [("GET", ORDER, "timeout_unprocessed")] * 3
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["state"] == "UNKNOWN" and ex.journal.get(E1)["status"] == "UNKNOWN" and g.halted()["source"] == "unknown-order"
    ex.finish_interrupted_entries(T0 + M)                                                            # Binance answers again: it is there
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "OPEN" and leg["protect"]["S"] == "NEW" and len(fx.posts()) == 1 and live_algos(fx) == {S1}


def test_the_first_stop_answered_unknown_is_found_and_the_trade_is_not_closed(tmp_path):
    fx = FakeExchange()
    fx.script.append(("POST", ALGO, did_it(408, -1007)))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["state"] == "OPEN" and ex.legs["1:BTC"]["protect"] == dict(S="NEW") and live_algos(fx) == {S1}
    assert len(fx.posts(ALGO)) == 1 and not exit_posts(fx) and g.halted() is None


def test_a_rate_limited_entry_opens_nothing_and_counts_as_an_order_error(tmp_path):
    fx = FakeExchange()
    fx.script += [("POST", ORDER, answer(429, -1015))] * 3
    ex, fx, g = rig(tmp_path, fx=fx)
    for i, sid in enumerate((1, 2, 3)):
        step(ex, T0 + i * M, sig(sid=sid))
    assert not fx.positions and not ex.legs and ex.journal.get(E1)["status"] == "NOT_PLACED" and "rate limit" in ex.journal.get(E1)["error"]
    assert g.halted()["source"] == "order-errors"


# ====================================================================== moving a stop-loss: the old one is cancelled, then ...
@pytest.mark.parametrize("status, code", UNKNOWN)
def test_a_new_stop_that_exists_but_was_answered_unknown_is_taken_over_and_the_trade_is_kept(tmp_path, status, code):
    ex, fx, g = setup(tmp_path)
    n = len(fx.requests)
    fx.script.append(("POST", ALGO, did_it(status, code)))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    moved(ex, fx, q(ex, A))
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)] and not close_orders(fx) and A in ex.legs and g.halted() is None


def test_a_new_stop_answered_unknown_that_cannot_be_looked_up_sends_nothing_more_until_binance_answers(tmp_path):
    ex, fx, g = setup(tmp_path)
    n = len(fx.requests)
    fx.on = (lambda m, p: (m, p) == ("POST", ALGO), lambda: fx.script.extend([("POST", ALGO, did_it(408, -1007))] + [("GET", ALGO, "timeout_unprocessed")] * 12))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)] and not close_orders(fx) and "does not say whether it exists" in ex.legs[A]["alert"]
    fx.script.clear()
    ex.retry_pending(T0 + 2 * M)
    moved(ex, fx, q(ex, A))
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)]                                         # never a second stop, never a close


@pytest.mark.parametrize("status, code", LIMITED)
def test_a_rate_limited_new_stop_does_not_close_the_trade_and_is_placed_at_the_next_cycle(tmp_path, status, code):
    ex, fx, g = setup(tmp_path)
    n, qa = len(fx.requests), q(ex, A)
    fx.script.append(("POST", ALGO, answer(status, code)))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    leg = ex.legs[A]
    assert leg["state"] == "OPEN" and leg["replacing"]["stage"] == "cancelled" and not close_orders(fx) and not a_stops(fx)
    assert "limiting requests" in leg["alert"] and g.halted() and ex.protection_view()["without_stop"][0]["key"] == A
    rec = [r for r in ex.journal.records if r["client_id"].startswith("S1-1-BTC")][0]
    assert rec["status"] == "NOT_PLACED" and "rate limit" in rec["error"]
    ex.retry_pending(T0 + 2 * M)                                                                     # the limit is over
    moved(ex, fx, qa)
    assert writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO), ("POST", ALGO)] and not close_orders(fx)
    assert ex.protection_view()["without_stop"] == [] and A not in g.alerts()


def test_a_rate_limit_that_lasts_keeps_the_trade_open_alarms_and_still_never_closes_it(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.script += [("POST", ALGO, answer(429, -1003))] * 20                                          # (after a minute the last resort tries as well)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "unsure"
    for i in range(3):
        ex.legs[A]["uncovered_since"] -= 30                                                         # time passes: 30, 60, 90 seconds without a stop
        ex.retry_pending(T0 + (2 + i) * M)
        assert ex.legs[A]["state"] == "OPEN" and not close_orders(fx) and not a_stops(fx)
    assert "NO STOP-LOSS on Binance for" in g.alerts()[A]["text"] and "limiting requests" in g.alerts()[A]["text"]
    fx.script.clear()                                                                                # the limit is over
    ex.retry_pending(T0 + 6 * M)
    (cid, a), = a_stops(fx).items()                                                                  # exactly one stop, the new one, for A's own quantity
    assert float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == NEW and ex.legs[A]["ids"]["S"] == cid
    assert ex.legs[A]["protect"]["S"] == "NEW" and not ex.legs[A].get("replacing") and not close_orders(fx) and ex.gaps["long"] == 1


def test_a_new_stop_that_binance_really_refuses_still_closes_that_trade_only(tmp_path):
    ex, fx, g = setup(tmp_path)
    qa, qb = q(ex, A), q(ex, B)
    fx.script.append(("POST", ALGO, answer(400, -2021)))
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "closed"
    (x,) = close_orders(fx)
    assert float(x["quantity"]) == pytest.approx(qa) and fx.positions[POS] == pytest.approx(qb) and A not in ex.legs


# ====================================================================== a stop that is missing on Binance
def test_a_missing_stop_whose_replacement_is_rate_limited_is_not_closed_and_is_put_back_at_the_next_cycle(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.algos[S1]["algoStatus"] = "CANCELED"                                                          # somebody cancelled it on the exchange
    fx.script.append(("POST", ALGO, answer(429, -1015)))
    run(ex, fx, T0 + 2 * M)
    leg = ex.legs[A]
    assert leg["state"] == "OPEN" and not close_orders(fx) and not a_stops(fx) and leg["protect"]["S"] != "NEW"
    assert ex.protection_view()["without_stop"][0]["key"] == A                                       # it is shown as unprotected, not as fine
    run(ex, fx, T0 + 3 * M)
    (cid, a), = a_stops(fx).items()
    assert cid == "S2-1-BTC-L-26122210-V2" and float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == OLD
    assert ex.legs[A]["protect"]["S"] == "NEW" and ex.protection_view()["without_stop"] == [] and not close_orders(fx)


# ====================================================================== closing a trade
def test_an_exit_that_binance_sold_and_answered_unknown_is_found_and_never_sold_twice(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.script.append(("POST", ORDER, did_it(408, -1007)))
    ex.close_leg(dict(key="1:BTC", reason="signal", exit_price=45000.0), T0 + 5 * 60 * M)
    assert "1:BTC" not in ex.legs and not fx.positions and len(exit_posts(fx)) == 1 and not live_algos(fx)
    assert ex.trades[-1]["reason"] == "signal" and ex.journal.get("X-1-BTC-L-26122210-V2")["resolved_by_lookup"] is True


def test_a_rate_limited_exit_gives_the_trade_its_stop_back_and_sells_once_later(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    qty = float(ex.legs["1:BTC"]["qty"])
    fx.script.append(("POST", ORDER, answer(429, -1003)))
    ex.close_leg(dict(key="1:BTC", reason="signal", exit_price=45000.0), T0 + 5 * 60 * M)
    leg = ex.legs["1:BTC"]
    (stop,) = live_algos(fx)
    assert leg["state"] == "CLOSING" and fx.positions[POS] == pytest.approx(qty) and stop.startswith("S1-") and float(fx.algos[stop]["quantity"]) == pytest.approx(qty)
    assert ex.journal.get("X-1-BTC-L-26122210-V2")["status"] == "NOT_PLACED" and "rate limited" in leg["alert"]
    ex.retry_pending(T0 + 5 * 60 * M + pd.Timedelta(seconds=20))
    assert "1:BTC" not in ex.legs and not fx.positions and not live_algos(fx)
    assert [r[2]["newClientOrderId"][:3] for r in exit_posts(fx)] == ["X-1", "X2-"] and float(ex.trades[-1]["qty"]) == pytest.approx(qty)
