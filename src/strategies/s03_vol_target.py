from __future__ import annotations

import numpy as np
import pandas as pd

from ..data_loader import MarketData
from ..indicators import realized_vol
from .base import Strategy


class VolatilityTargeting(Strategy):
    """Hold BTC, but shrink the position when volatility is high: weight = target_vol / realized_vol."""

    id, name, timeframe, bases = 3, "Volatility targeting", "1d", ("BTC",)

    def __init__(self, target_vol: float = 0.40, window: int = 20, max_weight: float = 1.0):
        self.target_vol, self.window, self.max_weight = target_vol, window, max_weight

    def signals(self, d: MarketData) -> pd.DataFrame:
        px = d.panel(self.timeframe, self.bases)["BTC"]
        vol = realized_vol(px, self.window, 365)
        w = (self.target_vol / vol).clip(upper=self.max_weight).replace([np.inf, -np.inf], np.nan)
        return pd.DataFrame({"BTC": w}, index=px.index).fillna(0.0)
