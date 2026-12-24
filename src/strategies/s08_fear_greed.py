from __future__ import annotations

import pandas as pd

from ..data_loader import MarketData
from ..indicators import hold_state
from .base import Strategy


class FearAndGreed(Strategy):
    """Contrarian: buy BTC in extreme fear, sell when the mood is back to neutral/greedy."""

    id, name, timeframe, bases = 8, "Fear & Greed", "1d", ("BTC",)
    needs = ("fng",)

    def __init__(self, buy_at_or_below: float = 25.0, sell_at_or_above: float = 55.0):
        self.buy, self.sell = buy_at_or_below, sell_at_or_above

    def signals(self, d: MarketData) -> pd.DataFrame:
        self.check_data(d)
        px = d.panel(self.timeframe, self.bases)["BTC"]
        f = d.fng.reindex(px.index).ffill()
        return pd.DataFrame({"BTC": hold_state(f <= self.buy, f >= self.sell)}, index=px.index)
