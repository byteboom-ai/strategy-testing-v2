"""RESEARCH ONLY. Download extra 1h history (BTC, ETH perpetuals) from Binance's PUBLIC market-data endpoint.

No API key, no account access, no orders. Writes ONLY into research/tf_experiment_1h/data/ (never into data/).
The 1h candles of data/ start 2026-06-04; the 1H experiment needs ~200 days of warm-up before the test window
(S1's 200-day average = 4,800 hourly candles), so this fetches the earlier hours and cuts the result at the last candle
data/ already has, so both datasets end at the same time.
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from src.data_loader import download_candles, load_all  # noqa: E402

OUT = Path(__file__).resolve().parent / "data"
COINS = ["BTC", "ETH"]
FROM = pd.Timestamp("2025-11-10", tz="UTC")


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    existing = load_all(COINS, timeframes=("1h",), spot_timeframes=())      # read-only
    days = int((pd.Timestamp.now(tz="UTC") - FROM).days) + 2
    for b in COINS:
        old = existing.candles["1h"][b]
        end = old.index[-1]
        print(f"{b}: downloading {days} days of 1h candles (public endpoint) ...")
        new = download_candles(b, "1h", days)
        new = new[new.index <= end]
        # --- validation ---------------------------------------------------------------------------------------
        ov = new.index.intersection(old.index)
        diff = float((new.loc[ov, ["open", "high", "low", "close"]] - old.loc[ov, ["open", "high", "low", "close"]]).abs().to_numpy().max())
        gaps = pd.date_range(new.index[0], new.index[-1], freq="1h", tz="UTC").difference(new.index)
        print(f"  range {new.index[0]} -> {new.index[-1]}  candles {len(new)}  (existing data/ ends {end})")
        print(f"  overlap with data/: {len(ov)} candles, max abs OHLC difference {diff:g}")
        print(f"  missing hours inside the range: {len(gaps)}  duplicates: {int(new.index.duplicated().sum())}")
        bad = new[(new["high"] < new["low"]) | (new[["open", "high", "low", "close"]] <= 0).any(axis=1) | new.isna().any(axis=1)]
        print(f"  invalid rows (high<low, non-positive, NaN): {len(bad)}")
        new.to_csv(OUT / f"candles_{b}_1h.csv", index_label="time")
        print(f"  saved {OUT / f'candles_{b}_1h.csv'}")


if __name__ == "__main__":
    main()
