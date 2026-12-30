"""Indicators for MANAGING an open trade (Phase 3). They never decide an entry; the strategies keep their own code and timeframes.

Input: production 1-hour candles (open, high, low, close, volume). Only COMPLETED candles are used; the one still forming is dropped.
Everything a trigger compares is a ratio (ATR as a share of the price, RSI, crossings), so no production price level is ever compared
with a Binance DEMO price. Pure functions: no network, no files.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from ..indicators import atr, rsi

HOUR = pd.Timedelta(hours=1)
MIN_CANDLES = 80                   # fewer completed candles than this = "not ready" instead of a number that only looks right
STALE_HOURS = 2                    # the newest completed candle may be this old at most
COLUMNS = ("open", "high", "low", "close", "volume")


def ema(s: pd.Series, n: int) -> pd.Series:
    return s.ewm(span=n, adjust=False).mean()


def macd(close: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> pd.DataFrame:
    line = ema(close, fast) - ema(close, slow)
    sig = ema(line, signal)
    return pd.DataFrame(dict(macd=line, signal=sig, hist=line - sig))


def roc(close: pd.Series, n: int = 10) -> pd.Series:
    return close / close.shift(n) - 1.0


def adx(df: pd.DataFrame, n: int = 14) -> pd.Series:
    """Wilder's ADX: how STRONG the trend is (0-100). It says nothing about the direction."""
    up, down = df["high"].diff(), -df["low"].diff()
    plus = pd.Series(np.where((up > down) & (up > 0), up, 0.0), index=df.index)
    minus = pd.Series(np.where((down > up) & (down > 0), down, 0.0), index=df.index)
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    a = 1 / n
    trs = tr.ewm(alpha=a, adjust=False).mean().replace(0, np.nan)
    pdi, mdi = 100 * plus.ewm(alpha=a, adjust=False).mean() / trs, 100 * minus.ewm(alpha=a, adjust=False).mean() / trs
    dx = (100 * (pdi - mdi).abs() / (pdi + mdi).replace(0, np.nan)).fillna(0.0)
    out = dx.ewm(alpha=a, adjust=False).mean()
    out.iloc[: 2 * n] = np.nan
    return out


def volume_ratio(volume: pd.Series, n: int = 20) -> pd.Series:
    """This candle's volume / the average of the n candles before it."""
    return volume / volume.shift(1).rolling(n).mean()


def completed(df: pd.DataFrame, now: pd.Timestamp, period: pd.Timedelta = HOUR) -> pd.DataFrame:
    """Only candles that have closed at `now`. `period` is how long one candle lasts (1 hour unless said otherwise)."""
    return df[df.index + period <= now]


def _f(v, nd=6):
    v = float(v)
    return None if not math.isfinite(v) else round(v, nd)


def _crossed(prev, cur, level_prev, level_cur) -> int:
    """-1 = crossed below, +1 = crossed above, 0 = no crossing."""
    if prev >= level_prev and cur < level_cur:
        return -1
    if prev <= level_prev and cur > level_cur:
        return 1
    return 0


def snapshot(df: pd.DataFrame | None, now: pd.Timestamp, atr_average: int = 50, period: pd.Timedelta = HOUR) -> dict:
    """The indicators at the newest completed candle. {'ready': False, 'why': ...} when they cannot be trusted.
    `period` is the length of one candle: 1 hour for everything a trigger compares; context.py also reads 4-hour candles for the advisor."""
    if df is None or not len(df):
        return dict(ready=False, why="no candles")
    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        return dict(ready=False, why="candles have no " + ", ".join(missing))
    df = completed(df, now, period)
    if len(df) < MIN_CANDLES:
        return dict(ready=False, why=f"only {len(df)} completed candles, {MIN_CANDLES} needed")
    last = df.index[-1]
    if last + period * (1 + STALE_HOURS) < now:
        return dict(ready=False, why=f"newest completed candle is from {last.isoformat()}")
    tail = df[list(COLUMNS)].iloc[-MIN_CANDLES:]
    if not np.isfinite(tail.to_numpy(dtype=float)).all() or (tail[["open", "high", "low", "close"]] <= 0).any().any():
        return dict(ready=False, why="candles contain a missing or impossible value")
    c = df["close"]
    r, m, x, a = rsi(c), macd(c), adx(df), atr(df)
    e20, e50, rc, vr = ema(c, 20), ema(c, 50), roc(c), volume_ratio(df["volume"])
    a_avg = a.shift(1).rolling(atr_average).mean()
    need = [r.iloc[-1], r.iloc[-2], m["hist"].iloc[-1], m["hist"].iloc[-2], rc.iloc[-1], rc.iloc[-2], a.iloc[-1], x.iloc[-1]]
    if not all(math.isfinite(float(v)) for v in need):
        return dict(ready=False, why="not enough history for every indicator")
    close, prev = float(c.iloc[-1]), float(c.iloc[-2])
    ema_cross = (_crossed(prev, close, float(e20.iloc[-2]), float(e20.iloc[-1]))
                 or _crossed(float(e20.iloc[-2]), float(e20.iloc[-1]), float(e50.iloc[-2]), float(e50.iloc[-1])))
    x3 = float(x.iloc[-1] - x.iloc[-4]) if math.isfinite(float(x.iloc[-4])) else 0.0
    ratio = float(a.iloc[-1] / a_avg.iloc[-1]) if math.isfinite(float(a_avg.iloc[-1])) and a_avg.iloc[-1] > 0 else None
    return dict(
        ready=True, source=f"production {int(period / HOUR)}h candles, completed only", candle=last.isoformat(),
        rsi=_f(r.iloc[-1], 3), rsi_before=_f(r.iloc[-2], 3),
        macd=_f(m["macd"].iloc[-1] / close, 8), macd_signal=_f(m["signal"].iloc[-1] / close, 8),            # as a share of the price
        macd_hist=_f(m["hist"].iloc[-1] / close, 8), macd_hist_before=_f(m["hist"].iloc[-2] / prev, 8),
        roc=_f(rc.iloc[-1]), roc_before=_f(rc.iloc[-2]),
        adx=_f(x.iloc[-1], 3), adx_change_3=_f(x3, 3), adx_trend="rising" if x3 > 1 else "falling" if x3 < -1 else "flat",   # context only
        atr_pct=_f(a.iloc[-1] / close, 8), atr_vs_average=None if ratio is None else _f(ratio, 4),
        close_vs_ema20=_f(close / float(e20.iloc[-1]) - 1), ema20_vs_ema50=_f(float(e20.iloc[-1]) / float(e50.iloc[-1]) - 1),
        volume_vs_average=_f(vr.iloc[-1], 4) if math.isfinite(float(vr.iloc[-1])) else None,
        candle_move=_f(close / float(df["open"].iloc[-1]) - 1, 8),
        # crossings on this candle: -1 = downwards (against a long), +1 = upwards (against a short), 0 = none
        cross=dict(rsi=_crossed(float(r.iloc[-2]), float(r.iloc[-1]), 50.0, 50.0),
                   macd=_crossed(float(m["hist"].iloc[-2]), float(m["hist"].iloc[-1]), 0.0, 0.0),
                   roc=_crossed(float(rc.iloc[-2]), float(rc.iloc[-1]), 0.0, 0.0), ema=ema_cross),
    )


def momentum_against(snap: dict, direction: int) -> list[str]:
    """Which of the four DIRECTIONAL conditions turned against the trade on this candle. Long: downward crossings; short: upward.
    ADX is not one of them: it measures strength, not direction."""
    if not snap.get("ready"):
        return []
    against = -1 if direction > 0 else 1
    return [k for k in ("rsi", "macd", "roc", "ema") if snap["cross"][k] == against]


def recent_candles(df: pd.DataFrame | None, now: pd.Timestamp, n: int) -> list[list]:
    if df is None or not len(df) or any(c not in df.columns for c in COLUMNS):
        return []
    d = completed(df, now).iloc[-n:]
    return [[t.isoformat()] + [float(v) for v in row] for t, row in zip(d.index, d[list(COLUMNS)].to_numpy())]
