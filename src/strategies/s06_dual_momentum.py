from __future__ import annotations

import pandas as pd

from ..data_loader import MarketData
from .base import Strategy


class DualMomentum(Strategy):
    """4h candles. Relative momentum picks the stronger of BTC / ETH; absolute momentum
    keeps us in cash unless that winner is itself up over the lookback."""

    id, name, timeframe, bases = 6, "Dual momentum", "4h", ("BTC", "ETH")

    def __init__(self, lookback: int = 180):  # 180 x 4h = 30 days
        self.lookback = lookback

    def signals(self, d: MarketData) -> pd.DataFrame:
        px = d.panel(self.timeframe, self.bases)
        mom = px.pct_change(self.lookback)
        best = mom.fillna(-float("inf")).idxmax(axis=1)
        ok = mom.max(axis=1) > 0
        out = pd.DataFrame(0.0, index=px.index, columns=px.columns)
        for b in self.bases:
            out[b] = ((best == b) & ok).astype(float)
        return out
