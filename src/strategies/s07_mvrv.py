from __future__ import annotations

import pandas as pd

from ..data_loader import MarketData
from ..indicators import hold_state
from .base import Strategy


class OnChainMVRV(Strategy):
    """Buy BTC when MVRV (market value / realized value) says it is cheap, sell when expensive.

    MVRV is delayed by one day (no look-ahead): the candle of day D uses the value dated D-1."""

    id, name, timeframe, bases = 7, "On-chain value (MVRV)", "1d", ("BTC",)
    needs = ("mvrv",)

    def __init__(self, buy_below: float = 1.0, sell_above: float = 2.5):
        self.buy_below, self.sell_above = buy_below, sell_above

    def signals(self, d: MarketData) -> pd.DataFrame:
        self.check_data(d)
        px = d.panel(self.timeframe, self.bases)["BTC"]
        # the MVRV value dated D is only final at the end of day D, so the signal uses yesterday's value
        m = d.mvrv.reindex(px.index).ffill().shift(1)
        return pd.DataFrame({"BTC": hold_state(m < self.buy_below, m > self.sell_above)}, index=px.index)
