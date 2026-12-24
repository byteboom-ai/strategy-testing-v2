"""Downloader logic against a FAKE exchange object: no network, no files."""
import time

import pandas as pd
import pytest

from src import data_loader as dl

H = 3_600_000


class FakeCandles:
    """Has 1h candles only from `listed_hours_ago` on; returns [since, since + limit candles)."""

    def __init__(self, listed_hours_ago):
        self.now = int(time.time() * 1000)
        self.first = (self.now // H - listed_hours_ago) * H
        self.calls = 0

    def fetch_ohlcv(self, sym, tf, since=None, limit=None):
        self.calls += 1
        start = max(self.first, -(-since // H) * H)
        end = min(since + limit * H, (self.now // H + 1) * H)
        return [[t, 1.0, 2.0, 0.5, 1.5, 10.0] for t in range(start, end, H)]


def test_empty_windows_are_skipped_not_treated_as_the_end():
    ex = FakeCandles(listed_hours_ago=30)             # nothing exists in the first ~3000 hours of the request
    df = dl.download_candles("BTC", "1h", 125, ex)
    assert len(df) >= 28 and df.index.is_monotonic_increasing and not df.index.duplicated().any()
    assert df.index[0] >= pd.Timestamp(ex.first, unit="ms", tz="UTC") - pd.Timedelta(hours=1)
    assert (df.index.to_series().diff().dropna() == pd.Timedelta(hours=1)).all()
    assert ex.calls >= 3                              # it stepped over the empty windows


def test_many_windows_are_stitched_without_gaps_or_duplicates():
    ex = FakeCandles(listed_hours_ago=5000)
    df = dl.download_candles("BTC", "1h", 150, ex)      # 3600 candles = 4 windows of 1000
    assert len(df) >= 3590 and ex.calls >= 4
    assert (df.index.to_series().diff().dropna() == pd.Timedelta(hours=1)).all() and not df.index.duplicated().any()


def test_no_data_at_all_is_an_error_not_an_empty_file():
    class Empty:
        def fetch_ohlcv(self, *a, **k):
            return []

    with pytest.raises(RuntimeError):
        dl.download_candles("BTC", "1h", 3, Empty())


def test_still_forming_candle_is_dropped():
    ex = FakeCandles(listed_hours_ago=500)
    df = dl.download_candles("BTC", "1h", 2, ex)
    assert df.index[-1] + pd.Timedelta(hours=1) <= pd.Timestamp.now(tz="UTC")


class FakeFunding:
    """Binance style: ascending from `since`, at most `limit` rows per call."""

    def __init__(self, n=700):
        now = int(time.time() * 1000)
        self.all = sorted((now // (8 * H) - i) * 8 * H for i in range(n))
        self.calls = 0

    def fetch_funding_rate_history(self, sym, since=None, limit=None, params=None):
        self.calls += 1
        rows = [t for t in self.all if t >= since][:limit]
        return [{"timestamp": t, "fundingRate": 0.0001} for t in rows]


def test_funding_pages_forward_from_since_until_now():
    ex = FakeFunding(1500)                              # 500 days of 8h settlements: needs two calls of 1000
    s = dl.download_funding("BTC", 400, ex)
    assert ex.calls >= 2 and s.index.is_monotonic_increasing and not s.index.duplicated().any()
    assert (s.index.to_series().diff().dropna() == pd.Timedelta(hours=8)).all()
    assert (s.index[-1] - s.index[0]).days >= 399


def test_funding_short_history_is_reported(capsys):
    s = dl.download_funding("BTC", 400, FakeFunding(270))
    assert len(s) == 270 and "covers only" in capsys.readouterr().out


def test_download_functions_use_binance():
    import ccxt

    assert dl._exchange().id == "binanceusdm" and dl._exchange(spot=True).id == "binance"
    assert ccxt.binanceusdm is not None


# --------------------------------------------------------------------------- funding timestamp jitter
class JitterFunding:
    """Binance really stamps settlements a few ms after the hour (e.g. 00:00:00.010)."""

    def __init__(self, n=300):
        now = int(time.time() * 1000)
        jit = [0, 10, 3, 26, 1, 0, 17]
        self.all = [t + jit[i % len(jit)] for i, t in enumerate(sorted((now // (8 * H) - k) * 8 * H for k in range(n)))]

    def fetch_funding_rate_history(self, sym, since=None, limit=None, params=None):
        return [{"timestamp": t, "fundingRate": 0.0001} for t in self.all if t >= since][:limit]


def test_funding_timestamps_are_rounded_to_the_minute():
    s = dl.download_funding("BTC", 90, JitterFunding())
    assert (s.index == s.index.round("min")).all()
    assert (s.index.to_series().diff().dropna() == pd.Timedelta(hours=8)).all()
    assert not s.index.duplicated().any()


def test_trade_entering_exactly_at_settlement_gets_same_funding_with_or_without_jitter():
    """A trade opened at 00:00 must not be paid the 00:00 settlement, whether Binance stamped it .000 or .010."""
    from src.config import ExecConfig
    from src.engine import run_engine

    start = pd.Timestamp("2025-01-01", tz="UTC")
    idx = pd.date_range(start, periods=40, freq="1h")
    df = pd.DataFrame({"open": 100.0, "high": 100.0, "low": 100.0, "close": 100.0, "volume": 1.0}, index=idx)
    t = pd.DataFrame({"X": [1.0] * 40}, index=idx)                         # signal on candle 0 -> entry at hour 1
    cfg = ExecConfig(initial_capital=1000, fee_rate=0, slippage=0, sl_mode="pct", sl_pct=0.5, tp_pct=0.5)
    ts = start + pd.Timedelta(hours=1)                                  # the settlement instant == entry instant
    out = []
    for jitter_ms in (0, 10, 26):
        raw = pd.Series([0.001, 0.001], index=[ts + pd.Timedelta(milliseconds=jitter_ms),
                                               start + pd.Timedelta(hours=9, minutes=30)])
        f = dl.normalize_funding_index(raw)
        out.append(run_engine({"X": df}, t, cfg, 1.0, funding={"X": f}, exec_candles={"X": df}, exec_hours=1.0).trades.funding.sum())
    assert out[0] == pytest.approx(out[1]) == pytest.approx(out[2])
    # and WITHOUT normalising, the jittered stamp would be classified as "inside" the bar (the bug we are guarding against)
    raw = pd.Series([0.001, 0.001], index=[ts + pd.Timedelta(milliseconds=10), start + pd.Timedelta(hours=9, minutes=30)])
    assert run_engine({"X": df}, t, cfg, 1.0, funding={"X": raw}, exec_candles={"X": df}, exec_hours=1.0).trades.funding.sum() != pytest.approx(out[0])


def test_load_all_normalises_funding_files_downloaded_before_the_fix(tmp_path, monkeypatch):
    monkeypatch.setattr(dl, "DATA_DIR", tmp_path)
    s = pd.Series([0.0001, 0.0002], index=pd.to_datetime(["2025-01-01 00:00:00.010", "2025-01-01 08:00:00.003"], utc=True))
    dl.save_series(s, "funding_BTC")
    d = dl.load_all(["BTC"], timeframes=(), spot_timeframes=())
    assert list(d.funding["BTC"].index) == [pd.Timestamp("2025-01-01 00:00", tz="UTC"), pd.Timestamp("2025-01-01 08:00", tz="UTC")]


# --------------------------------------------------------------------------- retry with exponential backoff
def test_retry_recovers_from_temporary_errors_with_growing_waits(monkeypatch):
    import ccxt

    waits = []
    monkeypatch.setattr(dl.time, "sleep", waits.append)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 4:
            raise ccxt.RequestTimeout("timeout")
        return "ok"

    assert dl.with_retry(flaky) == "ok" and calls["n"] == 4
    assert waits == [1.0, 2.0, 4.0]


def test_retry_gives_up_after_the_limit_and_caps_the_wait(monkeypatch):
    import ccxt

    waits = []
    monkeypatch.setattr(dl.time, "sleep", waits.append)

    def always():
        raise ccxt.NetworkError("down")

    with pytest.raises(ccxt.NetworkError):
        dl.with_retry(always, retries=9)
    assert len(waits) == 8 and max(waits) == dl.BACKOFF_MAX_S and waits[:5] == [1, 2, 4, 8, 16]


def test_retry_does_not_hide_real_errors(monkeypatch):
    import ccxt

    monkeypatch.setattr(dl.time, "sleep", lambda s: pytest.fail("must not wait for a non-network error"))

    def bad():
        raise ccxt.BadSymbol("nope")

    with pytest.raises(ccxt.BadSymbol):
        dl.with_retry(bad)


def test_download_candles_survives_a_temporary_error(monkeypatch):
    import ccxt

    monkeypatch.setattr(dl.time, "sleep", lambda s: None)
    ex = FakeCandles(listed_hours_ago=500)
    real, state = ex.fetch_ohlcv, {"fail": 2}

    def flaky(*a, **k):
        if state["fail"]:
            state["fail"] -= 1
            raise ccxt.ExchangeNotAvailable("503")
        return real(*a, **k)

    ex.fetch_ohlcv = flaky
    assert len(dl.download_candles("BTC", "1h", 5, ex)) >= 100
