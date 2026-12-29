"""Phase 5: the breakeven price WITH costs. Real entry fill and entry fee, estimated exit fee, slippage allowance, funding so far.

A missing figure gives no breakeven (never a guessed one). Long and short. The result is checked against the profit arithmetic of
accounting.py: a stop that fills where breakeven says ends at zero, and the price on the grid never ends below zero.
"""
import math
from decimal import Decimal

import pytest

from src.live import accounting as acc
from src.live.breakeven import breakeven
from tests.p3_helpers import T1, at, trade
from tests.p5_helpers import Clock, lines, look, setup5

SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
OK = dict(entry_price=45010.0, qty="0.003", qty_open="0.003", entry_fee=0.054012, exit_fee_rate=0.0005, slippage=0.0005, funding=0.0, tick="0.1")


def net_at(d, be, stop_price):
    """The trade's net result if a stop at `stop_price` fires and fills worse by the slippage allowance (accounting.py's own arithmetic)."""
    fill = stop_price * (1 - d * OK["slippage"])
    q = float(OK["qty"])
    entry = dict(px=OK["entry_price"], fee=be["parts"]["entry_fee"], exact=True, read=True)
    exits = [dict(px=fill, fee=fill * q * OK["exit_fee_rate"], qty=q, exact=True, read=True)]
    return acc.trade_result(d, q, entry, exits, be["parts"]["funding_so_far"])["net"]


def test_long_by_hand():
    b = breakeven(direction=1, **OK)
    fill = (45010.0 * 0.003 + 0.054012) / (0.003 * 0.9995)                    # 45050.53...
    assert b["ok"] and b["parts"]["fill_needed"] == pytest.approx(fill) and b["parts"]["before_grid"] == pytest.approx(fill / 0.9995)
    assert b["price"] == 45073.1 and b["price"] >= fill / 0.9995 > 45010.0      # moved UP onto the grid: never on the losing side
    assert b["parts"]["exit_fee_estimate"] == pytest.approx(fill * 0.003 * 0.0005) and b["parts"]["entry_fee"] == 0.054012


def test_short_by_hand():
    b = breakeven(direction=-1, **OK)
    fill = (45010.0 * 0.003 - 0.054012) / (0.003 * 1.0005)                    # 44969.5...
    assert b["ok"] and b["parts"]["fill_needed"] == pytest.approx(fill) and b["parts"]["before_grid"] == pytest.approx(fill / 1.0005)
    assert b["price"] == 44947.0 and b["price"] <= fill / 1.0005 < 45010.0      # moved DOWN onto the grid


@SIDES
@pytest.mark.parametrize("funding", [0.0, -0.08, 0.05], ids=["no funding", "funding paid", "funding received"])
def test_a_stop_at_breakeven_ends_at_zero_or_just_above(d, funding):
    b = breakeven(direction=d, **dict(OK, funding=funding))
    assert b["ok"]
    assert net_at(d, b, b["parts"]["before_grid"]) == pytest.approx(0.0, abs=1e-9)          # exactly breakeven before the grid
    assert 0 <= net_at(d, b, b["price"]) < 0.1 * 0.003 * 1.01                                 # on the grid: at most one grid step better
    assert net_at(d, b, b["price"] - d * 0.1) < 0                                           # one step towards the entry already loses


@SIDES
def test_funding_paid_moves_breakeven_away_from_the_entry_and_funding_received_towards_it(d):
    none, paid, got = (breakeven(direction=d, **dict(OK, funding=f))["price"] for f in (0.0, -0.08, 0.08))
    assert d * (paid - none) > 0 and d * (none - got) > 0


@SIDES
def test_every_cost_makes_breakeven_harder(d):
    base = breakeven(direction=d, **OK)["price"]
    for more in (dict(entry_fee=0.2), dict(exit_fee_rate=0.002), dict(slippage=0.002)):
        assert d * (breakeven(direction=d, **dict(OK, **more))["price"] - base) > 0, more
    free = breakeven(direction=d, **dict(OK, entry_fee=0, exit_fee_rate=0, slippage=0))
    assert free["price"] == 45010.0                                                         # with no costs at all it is the entry price


@SIDES
@pytest.mark.parametrize("change, code", [
    (dict(entry_price=None), "entry_unknown"), (dict(entry_price=0), "entry_unknown"), (dict(entry_price=-5), "entry_unknown"),
    (dict(entry_price=float("nan")), "entry_unknown"), (dict(entry_price="abc"), "entry_unknown"), (dict(entry_price=True), "entry_unknown"),
    (dict(qty=None), "qty_unknown"), (dict(qty="0"), "qty_unknown"), (dict(qty_open=None), "qty_unknown"),
    (dict(qty_open="0.002"), "partly_closed"),
    (dict(entry_fee=None), "entry_fee_unknown"), (dict(entry_fee=-0.01), "entry_fee_unknown"), (dict(entry_fee=float("inf")), "entry_fee_unknown"),
    (dict(exit_fee_rate=None), "exit_fee_unknown"), (dict(exit_fee_rate=-0.001), "exit_fee_unknown"), (dict(exit_fee_rate=0.06), "exit_fee_unknown"),
    (dict(slippage=None), "slippage_unknown"), (dict(slippage=0.06), "slippage_unknown"), (dict(slippage=-0.001), "slippage_unknown"),
    (dict(funding=None), "funding_unknown"), (dict(funding=float("nan")), "funding_unknown"), (dict(funding="?"), "funding_unknown"),
    (dict(tick=None), "grid_unknown"), (dict(tick="0"), "grid_unknown"), (dict(tick=-0.1), "grid_unknown"),
])
def test_a_missing_or_impossible_figure_gives_no_breakeven_instead_of_a_guess(d, change, code):
    b = breakeven(direction=d, **dict(OK, **change))
    assert b == dict(ok=False, code=code, why=b["why"], price=None, parts=None) and b["why"]


@pytest.mark.parametrize("direction", [0, 2, None, "long", True, 1.5])
def test_an_unknown_side_gives_no_breakeven(direction):
    assert breakeven(direction=direction, **OK)["code"] == "side_unknown"


def test_costs_larger_than_the_trade_give_no_breakeven():
    assert breakeven(direction=-1, **dict(OK, entry_fee=500.0))["code"] == "impossible"
    assert breakeven(direction=1, **dict(OK, funding=500.0))["code"] == "impossible"


def test_it_never_raises_whatever_it_is_given():
    junk = [None, 0, -1, 1e999, float("nan"), "", "x", [], {}, object(), True, Decimal("NaN"), 10 ** 400]
    for i, a in enumerate(junk):
        for b in junk[i % 3::3]:
            out = breakeven(direction=1 if i % 2 else -1, entry_price=a, qty=b, qty_open=b, entry_fee=a, exit_fee_rate=b, slippage=a, funding=b, tick=a)
            assert out["ok"] is False and out["price"] is None
    assert not math.isnan(breakeven(direction=1, **OK)["price"])


# ====================================================================== in the decision layer
@SIDES
def test_the_mock_proposes_breakeven_with_costs_at_the_first_milestone(tmp_path, d):
    t = trade(d, sl=100 - 3 * d)
    e = setup5(tmp_path, t=t)
    look(e, T1, at(d, 100, 0.012))
    (r,) = lines(tmp_path)
    assert r["decision"] == "UPDATE_STOP_LOSS" and r["stop_price"] == pytest.approx(100 + 0.2 * d)      # not the plain entry price of Phase 4
    be = r["breakeven"]
    assert be["ok"] and be["price"] == pytest.approx(100 + 0.2 * d) and be["parts"]["entry_fee"] == pytest.approx(0.003 * 100 * 0.0005)
    assert e.layer.breakeven_of(dict(t, funding=-0.01), T1)["price"] == pytest.approx(100 + 3.5 * d)       # 0.01 paid on 0.003 coin: (0.3 + 0.00015 + 0.01) / (0.003 x 0.9995) / 0.9995 = 103.49 -> 103.5


@pytest.mark.parametrize("change, code", [(dict(entry_fee=None), "entry_fee_unknown"), (dict(qty="0.002"), "partly_closed"),
                                          (dict(qty_filled=None), "qty_unknown"), (dict(funding=None), "funding_unknown")])
def test_without_the_cost_figures_the_mock_proposes_no_stop(tmp_path, change, code):
    t = dict(trade(sl=97.0), **change)
    e = setup5(tmp_path, t=t)
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["decision"] == "HOLD" and r["stop_price"] is None and code in r["model_reason"]
    assert r["breakeven"]["ok"] is False and r["breakeven"]["code"] == code and r["stop_kept"] == 97.0 and r["actionable"] is False


@pytest.mark.parametrize("funding, why", [
    (None, "not connected"), (lambda: dict(checked_until=None, error=None), "not been read yet"),
    (lambda: dict(checked_until=T1.timestamp() * 1000, error="DemoError at 10:00"), "read failed"),
    (lambda: dict(checked_until=(T1.timestamp() - 901) * 1000, error=None), "too old"),
    (lambda: 1 / 0, "cannot be read"),
])
def test_funding_counts_as_known_only_when_the_bot_read_it_recently(tmp_path, funding, why):
    e = setup5(tmp_path, funding=funding)
    be = e.layer.breakeven_of(e.trade, T1)
    assert be["ok"] is False and be["code"] == "funding_unknown" and why in be["why"]
    look(e, T1, 101.2)
    assert lines(tmp_path)[0]["decision"] == "HOLD"                                  # so no stop is proposed


def test_funding_read_just_inside_the_limit_counts(tmp_path):
    e = setup5(tmp_path, funding=lambda: dict(checked_until=(T1.timestamp() - 899) * 1000, error=None))
    assert e.layer.breakeven_of(e.trade, T1)["ok"] is True


def test_without_an_exit_fee_rate_there_is_no_breakeven(tmp_path):
    e = setup5(tmp_path, fee=None, clock=Clock())
    assert e.layer.breakeven_of(e.trade, T1)["code"] == "exit_fee_unknown"


def test_a_calculation_that_breaks_gives_no_breakeven_and_does_not_raise(monkeypatch):
    from src.live import breakeven as be
    monkeypatch.setattr(be, "_work", lambda *a: 1 / 0)
    out = be.breakeven(direction=1, **OK)
    assert out["ok"] is False and out["code"] == "breakeven_error" and out["price"] is None


def test_an_entry_fee_the_records_do_not_hold_is_not_taken_as_zero(tmp_path):
    from src.live import triggers as tg
    leg = dict(key="1:BTC", coin="BTC", dir=1, ids=dict(E="E-1-BTC-L-26122210-V2", S="S-1-BTC-L-26122210-V2"), state="OPEN", qty="0.003",
               entry_price=100.0, fill_time=T1.isoformat(), sl_price="97", protect=dict(S="NEW"), entry_fee=None)       # the fills could not be read
    (t,) = tg.trades_from_legs({"1:BTC": leg})
    e = setup5(tmp_path)
    assert t["entry_fee"] is None and e.layer.breakeven_of(t, T1)["code"] == "entry_fee_unknown"
    (t,) = tg.trades_from_legs({"1:BTC": dict(leg, entry_fee=0.00015, funding=-0.002)})
    assert e.layer.breakeven_of(t, T1)["ok"] and e.layer.breakeven_of(t, T1)["parts"]["funding_so_far"] == -0.002
    (t,) = tg.trades_from_legs({"1:BTC": dict(leg, entry_fee=0.00015, remaining="0.001")})                             # part of it was closed
    assert e.layer.breakeven_of(t, T1)["code"] == "partly_closed"
