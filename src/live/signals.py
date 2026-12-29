"""Is a strategy's "signal off" real? Pure checks on the data behind it: no network, no orders, no change to any strategy.

A strategy answers 0 both when its rule ended AND when a number was missing. Only the first may close a trade. So a signal exit needs proof:
  * the newest completed candle of the strategy's OWN timeframe is there, for each of its own coins, without holes and with sane prices;
  * the history is long enough for the strategy's averages;
  * the other data it uses (funding, Fear & Greed, MVRV) contains the very value that candle uses.
The entry rules do not use this module and are unchanged.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .feed import STEP

DAY = pd.Timedelta(days=1)
FUNDING_GAP = pd.Timedelta(hours=8, minutes=5)       # Binance settles every 8 hours or more often

# completed candles a strategy needs before its answer means anything (read from its own settings)
WARM_UP = {
    1: lambda s: s.slow, 2: lambda s: max(s.bb_n, s.rsi_n + 1), 3: lambda s: s.window + 1, 4: lambda s: s.avg_days,
    6: lambda s: s.lookback + 1, 7: lambda s: 2, 9: lambda s: s.lookback + 7, 10: lambda s: 2 * s.window,
}


def _finite(v) -> bool:
    return v is not None and bool(np.isfinite(v))


def _candles(st, data, when) -> str:
    step, need = STEP[st.timeframe], WARM_UP.get(st.id, lambda s: 1)(st)
    for coin in st.bases:
        df = data.candles.get(st.timeframe, {}).get(coin)
        if df is None or not len(df):
            return f"no {st.timeframe} candles for {coin}"
        if df.index[-1] != when:
            return f"the newest completed {st.timeframe} candle of {coin} is missing"
        if len(df) < need:
            return f"only {len(df)} {st.timeframe} candles for {coin}, {need} needed"
        if len(df) > 1 and not (df.index[1:] - df.index[:-1] == step).all():
            return f"{st.timeframe} candles of {coin} have a gap"
        v = df[["open", "high", "low", "close"]].to_numpy(float)
        o, h, lo, c = v.T
        if not np.isfinite(v).all() or (v <= 0).any() or (h < np.maximum(o, c)).any() or (lo > np.minimum(o, c)).any():
            return f"{st.timeframe} candles of {coin} contain an impossible price"
    return ""


def _funding(st, data, when) -> str:
    close = when + STEP[st.timeframe]
    for coin in st.bases:
        s = (data.funding or {}).get(coin)
        s = None if s is None else s[(s.index >= close - (st.avg_days + 1) * DAY) & (s.index < close)]
        if s is None or not len(s) or not np.isfinite(s.to_numpy(float)).all():
            return f"funding data for {coin} is missing"
        times = [close - (st.avg_days + 1) * DAY, *s.index, close]
        if any(b - a > FUNDING_GAP for a, b in zip(times, times[1:])):
            return f"funding data for {coin} is incomplete"
    return ""


def _daily_value(series, day, name) -> str:
    return "" if series is not None and day in series.index and _finite(series[day]) else f"{name} has no value for {day:%d %b}"


def input_problem(st, data, when) -> str:
    """'' when everything strategy `st` needs for its signal candle `when` (open time) is there and sane, else what is wrong."""
    why = _candles(st, data, when)
    for need in () if why else st.needs:
        if need == "funding":
            why = _funding(st, data, when)
        elif need == "fng":
            why = _daily_value(data.fng, when.normalize(), "Fear & Greed")
        elif need == "mvrv":
            why = _daily_value(data.mvrv, when.normalize() - DAY, "MVRV")          # the strategy uses the day before (S7)
        else:
            why = f"no check exists for '{need}' data"
        if why:
            break
    return why


def direction(table, coin, when) -> int | None:
    """What the strategy's own calculation says for a coin at one candle: 1 long, -1 short, 0 off, None = no answer."""
    if table is None or coin not in table.columns or when not in table.index:
        return None
    v = table.at[when, coin]
    return int(np.sign(v)) if _finite(v) and abs(v) > 1e-9 else 0 if _finite(v) else None
