"""The comparison with the account also looks at the size and the price of every stop-loss, and what it cannot explain needs a person.
Fake exchange, no network.

  * a stop-loss that is active for another quantity than is open of its trade is replaced by one of the right size (cancel first);
  * a stop-loss at another price than the records say is not touched: trading halts and a person decides;
  * neither is compared while the stop is being moved or put back, or when Binance gives no quantity or price;
  * a trade that is gone from the exchange without an explanation halts trading with its own source, "unexplained", which no clean
    comparison clears; and such a trade no longer counts toward the total limit.
"""
import pandas as pd
import pytest

from src.live import safety as sf
from src.live.safety import Reconciliation, SafetyGuard, parse_exchange_state, reconcile
from tests.test_live_exit_recovery import POS, SEC, T4, tick
from tests.test_live_orders import ALGO, ORDER, T0, open_trade, rig, sig
from tests.test_p1_shared_positions import M
from tests.test_p2_replace_stop import A, B, NEW, OLD, PRICE, a_stops, close_orders, q, setup, writes
from tests.test_s1_stop_watch import FIRST, b_is_untouched

SID = "S-1-BTC-L-26122210-V2"


def leg(qty="0.0123", sl="44260", **kw):
    return {"1:BTC": dict(symbol="BTCUSDT", pside="LONG", qty=qty, ids=dict(E="E-1-BTC-L-26122210-V2", S=SID), also=[], sl=sl, **kw)}


def shown(quantity="0.0123", price="44260.0", **kw):
    row = dict(clientAlgoId=SID, symbol="BTCUSDT", positionSide="LONG", **kw)
    if quantity is not None:
        row["quantity"] = quantity
    if price is not None:
        row["triggerPrice"] = price
    return dict(positions={POS: 0.0123}, algo=[row], open_orders=[])


def kinds(r):
    return [(f.kind, f.severity) for f in r.findings]


# ====================================================================== the comparison itself
def test_a_stop_of_the_right_size_and_price_is_no_finding():
    assert kinds(reconcile(leg(), shown(), True, known_ids={SID})) == []
    assert kinds(reconcile(leg(sl="44260.00"), shown(price="44260"), True, known_ids={SID})) == []       # the same number, written differently


@pytest.mark.parametrize("quantity", ["0.0100", "0.0200", "0.01231"])
def test_a_stop_for_another_quantity_is_a_finding_that_is_repaired_not_a_halt(quantity):
    r = reconcile(leg(), shown(quantity=quantity), True, known_ids={SID})
    assert kinds(r) == [("wrong_protection_size", "warn")] and not r.halt and r.findings[0].data == {"leg": "1:BTC"}
    assert quantity.rstrip("0") in r.findings[0].text and "0.0123" in r.findings[0].text


@pytest.mark.parametrize("price", ["44000", "44260.1", "50000"])
def test_a_stop_at_another_price_halts_and_is_for_a_person(price):
    r = reconcile(leg(), shown(price=price), True, known_ids={SID})
    assert kinds(r) == [("wrong_protection_price", "halt")] and r.halt and "a human decides" in r.findings[0].action


@pytest.mark.parametrize("ex", [shown(quantity=None, price=None), shown(quantity="", price="x"), shown(quantity="0", price="0")])
def test_what_binance_does_not_say_is_not_compared(ex):
    assert kinds(reconcile(leg(), ex, True, known_ids={SID})) == []


def test_a_stop_that_is_being_moved_or_put_back_is_not_compared():
    assert kinds(reconcile(leg(moving=True), shown(quantity="0.0100", price="1"), True, known_ids={SID})) == []


def test_a_leg_without_a_recorded_price_is_compared_by_size_only():
    assert kinds(reconcile(leg(sl=None), shown(price="1"), True, known_ids={SID})) == []
    assert kinds(reconcile(leg(sl=None), shown(quantity="0.01", price="1"), True, known_ids={SID})) == [("wrong_protection_size", "warn")]


def test_the_account_reading_keeps_the_size_and_the_price_of_every_stop():
    st = parse_exchange_state([dict(symbol="BTCUSDT", positionSide="LONG", positionAmt="0.0123")],
                              [dict(clientAlgoId=SID, symbol="BTCUSDT", positionSide="LONG", quantity="0.0123", triggerPrice="44260.0", algoStatus="NEW")], [])
    assert st["algo"] == [dict(clientAlgoId=SID, symbol="BTCUSDT", positionSide="LONG", quantity="0.0123", triggerPrice="44260.0")]
    old = parse_exchange_state([], [dict(clientAlgoId=SID, symbol="BTCUSDT", positionSide="LONG")], [])   # an answer without them still parses
    assert old["algo"][0]["quantity"] is None and old["algo"][0]["triggerPrice"] is None


# ====================================================================== what the program does about it
def test_a_wrongly_sized_stop_found_by_the_comparison_is_replaced_and_trading_goes_on(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.algos[FIRST]["quantity"] = str(round(q(ex, A) - 0.001, 4))
    n = len(fx.requests)
    rec = ex.reconcile_and_repair(fx.state(), T0 + M)
    (cid, a), = a_stops(fx).items()
    assert [f.kind for f in rec.findings] == ["wrong_protection_size"] and writes(fx, n) == [("DELETE", ALGO), ("POST", ALGO)]
    assert cid.startswith("S1-") and float(a["quantity"]) == pytest.approx(q(ex, A)) and float(a["triggerPrice"]) == OLD
    assert not g.halted() and not close_orders(fx) and ex.legs[A]["protect"]["S"] == "NEW"
    b_is_untouched(ex, fx)
    assert [f.kind for f in ex.reconcile_and_repair(fx.state(), T0 + 2 * M).findings] == []


def test_a_stop_at_another_price_is_not_touched_and_the_halt_needs_a_person(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.algos[FIRST]["triggerPrice"] = "43000.0"
    n = len(fx.requests)
    rec = ex.reconcile_and_repair(fx.state(), T0 + M)
    assert [f.kind for f in rec.findings] == ["wrong_protection_price"] and not writes(fx, n)
    assert g.halted()["source"] == "protection" and "43000" in g.alerts()[A]["text"] and "not touched" in g.alerts()[A]["text"]
    fx.algos[FIRST]["triggerPrice"] = str(OLD)                                                         # it matches again
    for i in range(6):
        ex.reconcile_and_repair(fx.state(), T0 + (2 + i) * M)
    assert g.halted()["source"] == "protection"                                                        # only a person clears it


def test_a_stop_that_was_just_moved_is_no_finding(tmp_path):
    ex, fx, g = setup(tmp_path)
    assert ex.replace_stop(A, NEW, T0 + M, PRICE) == "replaced"
    assert [f.kind for f in ex.reconcile_and_repair(fx.state(), T0 + 2 * M).findings] == [] and not g.halted()


def test_a_trade_on_a_frozen_side_is_reported_and_not_repaired(tmp_path):
    ex, fx, g = setup(tmp_path)
    fx.guard = None
    fx.algos[FIRST]["quantity"] = str(round(q(ex, A) - 0.001, 4))
    ex.frozen_sides = {POS}
    n = len(fx.requests)
    rec = ex.reconcile_and_repair(fx.state(), T0 + M)
    assert "wrong_protection_size" in [f.kind for f in rec.findings] and not writes(fx, n)


# ====================================================================== what cannot be explained needs a person
def clean(ex, fx, g, start, n=8):
    for i in range(n):
        g.check_reconciliation(Reconciliation(checked_at=(start + pd.Timedelta(minutes=i)).isoformat()))


def test_a_trade_that_is_gone_without_an_explanation_halts_as_unexplained_and_no_clean_comparison_clears_it(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    g.clock = lambda: pd.Timestamp("2026-12-22 14:00", tz="UTC")
    fx.positions[POS] = 0.0                                                                            # closed by hand; its stop is still there
    ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert ex.legs["1:BTC"]["state"] == "UNEXPLAINED" and g.halted()["source"] == "unexplained"
    g.clear_critical("1:BTC")                                                                          # even with the alert gone
    g.clock = lambda: pd.Timestamp("2026-12-22 15:00", tz="UTC")
    clean(ex, fx, g, pd.Timestamp("2026-12-22 14:10", tz="UTC"))
    assert g.halted()["source"] == "unexplained"


def test_a_trade_of_which_only_a_part_is_explained_halts_as_unexplained_too(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    full = float(ex.legs["1:BTC"]["qty"])
    fx.exit_partial = 0.5                                                                              # our exit sells half, then the order ends
    tick(ex, T4)
    assert ex.legs["1:BTC"]["state"] == "CLOSING" and fx.positions[POS] == pytest.approx(full / 2, abs=1e-4)
    g.resume("test")
    fx.positions.clear()                                                                               # the other half is closed by hand
    for c, a in fx.algos.items():
        a["algoStatus"] = "CANCELED" if a["algoStatus"] == "NEW" else a["algoStatus"]
    tick(ex, T4 + pd.Timedelta(hours=1))
    assert "1:BTC" not in ex.legs and ex.trades[-1]["pnl_source"] == "fills (incomplete)"
    assert g.halted()["source"] == "unexplained" and "the rest is gone from the exchange" in g.halted()["reason"]
    g.clock = lambda: pd.Timestamp.now(tz="UTC") + pd.Timedelta(hours=1)
    clean(ex, fx, g, pd.Timestamp.now(tz="UTC"))
    assert g.halted()["source"] == "unexplained"


def test_a_self_clearing_halt_is_replaced_by_the_unexplained_one(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    g.halt("reconciliation: something did not match", "reconcile")
    fx.positions[POS] = 0.0
    ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert g.halted()["source"] == "unexplained" and g.halted()["earlier"]["source"] == "reconcile"


def test_only_reconciliation_and_connection_halts_clear_themselves():
    assert sf.SELF_CLEARING == ("reconcile", "connection") and "unexplained" in sf.__doc__


# ====================================================================== the total limit
def test_a_trade_that_is_gone_from_the_exchange_no_longer_counts_toward_the_total_limit(tmp_path):
    ex, fx, g = rig(tmp_path, capital=200.0, max_order=210.0, max_total=250.0)
    ex.step(T0, [sig(sid=1)], {"BTC": 45000.0}, {}, prices_ok=True)
    one = ex.total_open_notional()
    assert 190 < one <= 200
    fx.positions[POS] = 0.0
    ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert ex.legs["1:BTC"]["state"] == "UNEXPLAINED" and ex.total_open_notional() == 0.0
    g.resume("a person looked")
    g.clear_critical("1:BTC")
    for a in fx.algos.values():
        a["algoStatus"] = "CANCELED"
    t = T0 + pd.Timedelta(hours=2)
    ex.step(t, [sig(sid=2, t=t)], {"BTC": 45000.0}, {}, prices_ok=True)                                # 200 more would not fit under 250 if it still counted
    assert ex.legs["2:BTC"]["state"] == "OPEN" and ex.total_open_notional() == pytest.approx(one, rel=0.02)
