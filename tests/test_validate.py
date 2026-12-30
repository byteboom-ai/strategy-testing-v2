"""The offline data validator: clean synthetic data passes, each kind of damage is caught."""
import copy
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from src import validate as v
from src.config import DATA_DIR, UNIVERSE
from src.data_loader import load_all

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def clean():
    ok = all((DATA_DIR / f).exists() for f in ("candles_BTC_1d.csv", "candles_BTC_1h.csv", "spot_BTC_1h.csv"))
    if not ok:
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_synthetic.py")], check=True)
    return load_all(UNIVERSE)


def run(d):
    issues, table = v.validate(d)
    return issues, table.set_index("n")["status"].to_dict()


def fails(issues, text):
    return [i for i in issues if i.level == "FAIL" and text in i.message]


def test_clean_synthetic_data_is_ready(clean):
    issues, status = run(clean)
    assert not [i for i in issues if i.level == "FAIL"], [i for i in issues if i.level == "FAIL"]
    assert status == {n: "READY" for n in (1, 2, 3, 4, 6, 7, 8, 9, 10)}                # number 5 (News trading, archived) is not in the table


def test_missing_hours_are_caught(clean):
    d = copy.deepcopy(clean)
    h = d.candles["1h"]["SOL"]
    d.candles["1h"]["SOL"] = h.drop(h.index[-3000:-2850])                 # 150 missing hours in the test window
    issues, status = run(d)
    assert fails(issues, "missing candles") and status[9] == "BLOCKED" and status[1] == "READY"


def test_duplicates_are_caught(clean):
    d = copy.deepcopy(clean)
    h = d.candles["1h"]["BTC"]
    d.candles["1h"]["BTC"] = pd.concat([h, h.iloc[[-100]]]).sort_index()
    assert fails(run(d)[0], "duplicate")


def test_misaligned_timestamps_are_caught(clean):
    d = copy.deepcopy(clean)
    h = d.candles["1h"]["ETH"].copy()
    h.index = h.index + pd.Timedelta(minutes=30)
    d.candles["1h"]["ETH"] = h
    assert fails(run(d)[0], "not aligned")


def test_impossible_ohlc_is_caught(clean):
    d = copy.deepcopy(clean)
    h = d.candles["1h"]["BTC"].copy()
    h.iloc[-50, h.columns.get_loc("high")] = h.iloc[-50]["low"] * 0.5
    d.candles["1h"]["BTC"] = h
    assert fails(run(d)[0], "impossible OHLC")


def test_1h_that_disagrees_with_daily_is_caught(clean):
    d = copy.deepcopy(clean)
    d.candles["1h"]["BTC"] = d.candles["1h"]["BTC"] * 1.05
    assert fails(run(d)[0], "disagrees with 1h")


def test_spot_that_does_not_match_perp_is_caught(clean):
    d = copy.deepcopy(clean)
    d.spot["1h"]["BTC"] = d.spot["1h"]["BTC"] * 1.2
    issues, status = run(d)
    assert fails(issues, "median basis") and status[4] == "BLOCKED"


def test_short_btc_eth_funding_history_blocks_every_strategy_that_trades_them(clean):
    d = copy.deepcopy(clean)
    for b in ("BTC", "ETH"):
        s = d.funding[b]
        d.funding[b] = s[s.index >= s.index[-1] - pd.Timedelta(days=60)]       # far less than the 180-day window needs
    issues, status = run(d)
    assert fails(issues, "covers only") and status[4] == "BLOCKED"
    # funding is charged on every perpetual trade, and every strategy trades BTC or ETH, so all are blocked
    assert all(st == "BLOCKED" for n, st in status.items() if n != 5)


def test_missing_funding_for_one_altcoin_blocks_only_the_strategy_that_trades_it(clean):
    d = copy.deepcopy(clean)
    del d.funding["SOL"]
    issues, status = run(d)
    assert fails(issues, "no data") and status[9] == "BLOCKED"
    assert all(st == "READY" for n, st in status.items() if n not in (9, 5))


def test_news_data_is_not_required_and_the_archived_news_strategy_is_not_in_the_table(clean):
    d = copy.deepcopy(clean)
    d.news = None
    issues, status = run(d)
    assert not [i for i in issues if i.level == "FAIL"] and 5 not in status and len(status) == 9


def test_irregular_funding_spacing_is_reported(clean):
    d = copy.deepcopy(clean)
    s = d.funding["BTC"]
    d.funding["BTC"] = s.drop(s.index[-300:-290])
    assert any(i.level == "FAIL" and "gaps longer" in i.message for i in run(d)[0])


def test_funding_timestamps_not_normalised_are_a_failure(clean):
    d = copy.deepcopy(clean)
    s = d.funding["ETH"].copy()
    s.index = s.index + pd.Timedelta(milliseconds=10)
    d.funding["ETH"] = s
    assert fails(run(d)[0], "not on the hour")


def test_all_ten_funding_series_are_checked_for_coverage_spacing_and_duplicates(clean):
    assert set(clean.funding) == set(UNIVERSE) and len(UNIVERSE) == 10
    issues, _ = run(clean)
    infos = [i for i in issues if i.dataset.startswith("funding ")]
    assert {i.dataset.split()[1] for i in infos} == set(UNIVERSE)
    for b in UNIVERSE:
        s = clean.funding[b]
        assert not s.index.duplicated().any() and (s.index == s.index.round("min")).all()
        assert (s.index.to_series().diff().dropna() == pd.Timedelta(hours=8)).all()
        assert (s.index[-1] - s.index[0]).days >= 180


def test_mvrv_signal_does_not_use_same_day_value(clean):
    from src import strategies

    st = [s for s in strategies.get() if s.id == 7][0]
    base = st.signals(clean)
    d = copy.deepcopy(clean)
    day = base.index[-100]
    d.mvrv = d.mvrv.copy()
    d.mvrv.loc[d.mvrv.index == day] = 0.1 if d.mvrv.loc[day] > 0.5 else 5.0   # flips the buy/sell condition for that day only
    changed = st.signals(d)
    assert (changed.loc[:day] == base.loc[:day]).all().all()                   # day D's own value does not move signals up to and including day D
