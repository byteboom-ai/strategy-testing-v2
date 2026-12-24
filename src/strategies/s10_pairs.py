from __future__ import annotations

import numpy as np
import pandas as pd

from ..data_loader import MarketData
from ..indicators import two_sided_state
from .base import Strategy


class PairsTrading(Strategy):
    """ETH vs BTC. The spread is ETH minus beta x BTC (log prices, rolling 60 days). When it is
    stretched (|z| > 2) bet on it snapping back: short the rich coin, long the cheap one."""

    id, name, timeframe, bases = 10, "Pairs trading", "1d", ("BTC", "ETH")

    def __init__(self, window: int = 60, enter_z: float = 2.0, exit_z: float = 0.5, stop_z: float = 4.0):
        self.window, self.enter_z, self.exit_z, self.stop_z = window, enter_z, exit_z, stop_z

    def signals(self, d: MarketData) -> pd.DataFrame:
        lp = np.log(d.panel(self.timeframe, self.bases))
        x, y = lp["BTC"], lp["ETH"]
        beta = x.rolling(self.window).cov(y) / x.rolling(self.window).var()
        resid = y - beta * x
        z = (resid - resid.rolling(self.window).mean()) / resid.rolling(self.window).std()
        # state +1 = long the spread (long ETH, short BTC); -1 = short the spread
        state = two_sided_state(z < -self.enter_z, (z > -self.exit_z) | (z < -self.stop_z),
                                z > self.enter_z, (z < self.exit_z) | (z > self.stop_z))
        state = pd.Series(state, index=lp.index)
        b = beta.abs().clip(upper=3.0).fillna(1.0)
        return pd.DataFrame({"ETH": state / (1 + b), "BTC": -state * beta.fillna(1.0).clip(-3, 3) / (1 + b)}, index=lp.index)
