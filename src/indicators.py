"""Small indicator helpers. Every function only looks at the past (no look-ahead)."""
from __future__ import annotations

import numpy as np
import pandas as pd


def sma(s: pd.Series, n: int) -> pd.Series:
    return s.rolling(n).mean()


def rsi(close: pd.Series, n: int = 14) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    rs = up / dn.replace(0, np.nan)
    out = 100 - 100 / (1 + rs)
    out[(dn == 0) & (up > 0)] = 100.0
    out.iloc[:n] = np.nan
    return out


def atr(df: pd.DataFrame, n: int = 14) -> pd.Series:
    pc = df["close"].shift(1)
    tr = pd.concat(
        [df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1
    ).max(axis=1)
    out = tr.ewm(alpha=1 / n, adjust=False).mean()
    out.iloc[:n] = np.nan
    return out


def zscore(s: pd.Series, n: int) -> pd.Series:
    return (s - s.rolling(n).mean()) / s.rolling(n).std()


def realized_vol(close: pd.Series, n: int, periods_per_year: float) -> pd.Series:
    return close.pct_change().rolling(n).std() * np.sqrt(periods_per_year)


def hold_state(enter, exit_) -> np.ndarray:
    """1 from an `enter` signal until an `exit_` signal, else 0 (long-only state machine)."""
    enter = np.asarray(enter, bool)
    exit_ = np.asarray(exit_, bool)
    out = np.zeros(len(enter))
    st = 0.0
    for i in range(len(enter)):
        if st == 0.0 and enter[i]:
            st = 1.0
        elif st == 1.0 and exit_[i]:
            st = 0.0
        out[i] = st
    return out


def two_sided_state(long_in, long_out, short_in, short_out) -> np.ndarray:
    """+1 / -1 / 0 state machine for long-and-short rules."""
    long_in, long_out = np.asarray(long_in, bool), np.asarray(long_out, bool)
    short_in, short_out = np.asarray(short_in, bool), np.asarray(short_out, bool)
    out = np.zeros(len(long_in))
    st = 0.0
    for i in range(len(long_in)):
        if st == 0.0:
            if long_in[i]:
                st = 1.0
            elif short_in[i]:
                st = -1.0
        elif st == 1.0 and long_out[i]:
            st = 0.0
        elif st == -1.0 and short_out[i]:
            st = 0.0
        out[i] = st
    return out
