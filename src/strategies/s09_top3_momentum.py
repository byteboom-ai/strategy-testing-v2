from __future__ import annotations

import numpy as np
import pandas as pd

from ..config import UNIVERSE
from ..data_loader import MarketData
from .base import Strategy


class Top3Momentum(Strategy):
    """4h candles. Once a day (00:00 UTC) rank the coins by 7-day return and hold the top 3,
    a third of the account each (long only)."""

    id, name, timeframe = 9, "Top-3 coins (cross-sectional momentum)", "4h"
    bases = tuple(UNIVERSE)

    def __init__(self, lookback: int = 42, top_n: int = 3):  # 42 x 4h = 7 days
        self.lookback, self.top_n = lookback, top_n

    def signals(self, d: MarketData) -> pd.DataFrame:
        px = d.panel(self.timeframe, self.bases)
        rank = px.pct_change(self.lookback).rank(axis=1, ascending=False)
        pick = ((rank <= self.top_n) / self.top_n).astype(float)
        pick[rank.isna().any(axis=1)] = 0.0
        rebalance = pd.Series(px.index.hour == 0, index=px.index)
        pick = pick.where(rebalance, np.nan).ffill().fillna(0.0)
        return pick
