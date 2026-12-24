"""Runs every strategy on synthetic data and checks there is no look-ahead.

Needs fake data first:  STRAT_DATA_DIR=/tmp/synth python scripts/make_synthetic.py
Run with:               STRAT_DATA_DIR=/tmp/synth python -m pytest -q
"""
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("STRAT_DATA_DIR", "/tmp/synth")

from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, UNIVERSE, ExecConfig  # noqa: E402
from src.data_loader import load_all  # noqa: E402


@pytest.fixture(scope="module")
def data():
    ddir = Path(os.environ["STRAT_DATA_DIR"])
    if not ((ddir / "candles_BTC_1d.csv").exists() and (ddir / "candles_BTC_1h.csv").exists()
            and (ddir / "spot_BTC_1h.csv").exists()):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_synthetic.py")], check=True)
    return load_all(UNIVERSE)


@pytest.mark.parametrize("st", strategies.get(), ids=lambda s: s.name)
def test_runs_and_is_sane(data, st):
    end = data.candles["1d"]["BTC"].index[-1]
    r = st.backtest(data, ExecConfig(), end - pd.Timedelta(days=BACKTEST_DAYS))
    assert np.isfinite(r.equity).all() and (r.equity > 0).all()
    assert r.equity.index.is_monotonic_increasing


@pytest.mark.parametrize("st", strategies.get(), ids=lambda s: s.name)
def test_holding_rule_holds_for_every_strategy(data, st):
    """4h minimum for signal exits, 24h maximum for everything that is not an unfinished end-of-data trade."""
    end = data.candles["1d"]["BTC"].index[-1]
    r = st.backtest(data, ExecConfig(), end - pd.Timedelta(days=BACKTEST_DAYS))
    t = r.trades
    assert len(t) > 0, f"{st.name}: no trades on synthetic data"
    done = t[~t.incomplete.astype(bool)]
    assert (done.hold_hours <= 24 + 1e-9).all()
    assert (done[done.reason == "signal"].hold_hours >= 4 - 1e-9).all()
    assert set(done.reason) <= {"signal", "sl", "tp", "time"}
    assert r.bar_hours == 1.0                                     # executed on 1h candles


@pytest.mark.parametrize("st", strategies.get(), ids=lambda s: s.name)
def test_unrestricted_baseline_runs_and_is_labelled(data, st):
    end = data.candles["1d"]["BTC"].index[-1]
    r = st.backtest(data, ExecConfig(), end - pd.Timedelta(days=BACKTEST_DAYS), limits=False)
    assert np.isfinite(r.equity).all() and (r.equity > 0).all()
    assert (r.trades.reason != "time").all()


def test_funding_carry_is_bound_by_the_rule_and_has_a_separate_baseline(data):
    fc = [s for s in strategies.get() if s.id == 4][0]
    end = data.candles["1d"]["BTC"].index[-1]
    start = end - pd.Timedelta(days=BACKTEST_DAYS)
    real, base = fc.backtest(data, ExecConfig(), start), fc.backtest(data, ExecConfig(), start, limits=False)
    assert real.name == "Funding carry" and "unrestricted" in base.name
    assert (real.trades[~real.trades.incomplete.astype(bool)].hold_hours <= 24).all()
    assert base.trades.hold_hours.max() > 24                      # the baseline is allowed to hold longer


@pytest.mark.parametrize("st", strategies.get(), ids=lambda s: s.name)
def test_no_lookahead(data, st):
    """Signals for past candles must not change when future data is removed."""
    full = st.signals(data)
    cut = full.index[int(len(full) * 0.8)]
    part = st.signals(data.truncate(cut))
    common = part.index[part.index <= cut]
    a = full.loc[common].fillna(0.0).to_numpy()
    b = part.loc[common].fillna(0.0).to_numpy()
    assert np.allclose(a, b, atol=1e-9), f"{st.name} changes past signals when future data is cut"


def test_news_trading_is_skipped_and_the_rest_run():
    assert [st.id for st in strategies.get()] == [1, 2, 3, 4, 6, 7, 8, 9, 10]
    news = strategies.get({5}, include_skipped=True)[0]
    assert news.skip_reason and strategies.get({5}) == []
    from src.strategies.base import StrategySkipped

    with pytest.raises(StrategySkipped):
        news.backtest(None, ExecConfig(), None)
