from __future__ import annotations

import pandas as pd

from ..carry_engine import run_carry
from ..config import EXEC_TIMEFRAME, TIMEFRAMES, ExecConfig
from ..data_loader import MarketData, MissingData
from ..engine import BacktestResult
from ..indicators import hold_state
from .base import Strategy


class FundingCarry(Strategy):
    """Delta-neutral carry: long spot + short perpetual, collecting the funding rate.

    The position has no net price exposure, so it uses its own two-leg simulator (`carry_engine.py`) on 1h
    candles of the real spot and perpetual prices. The signal (7-day average funding) stays daily. The manager's
    4-24h holding rule applies like for every other strategy. Note that closing and reopening both legs every
    day costs about 0.4% against about 0.03% a day of funding, so under the rule this strategy is expected
    to lose money; `backtest(..., limits=False)` gives the unrestricted research baseline for comparison.
    """

    id, name, timeframe, bases = 4, "Funding carry", "1d", ("BTC", "ETH")
    needs = ("funding",)

    def __init__(self, enter: float = 0.0003, leave: float = 0.0001, avg_days: int = 7,
                 perp_leverage: float = 3.0, spot_fee: float | None = None):
        self.enter, self.leave, self.avg_days = enter, leave, avg_days
        self.perp_leverage, self.spot_fee = perp_leverage, spot_fee

    def _daily_funding(self, d: MarketData) -> pd.DataFrame:
        days = d.panel(self.timeframe, self.bases).index
        cols = {b: d.funding[b].resample("1D").sum() for b in self.bases}
        return pd.DataFrame(cols).reindex(days).fillna(0.0)

    def signals(self, d: MarketData) -> pd.DataFrame:
        """Weight per coin = 1/n while funding (7-day average, per day) is worth collecting."""
        self.check_data(d)
        avg = self._daily_funding(d).rolling(self.avg_days).mean()
        st = {b: hold_state(avg[b] > self.enter, avg[b] < self.leave) for b in self.bases}
        return pd.DataFrame(st, index=avg.index) / len(self.bases)

    def backtest(self, d: MarketData, cfg: ExecConfig, start, limits: bool = True) -> BacktestResult:
        """Hourly execution on real spot and perpetual prices, with the same 4-24h rule as every strategy.
        limits=False is the unrestricted research baseline (the old "hold as long as funding pays" version)."""
        self.check_data(d)
        targets = self.signals(d)
        spot = d.spot.get("1h", {})
        missing = [b for b in self.bases if b not in spot]
        if missing:
            raise MissingData(f"{self.name}: no spot 1h candles for {missing}. Run scripts/download_data.py")
        c = cfg if limits else cfg.unrestricted()
        name = self.name if limits else f"{self.name} (unrestricted baseline)"
        return run_carry(self.exec_candles(d, self.bases), {b: spot[b] for b in self.bases}, targets, c,
                         self.bar_hours, d.funding, start, name, self.perp_leverage, self.spot_fee,
                         TIMEFRAMES[EXEC_TIMEFRAME])
