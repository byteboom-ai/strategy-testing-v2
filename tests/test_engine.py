"""Hand-made candles so every engine rule can be checked by eye."""
import numpy as np
import pandas as pd
import pytest

from src.config import ExecConfig
from src.engine import run_engine


def make(ohlc, freq="1D"):
    idx = pd.date_range("2025-01-01", periods=len(ohlc), freq=freq, tz="UTC")
    df = pd.DataFrame(ohlc, columns=["open", "high", "low", "close"], index=idx)
    df["volume"] = 1.0
    return df


CFG = ExecConfig(initial_capital=1000, fee_rate=0.0, slippage=0.0, sl_mode="pct", sl_pct=0.05, tp_pct=0.10,
                 min_hold_hours=None, max_hold_hours=None)


def targets(df, vals):
    return pd.DataFrame({"X": vals}, index=df.index, dtype=float)


def test_flat_strategy_keeps_equity():
    df = make([[100, 101, 99, 100]] * 10)
    r = run_engine({"X": df}, targets(df, [0] * 10), CFG, 24.0)
    assert r.equity.iloc[-1] == pytest.approx(1000) and r.trades.empty


def test_long_take_profit_hit():
    df = make([[100, 100, 100, 100], [100, 111, 99, 105], [105, 106, 104, 105]])
    r = run_engine({"X": df}, targets(df, [1, 1, 1]), CFG, 24.0)
    t = r.trades.iloc[0]
    assert t.reason == "tp" and t.exit_price == pytest.approx(110.0)
    assert r.equity.iloc[1] == pytest.approx(1100)          # +10% on the whole account


def test_stop_loss_wins_when_both_hit_in_one_candle():
    df = make([[100, 100, 100, 100], [100, 120, 90, 100], [100, 100, 100, 100]])
    r = run_engine({"X": df}, targets(df, [1, 1, 1]), CFG, 24.0)
    assert r.trades.iloc[0].reason == "sl" and r.trades.iloc[0].exit_price == pytest.approx(95.0)


def test_short_stop_loss_and_pnl():
    df = make([[100, 100, 100, 100], [100, 106, 99, 104], [104, 104, 104, 104]])
    r = run_engine({"X": df}, targets(df, [-1, -1, -1]), CFG, 24.0)
    t = r.trades.iloc[0]
    assert t.reason == "sl" and t.exit_price == pytest.approx(105.0)
    assert r.equity.iloc[1] == pytest.approx(950)


def test_signal_uses_previous_close_and_enters_at_open():
    df = make([[100, 100, 100, 100], [110, 111, 109, 110], [110, 111, 109, 110]])
    r = run_engine({"X": df}, targets(df, [1, 0, 0]), CFG, 24.0)
    assert r.trades.iloc[0].entry_price == pytest.approx(110.0)   # open of the NEXT candle
    assert r.trades.iloc[0].reason == "signal"


def test_max_hold_daily_closes_same_candle():
    cfg = ExecConfig(initial_capital=1000, fee_rate=0, slippage=0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5,
                     min_hold_hours=None, max_hold_hours=24, reenter_after_time=False)
    df = make([[100, 101, 99, 102]] * 6)
    r = run_engine({"X": df}, targets(df, [1] * 6), cfg, 24.0)
    assert (r.trades.reason == "time").all() and (r.trades.bars_held == 1).all()
    assert len(r.trades) == 1                                    # no re-entry while the signal is unchanged


def test_fees_and_slippage_reduce_equity():
    cfg = ExecConfig(initial_capital=1000, fee_rate=0.001, slippage=0.001, sl_mode="pct", sl_pct=0.5, tp_pct=0.5,
                     min_hold_hours=None, max_hold_hours=None)
    df = make([[100, 100, 100, 100]] * 5)
    r = run_engine({"X": df}, targets(df, [1, 1, 0, 0, 0]), cfg, 24.0)
    assert r.equity.iloc[-1] < 1000
    assert r.trades.fees.iloc[0] == pytest.approx(2 * 1000 * 0.001, rel=0.01)


def test_funding_is_paid_by_longs():
    cfg = ExecConfig(initial_capital=1000, fee_rate=0, slippage=0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5,
                     min_hold_hours=None, max_hold_hours=None)
    df = make([[100, 100, 100, 100]] * 5)
    f = pd.Series([0.001], index=[df.index[2] + pd.Timedelta(hours=8)])
    r = run_engine({"X": df}, targets(df, [1] * 5), cfg, 24.0, funding={"X": f})
    assert r.trades.funding.sum() == pytest.approx(-1.0)          # 0.1% of 1000


def test_exposure_is_capped_at_max_gross():
    df = make([[100, 100, 100, 100]] * 4)
    t = pd.DataFrame({"X": [1, 1, 1, 1], "Y": [1, 1, 1, 1]}, index=df.index, dtype=float)
    r = run_engine({"X": df, "Y": df}, t, CFG, 24.0)
    assert r.trades.notional.sum() == pytest.approx(1000)
