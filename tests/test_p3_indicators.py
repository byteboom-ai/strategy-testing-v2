"""Phase 3 indicators: checked against values worked out by hand or by a second, independent calculation. Completed candles only."""
import math

import numpy as np
import pandas as pd
import pytest

from src.live import manage_indicators as mi
from src.live.settings import ManageConfig
from tests.p3_helpers import H, candles

END = pd.Timestamp("2026-12-22 12:00", tz="UTC")


def trend(step=0.2, n=120, last=0.0):
    c = 100 + step * np.arange(n)
    c[-1] += last
    return candles(c, END)


def test_ema_by_hand():
    assert list(mi.ema(pd.Series([1.0, 2.0, 3.0]), 2).round(6)) == [1.0, 1.666667, 2.555556]          # alpha = 2/3


def test_roc_and_volume_ratio_by_hand():
    c = pd.Series([100.0] * 10 + [110.0, 99.0])
    assert mi.roc(c, 10).iloc[-2] == pytest.approx(0.10) and mi.roc(c, 10).iloc[-1] == pytest.approx(-0.01)
    v = pd.Series([100.0] * 20 + [300.0, 50.0])
    assert mi.volume_ratio(v, 20).iloc[-2] == pytest.approx(3.0)
    assert mi.volume_ratio(v, 20).iloc[-1] == pytest.approx(50 / ((19 * 100 + 300) / 20))             # the candle itself is not in its own average


def test_macd_is_ema12_minus_ema26_and_its_signal_is_ema9():
    c = pd.Series(100 + np.cumsum(np.sin(np.arange(80) / 3.0)))

    def loop(vals, n):
        a, out = 2 / (n + 1), [vals[0]]
        for v in vals[1:]:
            out.append(out[-1] + a * (v - out[-1]))
        return np.array(out)

    line = loop(list(c), 12) - loop(list(c), 26)
    m = mi.macd(c)
    assert np.allclose(m["macd"], line) and np.allclose(m["signal"], loop(list(line), 9)) and np.allclose(m["hist"], line - loop(list(line), 9))
    assert np.allclose(mi.macd(pd.Series([50.0] * 60)), 0.0)


def test_adx_against_a_second_calculation_and_it_ignores_direction():
    rng = np.random.default_rng(7)
    df = candles(100 + np.cumsum(rng.normal(0.05, 0.6, 150)), END, spread=0.4)
    n, a = 14, 1 / 14
    tr_s = pdm_s = mdm_s = adx = None
    for i in range(len(df)):
        h, l = df["high"].iloc[i], df["low"].iloc[i]
        if i == 0:
            tr, pdm, mdm = h - l, 0.0, 0.0
        else:
            pc, up, dn = df["close"].iloc[i - 1], h - df["high"].iloc[i - 1], df["low"].iloc[i - 1] - l
            tr = max(h - l, abs(h - pc), abs(l - pc))
            pdm, mdm = (up if up > dn and up > 0 else 0.0), (dn if dn > up and dn > 0 else 0.0)
        tr_s, pdm_s, mdm_s = (tr, pdm, mdm) if i == 0 else (tr_s + a * (tr - tr_s), pdm_s + a * (pdm - pdm_s), mdm_s + a * (mdm - mdm_s))
        pdi, mdi = 100 * pdm_s / tr_s, 100 * mdm_s / tr_s
        dx = 0.0 if pdi + mdi == 0 else 100 * abs(pdi - mdi) / (pdi + mdi)
        adx = dx if i == 0 else adx + a * (dx - adx)
    assert mi.adx(df).iloc[-1] == pytest.approx(adx) and mi.adx(df).iloc[: 2 * n].isna().all()
    up, down = trend(0.3), candles(100 - 0.3 * np.arange(120), END)
    assert mi.adx(up).iloc[-1] > 60 and mi.adx(down).iloc[-1] == pytest.approx(mi.adx(up).iloc[-1])      # strength only: a fall scores like a rise


def test_only_completed_candles_are_used():
    df = trend()
    forming = pd.DataFrame(dict(open=1.0, high=1.0, low=1.0, close=1.0, volume=9e9), index=[END])      # nonsense in the candle still forming
    both = pd.concat([df, forming])
    assert mi.snapshot(both, END + 59 * pd.Timedelta(minutes=1)) == mi.snapshot(df, END + 59 * pd.Timedelta(minutes=1))
    assert mi.snapshot(both, END + 59 * pd.Timedelta(minutes=1))["candle"] == (END - H).isoformat()
    assert mi.snapshot(both, END + H)["candle"] == END.isoformat()                                    # one hour later it has closed and counts
    assert len(mi.completed(both, END + H - pd.Timedelta(seconds=1))) == len(df)


@pytest.mark.parametrize("damage, why", [
    (lambda d: d.iloc[-(mi.MIN_CANDLES - 1):], "completed candles"),
    (lambda d: d.drop(columns="volume"), "no volume"),
    (lambda d: d.assign(close=d["close"].where(d.index != d.index[-3])), "missing or impossible"),
    (lambda d: d.assign(low=d["low"].where(d.index != d.index[-1], 0.0)), "missing or impossible"),
    (lambda d: d.iloc[:0], "no candles"),
    (lambda d: None, "no candles"),
])
def test_data_that_cannot_be_trusted_gives_not_ready_instead_of_a_number(damage, why):
    s = mi.snapshot(damage(trend()), END + pd.Timedelta(minutes=1))
    assert s["ready"] is False and why in s["why"] and mi.momentum_against(s, 1) == [] and "rsi" not in s


def test_old_candles_are_not_ready():
    assert mi.snapshot(trend(), END + 2 * H)["ready"] is True
    s = mi.snapshot(trend(), END + 2 * H + pd.Timedelta(seconds=1))
    assert s["ready"] is False and "newest completed candle" in s["why"]


def test_a_steady_trend_then_a_sharp_candle_against_it_turns_all_four_conditions():
    up = mi.snapshot(trend(0.2, last=-6.0), END)                 # rising for days, then one candle falls hard
    assert up["rsi_before"] == 100.0 and up["rsi"] < 50 and up["roc_before"] > 0 > up["roc"] and up["macd_hist"] < 0 and up["close_vs_ema20"] < 0
    assert up["cross"] == dict(rsi=-1, macd=-1, roc=-1, ema=-1)
    assert mi.momentum_against(up, 1) == ["rsi", "macd", "roc", "ema"] and mi.momentum_against(up, -1) == []       # bad for a long, not for a short
    down = mi.snapshot(trend(-0.2, last=6.0), END)
    assert down["cross"] == dict(rsi=1, macd=1, roc=1, ema=1)
    assert mi.momentum_against(down, -1) == ["rsi", "macd", "roc", "ema"] and mi.momentum_against(down, 1) == []


def test_a_steady_trend_turns_nothing_and_adx_is_never_a_condition():
    s = mi.snapshot(trend(0.2), END)
    assert s["cross"] == dict(rsi=0, macd=0, roc=0, ema=0) and mi.momentum_against(s, 1) == mi.momentum_against(s, -1) == []
    weak = dict(s, adx=5.0, adx_change_3=-30.0, adx_trend="falling")              # the trend lost all its strength: context, not a direction
    assert mi.momentum_against(weak, 1) == mi.momentum_against(weak, -1) == []
    assert "adx" not in s["cross"]


def test_atr_ratio_and_volume_ratio_and_candle_move():
    c = 100 + 0.1 * np.sin(np.arange(120))
    quiet = candles(c, END, spread=0.2)
    wild = quiet.copy()
    wild.iloc[-3:, wild.columns.get_loc("high")] += 8.0
    wild.iloc[-3:, wild.columns.get_loc("low")] -= 8.0
    wild.iloc[-1, wild.columns.get_loc("volume")] = 5000.0
    q, w = mi.snapshot(quiet, END), mi.snapshot(wild, END)
    assert q["atr_vs_average"] == pytest.approx(1.0, abs=0.05) and w["atr_vs_average"] > ManageConfig().atr_spike
    assert q["volume_vs_average"] == pytest.approx(1.0) and w["volume_vs_average"] == pytest.approx(5.0)
    assert q["atr_pct"] == pytest.approx(float(mi.atr(quiet).iloc[-1] / quiet["close"].iloc[-1]), rel=1e-6)
    assert q["candle_move"] == pytest.approx(quiet["close"].iloc[-1] / quiet["open"].iloc[-1] - 1, abs=1e-8)
    assert all(v is None or isinstance(v, (int, float, str, bool, dict)) and (not isinstance(v, float) or math.isfinite(v)) for v in w.values())


def test_recent_candles_for_the_picture():
    rows = mi.recent_candles(trend(), END + pd.Timedelta(minutes=5), 3)
    assert [r[0] for r in rows] == [(END - k * H).isoformat() for k in (3, 2, 1)] and len(rows[0]) == 6
    assert mi.recent_candles(trend().drop(columns="volume"), END, 3) == [] and mi.recent_candles(None, END, 3) == []
