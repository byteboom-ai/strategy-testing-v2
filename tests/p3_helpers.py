"""Shared by the Phase 3 tests: one trade, hand-made candles, a manager that writes into a temp folder. No network anywhere."""
import json

import numpy as np
import pandas as pd

from src.live import tracking as tk
from src.live.settings import ManageConfig
from src.live.triggers import Manager
from src.live.venue import DEMO, VenuePrices

H, MIN, SEC = pd.Timedelta(hours=1), pd.Timedelta(minutes=1), pd.Timedelta(seconds=1)
FILL = pd.Timestamp("2026-12-22 10:20:30", tz="UTC")
T1 = FILL + 20 * SEC                                   # the first look at the trade (it is fresh)
TID = "E-1-BTC-L-26122210-V2"


def trade(d=1, entry=100.0, sl=None, fill=FILL, tid=TID, key="1:BTC", coin="BTC"):
    return dict(id=tid, key=key, coin=coin, dir=d, qty="0.003", entry_price=entry, fill_time=fill.isoformat(),
                sl=entry * (1 - 0.04 * d) if sl is None else sl, stop_confirmed=True,
                # Phase 5: what the breakeven price and the stop check read (the entry fee is 0.05% of 0.003 x entry)
                qty_filled="0.003", entry_fee=round(0.003 * entry * 0.0005, 8), funding=0.0, stop_id="S" + tid[1:])


def px(v, coin="BTC"):
    return VenuePrices(DEMO, {coin: v})


def at(d, entry, profit):
    """The price at which a trade is `profit` (a share) in front. The tiny extra keeps a threshold test clear of float rounding."""
    return entry * (1 + d * profit)


def candles(closes, end, spread=0.2, volume=1000.0):
    """1h candles; the last one CLOSES at `end`. Each opens where the one before closed."""
    c = np.asarray(closes, float)
    o = np.concatenate([[c[0]], c[:-1]])
    idx = pd.date_range(end=end - H, periods=len(c), freq="1h", tz="UTC")
    return pd.DataFrame(dict(open=o, high=np.maximum(o, c) + spread, low=np.minimum(o, c) - spread, close=c, volume=volume), index=idx)


def minutes(rows):
    """{open time: (high, low)} -> 1-minute candles."""
    idx = pd.DatetimeIndex(list(rows)) if rows else pd.DatetimeIndex([], tz="UTC")
    hi, lo = [v[0] for v in rows.values()], [v[1] for v in rows.values()]
    mid = [(a + b) / 2 for a, b in zip(hi, lo)]
    return pd.DataFrame(dict(open=mid, high=hi, low=lo, close=mid), index=idx)


class Minutes:
    """Stands in for the demo 1-minute candle request."""

    def __init__(self, df=None):
        self.df, self.calls, self.fail = df if df is not None else minutes({}), [], None

    def __call__(self, coin, start, now):
        self.calls.append((coin, start))
        if self.fail:
            raise self.fail
        d = self.df
        return d[(d.index >= start) & (d.index + MIN <= now)]


def manager(tmp_path, fetch=None, **cfg):
    return Manager(ManageConfig(**cfg), tmp_path / "state", fetch)


def records(tmp_path, kind=None):
    p = tmp_path / "state" / tk.LOG_FILE
    out = []
    for line in (p.read_bytes().split(b"\n") if p.exists() else []):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return [r for r in out if kind is None or r.get("kind") == kind]


def reasons(tmp_path):
    return [[r["id"].split(":", 1)[1] for r in t["reasons"]] for t in records(tmp_path, "trigger")]


def ind(candle, **kw):
    """An indicator reading as manage_indicators.snapshot() returns it: quiet unless told otherwise."""
    out = dict(ready=True, candle=pd.Timestamp(candle).isoformat(), rsi=55.0, adx=25.0, adx_change_3=0.0, adx_trend="flat", atr_pct=0.01,
               atr_vs_average=1.0, candle_move=0.0, cross=dict(rsi=0, macd=0, roc=0, ema=0))
    out["cross"].update(kw.pop("cross", {}))
    out.update(kw)
    return out
