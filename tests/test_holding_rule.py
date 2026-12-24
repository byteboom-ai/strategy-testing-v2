"""The manager's rule on 1h execution: min 4h before a signal exit, max 24h, SL/TP immediate.

Signals are on a 4h grid (signal_hours=4) or 1d, execution on hand-made 1h candles.
"""
import numpy as np
import pandas as pd
import pytest

from src.config import ExecConfig
from src.engine import run_engine

START = pd.Timestamp("2025-01-01", tz="UTC")


def hourly(n, price=100.0, overrides=None):
    """Flat 1h candles; overrides = {hour_index: (open, high, low, close)}."""
    idx = pd.date_range(START, periods=n, freq="1h")
    arr = np.tile([price] * 4, (n, 1)).astype(float)
    for k, v in (overrides or {}).items():
        arr[k] = v
    df = pd.DataFrame(arr, columns=["open", "high", "low", "close"], index=idx)
    df["volume"] = 1.0
    return df


def signals(n_hours, per_signal_hours, vals):
    """`vals` = one weight per signal candle (candle k opens at hour k*per_signal_hours)."""
    idx = pd.date_range(START, periods=len(vals), freq=f"{per_signal_hours}h")
    return pd.DataFrame({"X": vals}, index=idx, dtype=float)


def cfg(**kw):
    base = dict(initial_capital=1000, fee_rate=0, slippage=0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5,
                min_hold_hours=4, max_hold_hours=24)
    base.update(kw)
    return ExecConfig(**base)


def run(df, t, c, sig_hours, **kw):
    return run_engine({"X": df}, t, c, sig_hours, exec_candles={"X": df}, exec_hours=1.0, **kw)


def test_signal_exit_is_deferred_until_four_hours():
    # 1h signals so the exit signal appears 1h after entry; the exit may only happen at hour 4 after the fill
    df = hourly(12)
    t = signals(12, 1, [1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    r = run(df, t, cfg(), 1.0)
    tr = r.trades.iloc[0]
    assert tr.reason == "signal" and tr.hold_hours == pytest.approx(4.0)
    assert tr.entry_time == START + pd.Timedelta(hours=1)
    assert tr.exit_bar == START + pd.Timedelta(hours=5)


def test_exit_signal_seen_three_hours_after_fill_waits_one_more_hour():
    df = hourly(12)
    t = signals(12, 1, [1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0])           # fill hour 1, exit signal visible at hour 4
    tr = run(df, t, cfg(), 1.0).trades.iloc[0]
    assert tr.hold_hours == pytest.approx(4.0) and tr.exit_bar == START + pd.Timedelta(hours=5)


def test_exit_signal_exactly_at_four_hours_is_allowed():
    df = hourly(12)
    t = signals(12, 1, [1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0, 0])           # fill hour 1, exit signal visible at hour 5
    tr = run(df, t, cfg(), 1.0).trades.iloc[0]
    assert tr.hold_hours == pytest.approx(4.0) and tr.exit_bar == START + pd.Timedelta(hours=5)


def test_flip_that_reverts_before_four_hours_is_ignored():
    df = hourly(14)
    t = signals(14, 1, [1, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1])      # exit signal for hours 1-2 only, then long again
    r = run(df, t, cfg(), 1.0)
    assert len(r.trades) == 1 and r.trades.iloc[0].reason == "end_of_data"


def test_stop_loss_is_active_immediately_inside_min_hold():
    df = hourly(10, overrides={2: (100, 100, 90, 95)})                 # hour 2, still inside the first 4 hours
    t = signals(10, 1, [1] * 10)
    r = run(df, t, cfg(sl_pct=0.05, tp_pct=0.5, reenter_after_sl_tp=False), 1.0)
    tr = r.trades.iloc[0]
    assert tr.reason == "sl" and tr.exit_price == pytest.approx(95.0) and tr.hold_hours < 4


def test_take_profit_in_the_entry_candle():
    df = hourly(6, overrides={1: (100, 120, 100, 110)})                # entry at hour 1 open, TP hit in that candle
    t = signals(6, 1, [1] * 6)
    tr = run(df, t, cfg(sl_pct=0.5, tp_pct=0.10, reenter_after_sl_tp=False), 1.0).trades.iloc[0]
    assert tr.reason == "tp" and tr.exit_price == pytest.approx(110.0) and tr.hold_hours == pytest.approx(1.0)


def test_force_close_at_24_hours_and_reentry():
    df = hourly(80)
    t = signals(80, 1, [1] * 80)
    r = run(df, t, cfg(), 1.0)
    done = r.trades[r.trades.reason == "time"]
    assert len(done) >= 2 and (done.hold_hours == 24).all()
    assert (r.trades.hold_hours <= 24).all()


def test_force_close_without_reentry():
    df = hourly(80)
    t = signals(80, 1, [1] * 80)
    r = run(df, t, cfg(reenter_after_time=False), 1.0)
    assert len(r.trades) == 1 and r.trades.iloc[0].reason == "time"


def test_daily_signal_executed_on_hourly_candles_waits_for_signal_close():
    # daily signal candle 0 closes at hour 24; the trade must start at hour 24 open, never earlier
    df = hourly(24 * 4)
    t = signals(96, 24, [1, 1, 0, 0])
    r = run(df, t, cfg(max_hold_hours=48), 24.0)
    assert r.trades.iloc[0].entry_time == START + pd.Timedelta(hours=24)


def test_daily_signal_exit_comes_after_min_hold_at_next_signal_open():
    df = hourly(24 * 5)
    t = signals(120, 24, [1, 1, 0, 0, 0])                              # exit signal visible from hour 72
    r = run(df, t, cfg(max_hold_hours=200), 24.0)
    tr = r.trades.iloc[0]
    assert tr.reason == "signal" and tr.exit_bar == START + pd.Timedelta(hours=72)
    assert tr.hold_hours == pytest.approx(48.0)


def test_4h_signal_forced_close_then_signal_still_on_reenters_next_hour():
    df = hourly(60)
    t = signals(60, 4, [1] * 15)
    r = run(df, t, cfg(), 4.0)
    first, second = r.trades.iloc[0], r.trades.iloc[1]
    assert first.reason == "time" and second.entry_time == first.exit_bar + pd.Timedelta(hours=1)


def test_unfinished_trade_is_labelled_end_of_data():
    df = hourly(10)
    t = signals(10, 1, [1] * 10)
    r = run(df, t, cfg(), 1.0)
    tr = r.trades.iloc[-1]
    assert tr.reason == "end_of_data" and bool(tr.incomplete) and tr.hold_hours < 24
    assert not r.trades.iloc[:-1].incomplete.any()


def test_no_trade_outside_rule_for_non_sl_tp_exits():
    rng = np.random.default_rng(1)
    n = 24 * 40
    px = 100 * np.exp(np.cumsum(rng.normal(0, 0.003, n)))
    idx = pd.date_range(START, periods=n, freq="1h")
    df = pd.DataFrame({"open": np.r_[px[0], px[:-1]], "high": px * 1.002, "low": px * 0.998, "close": px,
                       "volume": 1.0}, index=idx)
    t = pd.DataFrame({"X": rng.choice([0.0, 1.0], size=n // 4)}, index=pd.date_range(START, periods=n // 4, freq="4h"))
    r = run(df, t, cfg(sl_pct=0.02, tp_pct=0.03), 4.0)
    ok = r.trades[~r.trades.reason.isin(["sl", "tp", "end_of_data"])]
    assert len(ok) > 5
    sig = ok[ok.reason == "signal"]
    assert (sig.hold_hours >= 4 - 1e-9).all() and (r.trades.hold_hours <= 24 + 1e-9).all()


def test_funding_hourly_not_paid_to_trade_opened_at_the_settlement_instant():
    df = hourly(40)
    t = signals(40, 1, [1] * 40)
    # settlement exactly at hour 1 (the instant the trade is opened) and one at hour 9.5
    f = pd.Series([0.001, 0.001], index=[START + pd.Timedelta(hours=1), START + pd.Timedelta(hours=9, minutes=30)])
    r = run(df, t, cfg(), 1.0, funding={"X": f})
    assert r.trades.funding.sum() == pytest.approx(-1.0)               # only the 9:30 settlement, 0.1% of 1000 paid by the long
