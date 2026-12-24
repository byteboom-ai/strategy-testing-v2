from __future__ import annotations

import numpy as np
import pandas as pd

from .engine import BacktestResult


def summarize(res: BacktestResult) -> dict:
    eq = res.equity
    rets = eq.pct_change().dropna()
    ppy = 8760.0 / res.bar_hours
    sharpe = float(rets.mean() / rets.std() * np.sqrt(ppy)) if len(rets) > 2 and rets.std() > 0 else 0.0
    t_all = res.trades
    t = t_all[~t_all["incomplete"].astype(bool)] if len(t_all) else t_all     # completed trades only
    wins = t.loc[t["net_pnl"] > 0, "net_pnl"].sum() if len(t) else 0.0
    losses = -t.loc[t["net_pnl"] < 0, "net_pnl"].sum() if len(t) else 0.0
    return dict(
        final=float(eq.iloc[-1]),
        ret_pct=float((eq.iloc[-1] / eq.iloc[0] - 1) * 100),
        max_dd_pct=float(abs((eq / eq.cummax() - 1).min()) * 100),
        sharpe=sharpe,
        trades=int(len(t)),
        incomplete_trades=int(len(t_all) - len(t)),
        exits={k: int(v) for k, v in t["reason"].value_counts().items()} if len(t) else {},
        win_rate=float((t["net_pnl"] > 0).mean() * 100) if len(t) else 0.0,
        profit_factor=float(wins / losses) if losses > 0 else (float("inf") if wins > 0 else 0.0),
        fees=float(t_all["fees"].sum()) if len(t_all) else 0.0,
        avg_hold_h=float(t["hold_hours"].mean()) if len(t) else 0.0,
        min_hold_h=float(t["hold_hours"].min()) if len(t) else 0.0,
        max_hold_h=float(t["hold_hours"].max()) if len(t) else 0.0,
    )
