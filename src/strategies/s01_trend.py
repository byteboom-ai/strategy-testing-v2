from __future__ import annotations

import pandas as pd

from ..data_loader import MarketData
from .base import Strategy


class TrendFollowing(Strategy):
    """Long BTC and ETH while the trend is up: close > SMA(fast) and SMA(fast) > SMA(slow)."""

    id, name, timeframe, bases = 1, "Trend following", "1d", ("BTC", "ETH")

    def __init__(self, fast: int = 50, slow: int = 200):
        self.fast, self.slow = fast, slow

    def signals(self, d: MarketData) -> pd.DataFrame:
        px = d.panel(self.timeframe, self.bases)
        f, s = px.rolling(self.fast).mean(), px.rolling(self.slow).mean()
        up = (px > f) & (f > s)
        return up.astype(float) / len(self.bases)
