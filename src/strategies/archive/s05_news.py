from __future__ import annotations

import pandas as pd

from ...data_loader import MarketData
from ...indicators import hold_state, zscore
from ..base import Strategy


class NewsTrading(Strategy):
    """ARCHIVED (see this folder's __init__.py). Long BTC when daily news sentiment jumps above its 30-day norm; flat when it fades.

    Needs data/news_sentiment.csv (columns: time, value; one score per day, -1 to +1).
    """

    id, name, timeframe, bases = 5, "News trading", "1d", ("BTC",)
    needs = ("news",)
    # Switched off on the manager's instruction: no suitable historical news source exists. The GitHub repository
    # arturoolivera/CryptoNewsImpactAnalysis was inspected and rejected (3 weeks of data from early 2024, no
    # license, scores trained on market returns). The signal code below is kept for when a source is approved.
    # skip_reason stays set, so a backtest of this class refuses to run even if somebody imports it by hand.
    skip_reason = "ARCHIVED: no usable news data source and never validated (candidate repository inspected and rejected)"

    def __init__(self, smooth: int = 3, window: int = 30, enter_z: float = 1.0, exit_z: float = 0.0):
        self.smooth, self.window, self.enter_z, self.exit_z = smooth, window, enter_z, exit_z

    def signals(self, d: MarketData) -> pd.DataFrame:
        self.check_data(d)
        px = d.panel(self.timeframe, self.bases)["BTC"]
        news = d.news.reindex(px.index).ffill()
        z = zscore(news.rolling(self.smooth).mean(), self.window)
        return pd.DataFrame({"BTC": hold_state(z > self.enter_z, z < self.exit_z)}, index=px.index)
