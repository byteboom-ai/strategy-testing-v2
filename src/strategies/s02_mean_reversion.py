from __future__ import annotations

import pandas as pd

from ..data_loader import MarketData
from ..indicators import hold_state, rsi, sma
from .base import Strategy


class MeanReversion(Strategy):
    """Buy BTC after a sharp drop (below the lower Bollinger band and RSI low), sell at the average."""

    id, name, timeframe, bases = 2, "Mean reversion", "1d", ("BTC",)

    def __init__(self, bb_n: int = 20, bb_k: float = 2.0, rsi_n: int = 14, rsi_max: float = 35.0):
        self.bb_n, self.bb_k, self.rsi_n, self.rsi_max = bb_n, bb_k, rsi_n, rsi_max

    def signals(self, d: MarketData) -> pd.DataFrame:
        px = d.panel(self.timeframe, self.bases)["BTC"]
        mid = sma(px, self.bb_n)
        lower = mid - self.bb_k * px.rolling(self.bb_n).std()
        r = rsi(px, self.rsi_n)
        state = hold_state((px < lower) & (r < self.rsi_max), px > mid)
        return pd.DataFrame({"BTC": state}, index=px.index)
