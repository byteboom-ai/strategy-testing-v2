"""Shared by the live tests: signals that carry the proof a "signal off" exit needs."""
import pandas as pd

from src.live.book import Signal

STEP = {"1d": pd.Timedelta(days=1), "4h": pd.Timedelta(hours=4), "1h": pd.Timedelta(hours=1)}


def proven(sid, name, tf, weights, atr, opened, was=None, fresh=True, **kw):
    """A checked signal, as the monitor builds it. `opened`: the candle that opened the trade. `was`: what the strategy said there (default: the
    weight itself, and 1.0 where the weight is now 0). If the answer changed, the change comes from the NEXT candle - like a real "signal off"."""
    before = {c: (was or {}).get(c, w if w else 1.0) for c, w in weights.items()}
    changed = before != dict(weights)
    latest = opened + STEP[tf] if changed else opened
    table = pd.DataFrame([before, dict(weights)] if changed else [dict(weights)], index=[opened, latest] if changed else [opened])
    return Signal(sid, name, tf, latest, weights, atr, fresh=fresh, exit_ok=fresh, exit_block="" if fresh else "data is stale", table=table, **kw)
