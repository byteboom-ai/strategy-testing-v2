"""Make FAKE market data so the code can be tested without internet.

    STRAT_DATA_DIR=/tmp/synth python scripts/make_synthetic.py

The numbers are random. Never read backtest results from this data as real performance.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import data_loader as dl  # noqa: E402
from src.config import DATA_DIR, UNIVERSE  # noqa: E402


def main(days: int = 900, seed: int = 7) -> None:
    rng = np.random.default_rng(seed)
    end = pd.Timestamp.now(tz="UTC").normalize()
    idx = pd.date_range(end=end - pd.Timedelta(hours=1), periods=days * 24, freq="1h")
    n = len(idx)
    vol = 0.006 * np.exp(np.cumsum(rng.normal(0, 0.015, n)) * 0.2)         # clustered volatility (per hour)
    drift = 0.00001 * np.sin(np.arange(n) / 2800.0)                           # slow regimes
    factor = rng.normal(0, 1, n) * vol + drift
    closes = {}
    for k, b in enumerate(UNIVERSE):
        beta = 1.0 if b == "BTC" else rng.uniform(0.7, 1.3)
        r = beta * factor + rng.normal(0, 0.003, n)
        px = (30000 if b == "BTC" else 100 * (k + 1)) * np.exp(np.cumsum(r))
        o = np.r_[px[0], px[:-1]]
        hi = np.maximum(o, px) * np.exp(np.abs(rng.normal(0, 0.002, n)))
        lo = np.minimum(o, px) * np.exp(-np.abs(rng.normal(0, 0.002, n)))
        df_h = pd.DataFrame({"open": o, "high": hi, "low": lo, "close": px, "volume": rng.uniform(1e3, 5e3, n)}, index=idx)
        agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
        df4, df1 = df_h.resample("4h").agg(agg), df_h.resample("1D").agg(agg)
        dl.save_candles(df_h, b, "1h")
        dl.save_candles(df4, b, "4h")
        dl.save_candles(df1, b, "1d")
        closes[b] = df1["close"]
        if b in ("BTC", "ETH"):                                    # spot trades at a small, mean-reverting basis
            basis = np.zeros(n)
            noise = rng.normal(0, 0.0004, n)
            for t in range(1, n):
                basis[t] = 0.97 * basis[t - 1] + noise[t]
            f = 1.0 + basis - 0.0003
            spot = pd.DataFrame({"open": o * f, "high": hi * f, "low": lo * f, "close": px * f, "volume": df_h["volume"]}, index=idx)
            dl.save_candles(spot, b, "1h", spot=True)

    btc = closes["BTC"]
    f_idx = pd.date_range(end=end - pd.Timedelta(hours=8), periods=days * 3, freq="8h")
    mom = btc.pct_change(7).reindex(f_idx.normalize()).fillna(0).to_numpy()
    for b in closes:                                              # funding for every perpetual, like the real download
        rate = 0.0001 + 0.0006 * mom + rng.normal(0, 0.00005, len(f_idx))
        dl.save_series(pd.Series(rate, index=f_idx), f"funding_{b}")

    fng = (50 + 250 * btc.pct_change(30).fillna(0) + rng.normal(0, 8, len(btc))).clip(3, 97).round()
    dl.save_series(fng, "fng")
    mvrv = (1 + 1.2 * (btc / btc.rolling(365, min_periods=30).mean() - 1)).clip(0.6, 4.0)
    dl.save_series(mvrv.fillna(1.5), "mvrv")
    news = pd.Series(rng.normal(0, 0.3, len(btc)), index=btc.index).rolling(2, min_periods=1).mean()
    dl.save_series(news, "news_sentiment")
    print(f"Synthetic data written to {DATA_DIR}")


if __name__ == "__main__":
    main()
