"""Phase 1: profit of each trade from its OWN fills, fees and share of the funding. Added up over all trades it is exactly what the account shows."""
from decimal import Decimal

import pandas as pd
import pytest

from src.live import accounting as ac
from src.live import orders as od
from tests.test_live_exit_recovery import SEC, T4, live_algos, two_legs
from tests.test_live_orders import T0, FakeExchange, open_trade, rig, sig
from tests.test_p1_shared_positions import M, S1, books_agree, ms, qty, run

H = pd.Timedelta(hours=1)
FUND = pd.Timestamp("2026-12-22 16:00:05", tz="UTC")                 # a settlement, booked 5 seconds after the hour
AMT = lambda ex, i: sum(Decimal(e["amount"]) for e in ex[i])         # noqa: E731


def fills(q, avg, fee, complete=True, **kw):
    return dict(qty=Decimal(str(q)), avg=avg, commission=fee, complete=complete, **kw)


# ====================================================================== the arithmetic
@pytest.mark.parametrize("d,gross", [(1, 10.0), (-1, -10.0)])
def test_gross_fees_funding_and_net(d, gross):
    entry = ac.order_cost(fills(0.5, 100.0, 0.02), 0.5, None, 0.0005)
    exits = [dict(ac.order_cost(fills(0.2, 110.0, 0.01), 0.2, None, 0.0005), qty="0.2"), dict(ac.order_cost(fills(0.3, 126.6666666667, 0.015), 0.3, None, 0.0005), qty="0.3")]
    r = ac.trade_result(d, "0.5", entry, exits, funding=-0.3)
    assert r["gross"] == pytest.approx(gross) and r["entry_fee"] == 0.02 and r["exit_fee"] == pytest.approx(0.025)
    assert r["net"] == pytest.approx(gross - 0.045 - 0.3) and r["source"] == "fills" and r["exit_px"] == pytest.approx(120.0)


def test_what_the_fills_do_not_show_is_estimated_and_labelled():
    whole = ac.order_cost(fills(1.0, 100.0, 0.04), 1.0, None, 0.0005)
    half = ac.order_cost(fills(0.5, 100.0, 0.02, complete=False), 1.0, 101.0, 0.0005)
    assert half["px"] == 101.0 and half["fee"] == pytest.approx(0.02 + 0.5 * 101.0 * 0.0005) and not half["exact"]      # the order's own average covers all of it
    assert ac.trade_result(1, 1.0, whole, [dict(half, qty=1.0)])["source"] == "fills (incomplete)"
    none = ac.order_cost(None, 1.0, 102.0, 0.0005)
    assert none["fee"] == pytest.approx(0.051) and ac.trade_result(1, 1.0, whole, [dict(none, qty=1.0)])["source"] == "estimated"
    unknown = ac.order_cost(None, 1.0, None, 0.0005)
    r = ac.trade_result(1, 1.0, whole, [dict(unknown, qty=1.0)])
    assert r["source"] == "unavailable" and r["net"] is None and r["gross"] is None and r["exit_fee"] is None             # never a made-up 0


def test_a_fee_paid_in_another_coin_is_estimated_not_ignored():
    c = ac.order_cost(fills(1.0, 100.0, 0.0, other_fee_quote=100.0), 1.0, None, 0.0005)
    assert c["fee"] == pytest.approx(0.05) and not c["exact"]


# ====================================================================== funding: who held what, and when
def trade(d=1, q="1", opened=0, closings=()):
    return dict(dir=d, qty=q, entry_ms=opened, closings=[dict(qty=q_, ms=m) for q_, m in closings])


HOUR = ac.FUNDING_HOUR_MS


def test_only_trades_open_at_that_moment_hold_a_share():
    ts = [("a", trade(opened=0)), ("b", trade(opened=5 * HOUR)), ("c", trade(opened=0, closings=[("1", 3 * HOUR)])), ("d", trade(q="2", opened=0, closings=[("0.5", 3 * HOUR)])),
          ("e", trade(d=-1, q="3", opened=0))]
    assert ac.holders_at(ts, 4 * HOUR) == [("a", 1), ("d", Decimal("1.5")), ("e", -3)]


def test_a_payment_booked_just_after_the_close_still_belongs_to_the_trade_that_was_open_on_the_hour():
    ts = [("a", trade(closings=[("1", 8 * HOUR + 2_000)]))]
    assert ac.holders_at(ts, 8 * HOUR + 5_000) == [("a", 1)] and ac.holders_at(ts, 8 * HOUR + 600_000) == []


def test_shares_are_by_size_and_never_lose_or_invent_a_cent():
    s = ac.split_funding("-1", [("a", Decimal(1)), ("b", Decimal(1)), ("c", Decimal(1))])
    assert sum(s.values()) == Decimal(-1) and max(s.values()) - min(s.values()) <= Decimal("0.00000002")
    s = ac.split_funding("-0.3", [("a", Decimal(2)), ("b", Decimal(1))])
    assert s == {"a": Decimal("-0.2"), "b": Decimal("-0.1")}
    assert ac.split_funding("5", []) == {}


@pytest.mark.parametrize("amount,want", [
    ("-6", {"a": "-2", "b": "-4"}),                          # one row for the longs: 6 units x (rate 0.01 x mark 100)
    ("4", {"c": "4"}),                                       # one row for the shorts
    ("-2", {"a": "-2", "b": "-4", "c": "4"}),                # one row for both sides together
])
def test_longs_and_shorts_on_the_same_coin_get_their_own_charges(amount, want):
    held = [("a", Decimal(2)), ("b", Decimal(4)), ("c", Decimal(-4))]
    assert ac.split_funding(amount, held) is None                                 # cannot be told without the funding rate: it is asked for, not guessed
    got = ac.split_funding(amount, held, "0.01", "100")
    assert got == {k: Decimal(v) for k, v in want.items()} and sum(got.values()) == Decimal(amount)


def test_equal_longs_and_shorts_still_get_their_own_charges():
    got = ac.split_funding("0", [("a", Decimal(3)), ("b", Decimal(-3))], "0.01", "100")
    assert got == {"a": Decimal(-3), "b": Decimal(3)}


# ====================================================================== the same, through the program and the fake account
def test_two_strategies_closed_at_different_prices_each_get_their_own_result(tmp_path):
    ex, fx, g = two_legs(tmp_path)                                                # bought together at 45,010
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")
    fx.price["BTCUSDT"] = 46000.0
    run(ex, fx, T4, [sig(sid=1, w=0.0), sig(sid=2, w=0.5)], price=46000.0)
    fx.price["BTCUSDT"] = 44500.0
    run(ex, fx, T4 + H, [sig(sid=2, w=0.0, was=0.5)], price=44500.0)
    a, b = ex.trades
    assert a["gross_pnl"] == pytest.approx(q1 * (45990 - 45010), abs=1e-6) and b["gross_pnl"] == pytest.approx(q2 * (44490 - 45010), abs=1e-6)
    assert a["entry_fee"] == pytest.approx(q1 * 45010 * fx.fee, abs=1e-6) and a["exit_fee"] == pytest.approx(q1 * 45990 * fx.fee, abs=1e-6)
    assert a["net_pnl"] == pytest.approx(a["gross_pnl"] - a["entry_fee"] - a["exit_fee"], abs=2e-6) and a["pnl_source"] == b["pnl_source"] == "fills"
    books_agree(ex, fx)


def test_entries_at_different_prices_do_not_use_binances_average_price(tmp_path):
    """Binance measures 'realized profit' from the average entry of everybody. Strategy 2 bought 1,000 higher: that must stay in ITS result."""
    ex, fx, g = open_trade(tmp_path)
    fx.price["BTCUSDT"] = 46000.0
    run(ex, fx, T0 + H, [sig(sid=1), sig(sid=2, t=T0 + H)], price=46000.0)
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")
    run(ex, fx, T0 + 6 * H, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, t=T0 + H)], price=46000.0)
    by = {t["key"]: t for t in ex.trades}
    assert by["1:BTC"]["gross_pnl"] == pytest.approx(q1 * (45990 - 45010), abs=1e-6)
    assert by["2:BTC"]["gross_pnl"] == pytest.approx(q2 * (45990 - 46010), abs=1e-6)
    theirs = float(fx.trades[by["1:BTC"]["exit_order_id"]][0]["realizedPnl"])
    assert abs(theirs - by["1:BTC"]["gross_pnl"]) > 3                              # Binance's own figure for that order would have been wrong for us
    books_agree(ex, fx)


def test_slippage_is_shown_but_not_subtracted_a_second_time(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    run(ex, fx, T4, [sig(w=0.0)])
    t, q = ex.trades[-1], 0.0123
    assert t["entry_slippage_usd"] == pytest.approx(q * 10, abs=1e-4) and t["exit_slippage_usd"] == pytest.approx(q * 10, abs=1e-4)
    assert t["net_pnl"] == pytest.approx(q * (44990 - 45010) - t["fees"], abs=1e-5)
    books_agree(ex, fx)


@pytest.mark.parametrize("final", ["partial", "full"])
def test_a_partial_entry_fill_pays_only_for_what_was_filled(tmp_path, final):
    fx = FakeExchange()
    fx.fill_ratio, fx.fill_final = 0.6, final
    ex, fx, g = rig(tmp_path, fx=fx)
    run(ex, fx, T0, [sig()])
    q = qty(ex, "1:BTC")
    assert q == pytest.approx(fx.positions[("BTCUSDT", "LONG")])
    fx.fill_ratio = None
    fx.fill_final = "full"
    run(ex, fx, T4, [sig(w=0.0)])
    t = ex.trades[-1]
    assert float(t["qty"]) == pytest.approx(q) and t["entry_fee"] == pytest.approx(q * 45010 * fx.fee, abs=1e-6) and t["pnl_source"] == "fills"
    books_agree(ex, fx)


def test_a_partial_exit_and_its_second_part_are_one_trade_with_both_fees(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.exit_partial = 0.5
    run(ex, fx, T4, [sig(sid=1, w=0.0), sig(sid=2, w=0.5)])
    fx.price["BTCUSDT"] = 45700.0
    run(ex, fx, T4 + SEC(20), [sig(sid=1, w=0.0), sig(sid=2, w=0.5)])
    t = ex.trades[-1]
    assert len(t["closings"]) == 2 and t["exit_fee"] == pytest.approx(sum(float(c["qty"]) * c["px"] * fx.fee for c in t["closings"]), abs=1e-6)
    run(ex, fx, T4 + H, [sig(sid=2, w=0.0, was=0.5)])
    books_agree(ex, fx)


def test_a_fee_in_another_coin_is_labelled(tmp_path):
    fx = FakeExchange()
    fx.fee_asset = "BNB"
    ex, fx, g = rig(tmp_path, fx=fx)
    run(ex, fx, T0, [sig()])
    run(ex, fx, T4, [sig(w=0.0)])
    t = ex.trades[-1]
    assert t["fees"] > 0 and t["pnl_source"] == "fills (incomplete)"


# ====================================================================== funding through the program
def test_funding_is_shared_by_size_and_ends_up_in_the_net_result(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")
    fx.fund("BTCUSDT", 0.0001, 45200.0, ms(FUND))
    ex.update_funding(FUND + M)
    total = -(q1 + q2) * 45200.0 * 0.0001
    assert ex.legs["1:BTC"]["funding"] == pytest.approx(total * q1 / (q1 + q2), abs=1e-7) and ex.summary()["funding"] is not None
    run(ex, fx, T0 + 7 * H, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, was=0.5)])
    assert sum(t["funding"] for t in ex.trades) == pytest.approx(total, abs=1e-7)
    for t in ex.trades:
        assert t["net_pnl"] == pytest.approx(t["gross_pnl"] - t["fees"] + t["funding"], abs=2e-6)
    books_agree(ex, fx)


def test_the_same_payment_is_booked_once_however_often_it_is_read_and_after_restarts(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.fund("BTCUSDT", 0.0001, 45200.0, ms(FUND))
    for i in range(4):
        ex.update_funding(FUND + (1 + 6 * i) * M)
    for i in range(3):
        ex, _, g = rig(tmp_path, fx=fx)
        ex.update_funding(FUND + (30 + 6 * i) * M)
    got = sum(leg["funding"] for leg in ex.legs.values())
    assert got == pytest.approx(float(fx.income[0]["income"]), abs=1e-8) and all(len(leg["funding_events"]) == 1 for leg in ex.legs.values())


def test_a_payment_that_shows_up_after_the_trade_was_closed_corrects_its_record(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    run(ex, fx, FUND + M, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, was=0.5)])        # held at the settlement, closed a minute later
    assert len(ex.trades) == 2 and all(t["funding"] == 0 and not t["funding_final"] for t in ex.trades)
    before = [t["net_pnl"] for t in ex.trades]
    q = [float(t["qty"]) for t in ex.trades]
    for x in q:                                                                   # Binance lists it only now
        fx.wallet -= 0.0001 * 45200 * x
        fx.income.append(dict(symbol="BTCUSDT", incomeType="FUNDING_FEE", income=f"{-0.0001 * 45200 * x:.8f}", asset="USDT", time=ms(FUND), tranId=fx._oid()))
    ex.update_funding(FUND + 2 * M)
    assert all(t["funding"] < 0 and t["net_pnl"] == pytest.approx(b + t["funding"], abs=2e-6) for t, b in zip(ex.trades, before))
    ex.update_funding(FUND + 30 * M)
    assert all(t["funding_final"] for t in ex.trades)
    ex2, _, _ = rig(tmp_path, fx=fx)
    assert [t["net_pnl"] for t in ex2.trades] == [t["net_pnl"] for t in ex.trades]  # saved
    books_agree(ex, fx)


@pytest.mark.parametrize("netted", [False, True])
def test_long_and_short_trades_on_one_coin_each_pay_or_receive_their_own_funding(tmp_path, netted):
    ex, fx, g = rig(tmp_path)
    ex.step(T0, [sig(sid=1), sig(sid=2, w=-0.5)], {"BTC": 45000.0}, {}, prices_ok=True)
    q1, q2 = qty(ex, "1:BTC"), qty(ex, "2:BTC")
    fx.fund("BTCUSDT", 0.0002, 45000.0, ms(FUND), netted=netted)
    ex.update_funding(FUND + M)
    assert ex.legs["1:BTC"]["funding"] == pytest.approx(-q1 * 9.0, abs=1e-6)       # the long pays
    assert ex.legs["2:BTC"]["funding"] == pytest.approx(q2 * 9.0, abs=1e-6)        # the short receives
    run(ex, fx, T0 + 7 * H, [sig(sid=1, w=0.0), sig(sid=2, w=0.0, was=-0.5)])
    books_agree(ex, fx)


def test_a_payment_that_belongs_to_no_trade_is_listed_and_given_to_nobody(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.income.append(dict(symbol="ETHUSDT", incomeType="FUNDING_FEE", income="-1.5", asset="USDT", time=ms(FUND), tranId=1))
    fx.income.append(dict(symbol="BTCUSDT", incomeType="FUNDING_FEE", income="-0.001", asset="BNB", time=ms(FUND), tranId=2))
    ex.update_funding(FUND + M)
    ex.update_funding(FUND + 10 * M)
    assert not ex.legs["1:BTC"].get("funding") and [u["symbol"] for u in ex.funding["unallocated"]] == ["ETHUSDT", "BTCUSDT"]


def test_a_trade_opened_after_the_settlement_or_stopped_before_it_pays_nothing(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.now_ms = ms(FUND - H)
    fx.trigger(S1)                                                                # trade 1 is stopped an hour before
    run(ex, fx, FUND - 30 * M, [sig(sid=1, fresh=False), sig(sid=2, w=0.5, fresh=False)])
    fx.fund("BTCUSDT", 0.0001, 45000.0, ms(FUND))
    run(ex, fx, FUND + 90 * M, [sig(sid=3, t=T0 + 4 * H), sig(sid=2, w=0.5, fresh=False)])            # trade 3 opens after
    ex.update_funding(FUND + 91 * M)
    assert ex.legs["2:BTC"]["funding"] == pytest.approx(float(fx.income[0]["income"]), abs=1e-8)
    assert not ex.legs["3:BTC"].get("funding") and not ex.trades[0]["funding"]


def test_a_trade_that_vanished_without_explanation_gets_no_later_funding_and_keeps_its_record(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.positions.clear()                                                          # gone, and no order of ours did it
    run(ex, fx, T0 + H, [sig(fresh=False)])
    assert ex.legs["1:BTC"]["state"] == "UNEXPLAINED" and g.halted() and not ex.trades
    for at, amount, i in ((T0 + M, "-0.01", 8), (FUND, "-0.05", 9)):               # one while it was held (read only later), one after it was gone
        fx.income.append(dict(symbol="BTCUSDT", incomeType="FUNDING_FEE", income=amount, asset="USDT", time=ms(at), tranId=i))
    ex.update_funding(FUND + M)
    sent = len(fx.writes())
    run(ex, fx, T0 + 24 * H, [sig(fresh=False)])                                  # at 24 hours it is looked at once more: still nothing there, nothing sent
    assert ex.legs["1:BTC"]["state"] == "UNEXPLAINED" and len([w for w in fx.writes()[sent:] if w[0] == "POST"]) == 0
    g.resume()                                                                    # a person looked at it; later the strategy trades again
    run(ex, fx, T0 + 25 * H, [sig(t=T0 + 24 * H)])
    old = ex.trades[-1]
    assert old["reason"] == "unexplained" and old["net_pnl"] is None and old["exit_price"] is None and ex.legs["1:BTC"]["state"] == "OPEN"
    ex.update_funding(T0 + 26 * H)
    assert old["funding"] == pytest.approx(-0.01) and not ex.legs["1:BTC"].get("funding")
    assert old["exit_ms"] == ms(T0 + H) and [u["amount"] for u in ex.funding["unallocated"]] == ["-0.05"]


def test_funding_that_cannot_be_read_never_stops_trading_and_is_caught_up_later(tmp_path):
    ex, fx, g = two_legs(tmp_path)
    fx.fund("BTCUSDT", 0.0001, 45200.0, ms(FUND))
    fx.script = [("GET", od.INCOME, ("http", 500, -1000))] * 3
    for i in range(3):
        ex.update_funding(FUND + (1 + 2 * i) * M)
    assert ex.funding["error"] and not ex.legs["1:BTC"].get("funding") and g.halted() is None and len(live_algos(fx)) == 2
    ex.update_funding(FUND + 10 * M)
    assert "error" not in ex.funding and sum(leg["funding"] for leg in ex.legs.values()) == pytest.approx(float(fx.income[0]["income"]), abs=1e-8)
