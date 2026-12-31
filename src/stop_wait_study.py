"""OFFLINE study: after a stop-loss, should a strategy wait before it opens the same trade again?
Research only. Nothing in here is used by the bot, by src/strategies or by scripts/run_backtest.py, and it changes no rule and no setting.

Today a strategy whose signal is still on opens the same trade again from the next hour after its stop-loss. On the demo account (30 and
31 December 2026) Dual momentum was stopped out of a BTC short twice and sold short again an hour later each time, while BTC kept rising.
The owner asked whether waiting longer would have been better. The variants:

  0        today: open again from the next hour
  4 .. 168 wait that many hours more before the same coin is opened again in the same direction
  signal   do not open it again until the signal has changed (gone off or turned round) and come back

The strategies are the ones the demo server runs: every strategy as it is, with short selling switched on for Trend following and Dual
momentum. Funding carry is left out (it is not traded on the demo account).
"""
from __future__ import annotations

from dataclasses import replace

import pandas as pd

from .config import EXEC_TIMEFRAME, TIMEFRAMES, ExecConfig
from .engine import run_engine
from .metrics import summarize
from .strategies import variants

SHORTS = (1, 6)                                            # V2_SHORTS on the demo server when the study was made
WAITS = {"0": "Today: again from the next hour", "4": "Wait 4 hours", "12": "Wait 12 hours", "24": "Wait 24 hours", "48": "Wait 2 days",
         "72": "Wait 3 days", "168": "Wait 7 days", "signal": "Not until the signal has changed"}
SOON_HOURS = 24.0                                          # "opened again soon after a stop-loss" = within this many hours


def config_for(time_limit: bool, base: ExecConfig | None = None) -> ExecConfig:
    """No take-profit (the bot has none). time_limit False = no 24-hour close, the demo server's setting."""
    cfg = replace(base or ExecConfig(), tp_atr=0.0, tp_pct=0.0)
    return cfg if time_limit else replace(cfg, max_hold_hours=None)


def lineup() -> list:
    return [st for st in variants.active(SHORTS) if st.id != 4]


def run_one(st, d, cfg: ExecConfig, start, wait: str):
    """wait: a key of WAITS."""
    st.check_data(d)
    targets = st.signals(d).fillna(0.0)
    bases = list(targets.columns)
    candles = {b: d.candles[st.timeframe][b] for b in bases}
    if wait == "signal":
        cfg = replace(cfg, reenter_after_sl_tp=False)      # the engine's own switch: a stopped-out direction stays closed until the signal changes
    hours = None if wait in ("0", "signal") else float(wait)
    return run_engine(candles, targets, cfg, st.bar_hours, d.funding, start, st.name, exec_candles=st.exec_candles(d, bases),
                      exec_hours=TIMEFRAMES[EXEC_TIMEFRAME], stop_wait_hours=hours)


def again_soon(trades: pd.DataFrame, within: float = SOON_HOURS) -> pd.DataFrame:
    """The trades that were opened within `within` hours after a stop-loss of the same coin in the same direction."""
    if not len(trades):
        return trades
    t = trades.sort_values("entry_time")
    stops = t[t["reason"] == "sl"]
    keep = []
    for r in t.itertuples():
        s = stops[(stops["symbol"] == r.symbol) & (stops["direction"] == r.direction) & (stops["exit_bar"] < r.entry_time)]
        keep.append(bool(len(s)) and (r.entry_time - s["exit_bar"].max()) <= pd.Timedelta(hours=within))
    return t[keep]


def figures(res, capital: float) -> dict:
    s, t = summarize(res), res.trades
    soon = again_soon(t)
    return dict(net=s["final"] - capital, fees=s["fees"], trades=s["trades"], stops=int((t["reason"] == "sl").sum()) if len(t) else 0,
                max_dd_pct=s["max_dd_pct"], again=len(soon), again_net=float(soon["net_pnl"].sum()) if len(soon) else 0.0,
                again_won=int((soon["net_pnl"] > 0).sum()) if len(soon) else 0)


def run_study(d, start, capital: float = 1000.0, time_limit: bool = False) -> dict:
    """{strategy id: {wait: figures}} for one holding rule (time_limit False = no 24-hour close, as on the demo server)."""
    cfg = config_for(time_limit, ExecConfig(initial_capital=capital))
    return {st.id: {w: figures(run_one(st, d, cfg, start, w), capital) for w in WAITS} for st in lineup()}
