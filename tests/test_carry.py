"""Funding-carry simulator: real spot + perp prices, 4-24h rule, funding, SL/TP, baseline."""
import numpy as np
import pandas as pd
import pytest

from src.carry_engine import run_carry
from src.config import ExecConfig

START = pd.Timestamp("2025-01-01", tz="UTC")


def candles(n, price=100.0, overrides=None):
    idx = pd.date_range(START, periods=n, freq="1h")
    arr = np.tile([price] * 4, (n, 1)).astype(float)
    for k, v in (overrides or {}).items():
        arr[k] = v
    df = pd.DataFrame(arr, columns=["open", "high", "low", "close"], index=idx)
    df["volume"] = 1.0
    return df


def weights(vals, hours=1):
    return pd.DataFrame({"X": vals}, index=pd.date_range(START, periods=len(vals), freq=f"{hours}h"), dtype=float)


def cfg(**kw):
    base = dict(initial_capital=1000, fee_rate=0, slippage=0, sl_mode="pct", sl_pct=0.02, tp_pct=0.04,
                min_hold_hours=4, max_hold_hours=24)
    base.update(kw)
    return ExecConfig(**base)


def go(perp, spot, w, c, funding=None, sig_hours=1.0, **kw):
    return run_carry({"X": perp}, {"X": spot}, w, c, sig_hours, {"X": funding} if funding is not None else {},
                     perp_leverage=1.0, spot_fee=0.0, **kw)


def test_funding_is_collected_by_the_perp_short():
    px = candles(10)
    f = pd.Series([0.001], index=[START + pd.Timedelta(hours=5)])
    r = go(px, px, weights([1] * 10), cfg(), f)
    N = 1000 * 0.5                                                      # leverage 1: half the capital per leg
    assert r.trades.funding.sum() == pytest.approx(N * 0.001)
    assert r.equity.iloc[-1] == pytest.approx(1000 + N * 0.001)


def test_negative_funding_costs_money():
    px = candles(10)
    f = pd.Series([-0.001], index=[START + pd.Timedelta(hours=5)])
    r = go(px, px, weights([1] * 10), cfg(), f)
    assert r.trades.funding.sum() == pytest.approx(-500 * 0.001)


def test_uses_real_spot_and_perp_prices_for_pnl():
    perp = candles(10)
    spot = candles(10, overrides={k: (101, 101, 101, 101) for k in range(5, 10)})   # spot gains 1%, perp flat
    r = go(perp, spot, weights([1] * 10), cfg(max_hold_hours=None), None)
    tr = r.trades.iloc[0]
    assert tr.spot_entry == pytest.approx(100.0) and tr.reason == "end_of_data"
    assert tr.gross_pnl == pytest.approx(500 / 100 * 1.0)               # 5 units x $1 spot gain


def test_price_move_is_hedged_when_both_legs_move_together():
    up = {k: (110, 110, 110, 110) for k in range(3, 10)}
    r = go(candles(10, overrides=up), candles(10, overrides=up), weights([1] * 10), cfg(sl_pct=0.5, tp_pct=0.5,
           max_hold_hours=None), None)
    assert r.equity.iloc[-1] == pytest.approx(1000)


def test_exit_signal_deferred_for_four_hours():
    px = candles(14)
    r = go(px, px, weights([1, 0] + [0] * 12), cfg(), None)
    tr = r.trades.iloc[0]
    assert tr.reason == "signal" and tr.hold_hours == pytest.approx(4.0)


def test_force_close_after_24_hours_even_if_funding_still_pays():
    px = candles(60)
    r = go(px, px, weights([1] * 60), cfg(), None)
    done = r.trades[r.trades.reason == "time"]
    assert len(done) >= 1 and (done.hold_hours == 24).all()


def test_unrestricted_baseline_holds_through():
    px = candles(60)
    r = go(px, px, weights([1] * 60), cfg().unrestricted(), None)
    assert len(r.trades) == 1 and r.trades.iloc[0].reason == "end_of_data" and bool(r.trades.iloc[0].incomplete)


def test_stop_loss_on_combined_pnl_is_immediate():
    perp = candles(12, overrides={2: (100, 112, 100, 110)})             # perp spikes, spot stays flat (basis blow-out)
    r = go(perp, candles(12), weights([1] * 12), cfg(reenter_after_sl_tp=False), None)
    tr = r.trades.iloc[0]
    assert tr.reason == "sl" and tr.hold_hours < 4
    assert tr.gross_pnl == pytest.approx(-0.02 * 500)


def test_costs_charged_on_both_legs_both_ways():
    px = candles(12)
    c = cfg(fee_rate=0.0006, slippage=0.0002)
    r = run_carry({"X": px}, {"X": px}, weights([1, 0] + [0] * 10), c, 1.0, {}, perp_leverage=1.0, spot_fee=0.001)
    tr = r.trades.iloc[0]
    assert tr.fees == pytest.approx(2 * 500 * (0.0006 + 0.001), rel=0.02)
    assert tr.gross_pnl < 0                                             # slippage on four fills
    assert r.equity.iloc[-1] < 1000
