"""Fee model: Binance perp taker 0.05%, Binance spot taker 0.10%, slippage 0.02% (assumption), per side."""
import numpy as np
import pandas as pd
import pytest

from src.carry_engine import run_carry
from src.config import ExecConfig
from src.engine import run_engine

START = pd.Timestamp("2025-01-01", tz="UTC")


def flat(n, price=100.0):
    idx = pd.date_range(START, periods=n, freq="1h")
    df = pd.DataFrame({"open": price, "high": price, "low": price, "close": price, "volume": 1.0}, index=idx)
    return df


def test_default_fee_assumptions():
    c = ExecConfig()
    assert c.fee_rate == 0.0005          # Binance USD-M perpetual taker
    assert c.spot_fee_rate == 0.001      # Binance spot taker
    assert c.slippage == 0.0002          # simulation assumption


def test_perp_trade_pays_perp_fee_on_entry_and_exit():
    df = flat(30)
    t = pd.DataFrame({"X": [1.0] * 30}, index=df.index)
    c = ExecConfig(initial_capital=1000, slippage=0.0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5)
    r = run_engine({"X": df}, t, c, 1.0, exec_candles={"X": df}, exec_hours=1.0)
    tr = r.trades.iloc[0]
    assert tr.fees == pytest.approx(2 * tr.notional * 0.0005, rel=1e-6)          # entry + exit, never the spot fee
    assert tr.fees > 0


def test_perp_slippage_is_charged_on_both_sides():
    df = flat(30)
    t = pd.DataFrame({"X": [1.0] * 30}, index=df.index)
    c = ExecConfig(initial_capital=1000, fee_rate=0.0, slippage=0.0002, sl_mode="pct", sl_pct=0.5, tp_pct=0.5)
    tr = run_engine({"X": df}, t, c, 1.0, exec_candles={"X": df}, exec_hours=1.0).trades.iloc[0]
    assert tr.gross_pnl == pytest.approx(-2 * 0.0002 * tr.notional, rel=0.01)   # flat price: only slippage, in and out


def test_carry_uses_config_spot_fee_by_default_and_pays_both_legs_in_and_out():
    px = flat(40)
    w = pd.DataFrame({"X": [1.0, 0.0] + [0.0] * 38}, index=px.index, dtype=float)
    c = ExecConfig(initial_capital=1000, slippage=0.0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5)
    tr = run_carry({"X": px}, {"X": px}, w, c, 1.0, {}, perp_leverage=1.0).trades.iloc[0]
    leg = tr.notional                                                            # one leg's notional
    expected = 2 * leg * (0.0005 + 0.001)                                        # (perp + spot) x (entry + exit)
    assert tr.fees == pytest.approx(expected, rel=1e-6)
    assert tr.fees / leg == pytest.approx(0.003)                                 # 0.30% of one leg's notional per round trip


def test_carry_spot_fee_can_still_be_overridden_and_is_distinct_from_perp_fee():
    px = flat(40)
    w = pd.DataFrame({"X": [1.0, 0.0] + [0.0] * 38}, index=px.index, dtype=float)
    c = ExecConfig(initial_capital=1000, slippage=0.0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5)
    a = run_carry({"X": px}, {"X": px}, w, c, 1.0, {}, perp_leverage=1.0, spot_fee=0.0).trades.iloc[0]
    assert a.fees == pytest.approx(2 * a.notional * 0.0005, rel=1e-6)            # perp legs only


def test_carry_strategy_default_takes_spot_fee_from_config():
    from src.strategies.s04_funding_carry import FundingCarry

    assert FundingCarry().spot_fee is None                                       # resolved to cfg.spot_fee_rate (0.10%) in run_carry
