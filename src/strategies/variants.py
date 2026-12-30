"""The same strategies with two options that are OFF unless somebody asks for them: selling short, and other coins.

Nothing here changes a strategy file. Each class below takes one of the nine strategies and adds the least that is needed:
  shorts=True   the mirror image of the buy rule becomes a sell-short rule (spelled out in each class)
  coins=(...)   the rule is applied to each of these coins by itself, the strategy's money split equally (the offline study only)
With neither option an object gives exactly the answers of the strategy it comes from (tests/test_s12_short_selling.py proves it).

Who uses it:
  the bot       only when the owner switches short selling on (V2_SHORTS, or [strategies] shorts in config/v2.toml), and only for the
                five strategies in SHORTABLE, on their own coins. Off = the bot builds the untouched strategies, as always.
  the study     scripts/variants_study.py (offline; numbers for the owner's decision).

Not here, on purpose: Volatility targeting has no direction to mirror; Pairs trading already buys one coin and sells the other; Funding
carry is a spot-and-futures hedge; Top-3 with a short side splits its money over six trades, which at 200 USDT a strategy is under the
smallest BTC order of the demo account (it is in the study, not in SHORTABLE).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..indicators import hold_state, realized_vol, rsi, sma, two_sided_state
from . import ALL
from .s01_trend import TrendFollowing
from .s02_mean_reversion import MeanReversion
from .s03_vol_target import VolatilityTargeting
from .s06_dual_momentum import DualMomentum
from .s07_mvrv import OnChainMVRV
from .s08_fear_greed import FearAndGreed
from .s09_top3_momentum import Top3Momentum


class _Variant:
    """Mixed into a strategy: its own coins or others, and whether it may sell short. Set per object, so the class of the bot is untouched."""
    independent_sides = True        # a long on one coin and a short on another are two separate trades here, NOT a hedge (unlike Pairs trading)

    def __init__(self, coins=None, shorts: bool = False, **kw):
        super().__init__(**kw)
        self.shorts = shorts
        if coins is not None:
            self.bases = tuple(coins)


class Trend(_Variant, TrendFollowing):
    """Short rule: the mirror. Price below the fast average and the fast average below the slow one."""

    def signals(self, d):
        px = d.panel(self.timeframe, self.bases)
        f, s = px.rolling(self.fast).mean(), px.rolling(self.slow).mean()
        up, down = (px > f) & (f > s), (px < f) & (f < s)
        return (up.astype(float) - (down.astype(float) if self.shorts else 0.0)) / len(self.bases)


class Reversion(_Variant, MeanReversion):
    """Short rule: the mirror. Above the upper band with RSI above 100 - rsi_max; closed when the price is back under the average."""

    def signals(self, d):
        px, out = d.panel(self.timeframe, self.bases), {}
        for b in self.bases:
            p = px[b]
            mid, sd, r = sma(p, self.bb_n), p.rolling(self.bb_n).std(), rsi(p, self.rsi_n)
            low_in, low_out = (p < mid - self.bb_k * sd) & (r < self.rsi_max), p > mid
            out[b] = (two_sided_state(low_in, low_out, (p > mid + self.bb_k * sd) & (r > 100 - self.rsi_max), p < mid) if self.shorts
                      else hold_state(low_in, low_out))
        return pd.DataFrame(out, index=px.index) / len(self.bases)


class VolTarget(_Variant, VolatilityTargeting):
    """No direction to mirror: it is always long and only changes its size. Seven coins = one seventh of the money on each."""

    def signals(self, d):
        px = d.panel(self.timeframe, self.bases)
        w = {b: (self.target_vol / realized_vol(px[b], self.window, 365)).clip(upper=self.max_weight).replace([np.inf, -np.inf], np.nan) for b in self.bases}
        return pd.DataFrame(w, index=px.index).fillna(0.0) / len(self.bases)


class Dual(_Variant, DualMomentum):
    """Short rule: when even the strongest coin is falling over the lookback, sell the WEAKEST short (if it is falling). Never both at once."""

    def signals(self, d):
        px = d.panel(self.timeframe, self.bases)
        mom = px.pct_change(self.lookback)
        ready = mom.notna().all(axis=1)
        best, worst = mom.fillna(-np.inf).idxmax(axis=1), mom.fillna(np.inf).idxmin(axis=1)
        long_ok = ready & (mom.max(axis=1) > 0)
        short_ok = ready & ~long_ok & (mom.min(axis=1) < 0) & self.shorts
        out = pd.DataFrame(0.0, index=px.index, columns=px.columns)
        for b in self.bases:
            out[b] = ((best == b) & long_ok).astype(float) - ((worst == b) & short_ok).astype(float)
        return out


class Mvrv(_Variant, OnChainMVRV):
    """Short rule: the mirror. Short BTC above `sell_above` (expensive), closed below `buy_below`. BTC only: the data is BTC's."""

    def signals(self, d):
        self.check_data(d)
        px = d.panel(self.timeframe, self.bases)["BTC"]
        m = d.mvrv.reindex(px.index).ffill().shift(1)
        cheap, dear = m < self.buy_below, m > self.sell_above
        return pd.DataFrame({"BTC": two_sided_state(cheap, dear, dear, cheap) if self.shorts else hold_state(cheap, dear)}, index=px.index)


class Fear(_Variant, FearAndGreed):
    """Short rule: the mirror on the 0-100 scale. Short at 100 - buy or higher (extreme greed), closed at 100 - sell or lower.
    The index is one number for the whole market, so on seven coins every coin gets the same signal."""

    def signals(self, d):
        self.check_data(d)
        px = d.panel(self.timeframe, self.bases)
        f = d.fng.reindex(px.index).ffill()
        state = (two_sided_state(f <= self.buy, f >= self.sell, f >= 100 - self.buy, f <= 100 - self.sell) if self.shorts
                 else hold_state(f <= self.buy, f >= self.sell))
        return pd.DataFrame({b: state for b in self.bases}, index=px.index) / len(self.bases)


class Top3(_Variant, Top3Momentum):
    """Short rule: the mirror. Besides holding the best `top_n`, sell the worst `top_n` short. The money is then split over both
    sides, so each trade is half the size it has today."""

    def signals(self, d):
        px = d.panel(self.timeframe, self.bases)
        mom = px.pct_change(self.lookback)
        top, bottom = mom.rank(axis=1, ascending=False) <= self.top_n, mom.rank(axis=1, ascending=True) <= self.top_n
        pick = (top.astype(float) - bottom.astype(float)) / (2 * self.top_n) if self.shorts else top.astype(float) / self.top_n
        pick[mom.isna().any(axis=1)] = 0.0
        rebalance = pd.Series(px.index.hour == 0, index=px.index)
        return pick.where(rebalance, np.nan).ffill().fillna(0.0)


SHORTABLE = {1: Trend, 2: Reversion, 6: Dual, 7: Mvrv, 8: Fear}        # what the bot may run two-sided, by strategy number


def active(shorts=()) -> list:
    """The bot's strategy list. shorts: the strategy numbers the owner switched short selling on for (empty = every strategy untouched)."""
    shorts = tuple(shorts or ())
    unknown = [i for i in shorts if i not in SHORTABLE]
    if unknown:
        raise ValueError(f"short selling is not available for strategy {unknown}: only {sorted(SHORTABLE)}")
    return [SHORTABLE[cls.id](shorts=True) if cls.id in shorts else cls() for cls in ALL if not cls.skip_reason]
