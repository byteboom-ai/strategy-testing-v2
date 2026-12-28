"""The "why is this trade open" readings must agree with the strategies' own signals, never look ahead, and never break the dashboard."""
import json

import numpy as np
import pandas as pd
import pytest

from src import strategies
from src.data_loader import MarketData
from src.live import explain as ex


@pytest.fixture(scope="module")
def data():
    rng = np.random.default_rng(3)
    from src.config import UNIVERSE

    def frame(n, freq, seed_drift):
        idx = pd.date_range("2026-01-01", periods=n, freq=freq, tz="UTC")
        c = 100 * np.exp(np.cumsum(rng.normal(seed_drift, 0.03, n)))
        return pd.DataFrame(dict(open=c, high=c * 1.01, low=c * 0.99, close=c, volume=1.0), index=idx)

    days = pd.date_range("2026-01-01", periods=320, freq="1D", tz="UTC")
    wave = np.sin(np.arange(320) / 15)
    return MarketData(candles={"1d": {b: frame(320, "1D", 0.001) for b in UNIVERSE}, "4h": {b: frame(700, "4h", 0.0) for b in UNIVERSE}},
                      funding={b: pd.Series(0.0002 + 0.0003 * wave, index=days) for b in ("BTC", "ETH")},
                      fng=pd.Series(45 + 35 * wave, index=days), mvrv=pd.Series(1.7 + 1.2 * wave, index=days))


@pytest.mark.parametrize("st", strategies.get(), ids=lambda s: s.name)
def test_readings_agree_with_the_strategys_own_signal_at_every_sampled_candle(st, data):
    w = st.signals(data).fillna(0.0)
    seen = set()
    for when in w.index[-120::7]:
        for coin in st.bases[:4]:
            r = ex.read(st, data, coin, when)
            assert r["error"] == "" and pd.Timestamp(r["candle"]) == when
            assert r["on"] == (abs(w.loc[when, coin]) > 1e-9)
            assert r["strength"] is None or 0 <= r["strength"] <= 100
            if st.id in (1, 6, 9):                          # no memory: the signal is on exactly when every check is met
                assert all(c["ok"] for c in r["checks"]) == r["on"]
            seen.add(r["on"])
            json.dumps(r, allow_nan=False)
    assert seen                                             # something was compared


def test_an_entry_reading_does_not_change_when_later_candles_arrive(data):
    st = next(s for s in strategies.get() if s.id == 9)
    when = data.candles["4h"]["BTC"].index[-30]
    assert ex.read(st, data, "BTC", when) == ex.read(st, data.truncate(when), "BTC", when)


def test_missing_data_is_reported_not_raised():
    r = ex.read(strategies.get()[0], MarketData(), "BTC")
    assert r["on"] is None and "not available" in r["error"]


def test_confidence_follows_the_published_rule():
    good, bad = dict(trades=40, win_rate=55.0, return_pct=0.3), dict(trades=700, win_rate=41.0, return_pct=-0.2)
    assert ex.grade(80, good)["level"] == "High" and ex.grade(100, bad)["level"] == "Low" and ex.grade(10, good)["level"] == "Low"
    assert ex.grade(100, dict(good, trades=15))["level"] == "Medium" and ex.grade(None, good)["level"] == "Medium" and ex.grade(90, None)["level"] == "Medium"


def test_exit_text_admits_when_the_real_exit_time_is_unknown_or_late():
    assert "real exit was earlier" in ex.exit_text("sl", 119.4, "exchange order (found on recovery)")
    assert "closed late" in ex.exit_text("time", 119.4, "bot market order") and "late" not in ex.exit_text("time", 24.0, "bot market order")
