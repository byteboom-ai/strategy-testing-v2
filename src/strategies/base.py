from __future__ import annotations

import pandas as pd

from ..config import EXEC_TIMEFRAME, TIMEFRAMES, ExecConfig
from ..data_loader import MarketData, MissingData
from ..engine import BacktestResult, run_engine


class StrategySkipped(Exception):
    pass


class Strategy:
    id: int = 0
    name: str = ""
    timeframe: str = "1d"
    bases: tuple = ("BTC",)
    needs: tuple = ()               # extra data: "funding", "fng", "mvrv", "news"
    skip_reason: str | None = None  # set => the strategy is not run, and the reason is reported

    # ---- to implement -------------------------------------------------------------------
    def signals(self, d: MarketData) -> pd.DataFrame:
        """Target weight per coin at every candle close (columns = coins). Past data only."""
        raise NotImplementedError

    # ---- shared -------------------------------------------------------------------------
    def check_data(self, d: MarketData) -> None:
        for need in self.needs:
            v = getattr(d, need)
            if v is None or len(v) == 0:
                raise MissingData(f"{self.name}: '{need}' data not found in data/ (see README step 1)")

    @property
    def bar_hours(self) -> float:
        return TIMEFRAMES[self.timeframe]

    def exec_candles(self, d: MarketData, bases) -> dict:
        """1h candles (execution timeframe) for the given coins."""
        have = d.candles.get(EXEC_TIMEFRAME, {})
        missing = [b for b in bases if b not in have]
        if missing:
            raise MissingData(f"{self.name}: no {EXEC_TIMEFRAME} candles for {missing}. Run scripts/download_data.py")
        return {b: have[b] for b in bases}

    def backtest(self, d: MarketData, cfg: ExecConfig, start: pd.Timestamp | None, limits: bool = True) -> BacktestResult:
        """limits=True: the 4-24h holding rule applies (the real strategy).
        limits=False: no holding limits, a research baseline only."""
        if self.skip_reason:
            raise StrategySkipped(self.skip_reason)
        self.check_data(d)
        targets = self.signals(d).fillna(0.0)
        c = cfg if limits else cfg.unrestricted()
        bases = list(targets.columns)
        candles = {b: d.candles[self.timeframe][b] for b in bases}
        return run_engine(candles, targets, c, self.bar_hours, d.funding, start, self.name,
                          exec_candles=self.exec_candles(d, bases), exec_hours=TIMEFRAMES[EXEC_TIMEFRAME])
