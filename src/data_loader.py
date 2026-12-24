"""Download and load market data.

Candles and funding come from Binance (USD-M perpetuals and spot) through ccxt: public endpoints, no API key needed.
Binance is the only exchange used (history and, later, demo trading).
Fear & Greed comes from alternative.me, MVRV from the free CoinMetrics community API.
News sentiment has no free historical source here, so it is read from a CSV you provide.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field

import pandas as pd

from .config import DATA_DIR, TIMEFRAMES, ccxt_spot_symbol, ccxt_symbol

TF_MS = {"1d": 86_400_000, "4h": 14_400_000, "1h": 3_600_000}


class MissingData(Exception):
    pass


# --------------------------------------------------------------------------- downloading
def _exchange(spot: bool = False):
    """Binance public market data: USD-M futures (perpetuals) or spot. No API key."""
    import ccxt

    opts = {"enableRateLimit": True, "timeout": HTTP_TIMEOUT_MS}
    return ccxt.binance(opts) if spot else ccxt.binanceusdm(opts)


HTTP_TIMEOUT_MS = 30_000    # per request; ccxt's default (10s) is too short for the 1.2 MB exchangeInfo reply
CANDLE_LIMIT = 1000    # Binance returns at most 1000 candles per call
FUNDING_LIMIT = 1000
RETRIES = 6             # attempts per request (temporary network errors only)
BACKOFF_S = 1.0         # first wait; doubles each attempt, capped at BACKOFF_MAX_S
BACKOFF_MAX_S = 30.0


def _retryable() -> tuple:
    """Exceptions that mean "try again": network/timeouts/rate limits, never bad symbols or bad parameters."""
    excs: list = [ConnectionError, TimeoutError]
    try:
        import ccxt

        excs.append(ccxt.NetworkError)          # includes RequestTimeout, ExchangeNotAvailable, DDoSProtection, RateLimitExceeded
    except ImportError:
        pass
    try:
        import requests

        excs.append(requests.exceptions.ConnectionError)
        excs.append(requests.exceptions.Timeout)
    except ImportError:
        pass
    return tuple(excs)


def with_retry(fn, *args, retries: int | None = None, **kwargs):
    """Call fn(*args, **kwargs); on a temporary network error wait 1s, 2s, 4s ... (max 30s) and try again."""
    retries = RETRIES if retries is None else retries
    excs = _retryable()
    for attempt in range(retries):
        try:
            return fn(*args, **kwargs)
        except excs as e:
            if attempt == retries - 1:
                raise
            wait = min(BACKOFF_S * 2 ** attempt, BACKOFF_MAX_S)
            print(f"  .. temporary error ({type(e).__name__}); retry {attempt + 1}/{retries - 1} in {wait:.0f}s")
            time.sleep(wait)


def normalize_funding_index(s: pd.Series) -> pd.Series:
    """Binance stamps settlements a few ms after the hour (00:00:00.010). Round to the nearest minute so a settlement
    at 00:00 is always exactly on the hour; the engine treats "exactly at a candle open" differently from "inside"."""
    if len(s) == 0:
        return s
    s = s.copy()
    s.index = pd.DatetimeIndex(s.index).round("min")
    return s[~s.index.duplicated(keep="last")].sort_index()


def download_candles(base: str, timeframe: str, days: int, ex=None, spot: bool = False, retries: int | None = None) -> pd.DataFrame:
    """Perpetual candles, or spot candles with spot=True (needed for the funding-carry spot leg).

    Walks forward in windows of CANDLE_LIMIT candles. An empty window (e.g. before a coin was listed) is skipped, not
    treated as the end of the data; the loop only ends when it reaches the present.
    """
    ex = ex or _exchange(spot)
    sym, step = (ccxt_spot_symbol(base) if spot else ccxt_symbol(base)), TF_MS[timeframe]
    now = int(time.time() * 1000)
    since = now - days * 86_400_000
    window = CANDLE_LIMIT * step
    rows: list[list[float]] = []
    while since < now:
        batch = with_retry(ex.fetch_ohlcv, sym, timeframe, since=since, limit=CANDLE_LIMIT, retries=retries)
        if not batch or batch[-1][0] < since:     # nothing (yet) in this window: move on to the next one
            since += window
            continue
        rows += batch
        since = batch[-1][0] + step
    if not rows:
        raise RuntimeError(f"No {timeframe} candles returned for {sym} in the last {days} days")
    df = pd.DataFrame(rows, columns=["ts", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("ts").sort_values("ts")
    df = df[df["ts"] + step <= now]  # drop the candle that is still forming
    df.index = pd.to_datetime(df.pop("ts"), unit="ms", utc=True)
    return df.astype(float)


def download_funding(base: str, days: int, ex=None, retries: int | None = None) -> pd.Series:
    """Funding rate per settlement (Binance USD-M, ascending from `since`, up to 1000 per call)."""
    ex = ex or _exchange()
    sym, now = ccxt_symbol(base), int(time.time() * 1000)
    since, seen = now - days * 86_400_000, {}
    while since < now:
        batch = with_retry(ex.fetch_funding_rate_history, sym, since=since, limit=FUNDING_LIMIT, retries=retries)
        new = {b["timestamp"]: float(b["fundingRate"]) for b in batch if b["timestamp"] >= since}
        if not new:
            break
        seen.update(new)
        since = max(new) + 1
    s = pd.Series({pd.to_datetime(t, unit="ms", utc=True): r for t, r in seen.items()}, dtype=float).sort_index()
    s = normalize_funding_index(s)
    have = (s.index[-1] - s.index[0]).days if len(s) > 1 else 0
    if have < days * 0.9:
        print(f"  !! funding {base}: covers only {have} of {days} days")
    return s


def download_fng() -> pd.Series:
    import requests

    r = with_retry(requests.get, "https://api.alternative.me/fng/?limit=0&format=json", timeout=30)
    r.raise_for_status()
    data = r.json()["data"]
    s = pd.Series(
        {pd.to_datetime(int(x["timestamp"]), unit="s", utc=True).normalize(): float(x["value"]) for x in data}
    ).sort_index()
    return s


def download_mvrv(days: int) -> pd.Series:
    import requests

    start = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    url = (
        "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
        f"?assets=btc&metrics=CapMVRVCur&frequency=1d&start_time={start}&page_size=10000"
    )
    r = with_retry(requests.get, url, timeout=60)
    r.raise_for_status()
    rows = r.json()["data"]
    s = pd.Series(
        {pd.to_datetime(x["time"], utc=True).normalize(): float(x["CapMVRVCur"]) for x in rows if x.get("CapMVRVCur")}
    ).sort_index()
    return s


def write_source_note(source: str) -> None:
    """Remember where data/ came from, so validate_data.py can report it."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "SOURCE.txt").write_text(f"{source}\ndownloaded {pd.Timestamp.now(tz='UTC'):%Y-%m-%d %H:%M} UTC\n")


def save_series(s: pd.Series, name: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    s.rename("value").to_csv(DATA_DIR / f"{name}.csv", index_label="time")


def save_candles(df: pd.DataFrame, base: str, tf: str, spot: bool = False) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    df.to_csv(DATA_DIR / f"{'spot' if spot else 'candles'}_{base}_{tf}.csv", index_label="time")


# --------------------------------------------------------------------------- loading
def _read_series(name: str) -> pd.Series | None:
    p = DATA_DIR / f"{name}.csv"
    if not p.exists():
        return None
    df = pd.read_csv(p, index_col=0, parse_dates=True)
    s = df.iloc[:, 0].astype(float)
    s.index = pd.to_datetime(s.index, utc=True)
    return s.sort_index()


@dataclass
class MarketData:
    candles: dict = field(default_factory=dict)   # tf -> {base: DataFrame}  (perpetual futures)
    spot: dict = field(default_factory=dict)      # tf -> {base: DataFrame}  (spot, for funding carry)
    funding: dict = field(default_factory=dict)   # base -> Series (rate per settlement)
    fng: pd.Series | None = None
    mvrv: pd.Series | None = None
    news: pd.Series | None = None

    def panel(self, tf: str, bases, field_: str = "close") -> pd.DataFrame:
        missing = [b for b in bases if b not in self.candles.get(tf, {})]
        if missing:
            raise MissingData(f"No {tf} candles for {missing}. Run scripts/download_data.py first.")
        return pd.concat({b: self.candles[tf][b][field_] for b in bases}, axis=1).dropna()

    def truncate(self, ts: pd.Timestamp) -> "MarketData":
        """Copy of the data as it was known at `ts` (used by the no-look-ahead test)."""
        cut = lambda x: None if x is None else x[x.index <= ts]  # noqa: E731
        return MarketData(
            candles={tf: {b: df[df.index <= ts] for b, df in d.items()} for tf, d in self.candles.items()},
            spot={tf: {b: df[df.index <= ts] for b, df in d.items()} for tf, d in self.spot.items()},
            funding={b: s[s.index <= ts] for b, s in self.funding.items()},
            fng=cut(self.fng), mvrv=cut(self.mvrv), news=cut(self.news),
        )


def load_all(bases, timeframes=("1d", "4h", "1h"), spot_timeframes=("1h",)) -> MarketData:
    d = MarketData()
    for tf in timeframes:
        if tf not in TIMEFRAMES:
            raise ValueError(tf)
        d.candles[tf] = {}
        for b in bases:
            p = DATA_DIR / f"candles_{b}_{tf}.csv"
            if p.exists():
                df = pd.read_csv(p, index_col=0, parse_dates=True)
                df.index = pd.to_datetime(df.index, utc=True)
                d.candles[tf][b] = df.sort_index()
    for tf in spot_timeframes:
        d.spot[tf] = {}
        for b in bases:
            p = DATA_DIR / f"spot_{b}_{tf}.csv"
            if p.exists():
                df = pd.read_csv(p, index_col=0, parse_dates=True)
                df.index = pd.to_datetime(df.index, utc=True)
                d.spot[tf][b] = df.sort_index()
    for b in bases:
        s = _read_series(f"funding_{b}")
        if s is not None:
            d.funding[b] = normalize_funding_index(s)
    d.fng, d.mvrv, d.news = _read_series("fng"), _read_series("mvrv"), _read_series("news_sentiment")
    return d
