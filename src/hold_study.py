"""OFFLINE study of the 24-hour holding rule. Research only: it changes no rule, no setting and nothing the bot does.

Today's rule, set by the manager (src/config.py, max_hold_hours = 24): whatever is still open 24 hours after its fill is closed,
and if the strategy still wants the trade, a new one is opened on the next candle. This module answers one question with the saved
market data: what would the same strategies have earned under a different holding rule?

  A   today's rule: closed at 24 hours
  B   no 24-hour close: the trade stays until the strategy's own exit signal (after the 4-hour minimum) or its stop-loss
  C1  24 hours, then held 4 hours at a time (72 hours at most) while the trade is protected at BREAKEVEN with costs
  C2  as C1, and the trade must also be, and stay, at least 2% in profit

C1 and C2 stand in for "the AI manages the extension". There is no AI in this study. A fixed rule plays its part: the trade is
kept only while the strategy's own signal still points the same way. So C1 / C2 show what the risk controls around the AI allow
and cost. They say nothing about how good Claude's judgement would be, and they ignore anything the AI might do before 24 hours.

Each variant is run twice: with the take-profit of the saved backtest (3 x ATR), and without one, which is how the bot trades.
The variant "A with take-profit" must reproduce results/summary.csv; the study checks that before it reports anything.

Nothing here is used by the bot, by a strategy, or by scripts/run_backtest.py.
"""
from __future__ import annotations

from dataclasses import replace

import pandas as pd

from .config import EXEC_TIMEFRAME, TIMEFRAMES, ExecConfig
from .engine import BacktestResult, run_engine
from .metrics import summarize

# The same numbers as config/v2.toml ([hold] period_hours, absolute_max_hours, min_profit; [ai] min_stop_gap). A test compares them.
PERIOD_HOURS, ABSOLUTE_MAX_HOURS, MIN_PROFIT, STOP_GAP = 4.0, 72.0, 0.02, 0.002
CARRY = 4                 # Funding carry has its own engine and its own rule; it made no trade in the saved six months
VARIANTS = {
    "A": "Today's rule: closed at 24 hours",
    "B": "No 24-hour close: the strategy's exit signal or the stop-loss ends the trade",
    "C1": "24 hours, then 4 hours at a time (72 at most) while protected at breakeven",
    "C2": "As C1, and at least 2% in profit, kept",
}
TAKE_PROFIT = {"with_tp": "with the take-profit of the saved backtest (3 x ATR)", "no_tp": "without take-profit, as the bot trades"}


def breakeven(entry: float, d: int, cfg: ExecConfig) -> float:
    """The stop price at which the trade ends at zero after both fees and the slip of the exit (funding left out)."""
    px = entry * (1 + d * cfg.fee_rate) / (1 - d * cfg.fee_rate)
    return px / (1 - d * cfg.slippage)


def extension_rule(cfg: ExecConfig, min_profit: float | None, period: float = PERIOD_HOURS, absolute_max: float = ABSOLUTE_MAX_HOURS,
                   gap: float = STOP_GAP):
    """What stands in for the advisor and the checks around it, asked each time a trade reaches its limit.
    min_profit None: breakeven only (C1). A number: that profit is also required, and kept as a floor (C2)."""

    def at_limit(t: dict):
        d, entry, close = t["dir"], t["entry"], t["close"]
        left = absolute_max - t["held"]
        if left <= 1e-9 or t["signal"] != d:              # the absolute maximum, or the strategy itself no longer wants the trade
            return None
        level = breakeven(entry, d, cfg)
        if min_profit is None:
            if d * (close - level) < gap * close:         # a stop at breakeven must fit between entry and price, as the live stop check demands
                return None
        else:
            if d * (close / entry - 1) < min_profit:      # not at least that much in profit now: closed at the limit
                return None
            floor = entry * (1 + d * min_profit)          # "closed at once when the profit falls below the minimum"
            level = max(level, floor) if d == 1 else min(level, floor)
        return dict(hours=min(period, left), sl=level)

    return at_limit


def config_for(variant: str, take_profit: bool, base: ExecConfig | None = None) -> tuple[ExecConfig, object]:
    """(engine settings, the at-limit rule or None) of one variant. Stop-loss, fees, slip and the 4-hour minimum are the same in all."""
    cfg = base or ExecConfig()
    cfg = cfg if take_profit else replace(cfg, tp_atr=0.0, tp_pct=0.0)
    if variant == "A":
        return cfg, None
    if variant == "B":
        return replace(cfg, max_hold_hours=None), None
    if variant == "C1":
        return cfg, extension_rule(cfg, None)
    if variant == "C2":
        return cfg, extension_rule(cfg, MIN_PROFIT)
    raise ValueError(f"unknown variant {variant!r}")


def run_strategy(st, d, cfg: ExecConfig, start, at_limit=None) -> BacktestResult:
    """One strategy under one variant. The same steps as Strategy.backtest (its signals, 1h execution), plus the at-limit rule."""
    st.check_data(d)
    targets = st.signals(d).fillna(0.0)
    bases = list(targets.columns)
    candles = {b: d.candles[st.timeframe][b] for b in bases}
    return run_engine(candles, targets, cfg, st.bar_hours, d.funding, start, st.name, exec_candles=st.exec_candles(d, bases),
                      exec_hours=TIMEFRAMES[EXEC_TIMEFRAME], at_limit=at_limit)


def measure(results: dict, capital: float, normal_limit: float | None = 24.0) -> dict:
    """The figures of one variant over all its strategies. `results`: strategy id -> BacktestResult (each strategy starts with `capital`)."""
    parts = {sid: summarize(r) for sid, r in results.items()}
    trades = pd.concat([r.trades.assign(sid=sid) for sid, r in results.items()], ignore_index=True) if results else pd.DataFrame()
    done = trades[~trades["incomplete"].astype(bool)] if len(trades) else trades
    curve = pd.concat({sid: r.equity for sid, r in results.items()}, axis=1).sort_index().ffill().bfill().sum(axis=1)
    out = dict(
        net=float(sum(p["final"] - capital for p in parts.values())),
        fees=float(trades["fees"].sum()) if len(trades) else 0.0,
        funding=float(trades["funding"].sum()) if len(trades) else 0.0,
        gross=float(trades["gross_pnl"].sum()) if len(trades) else 0.0,
        trades=int(len(done)), incomplete=int(len(trades) - len(done)),
        win_rate=float((done["net_pnl"] > 0).mean() * 100) if len(done) else 0.0,
        avg_hold_h=float(done["hold_hours"].mean()) if len(done) else 0.0,
        max_hold_h=float(done["hold_hours"].max()) if len(done) else 0.0,
        max_dd_pct=float(abs((curve / curve.cummax() - 1).min()) * 100) if len(curve) else 0.0,
        worst_strategy_dd_pct=max((p["max_dd_pct"] for p in parts.values()), default=0.0),
        exits={k: int(v) for k, v in done["reason"].value_counts().items()} if len(done) else {},
        past_limit=int((done["hold_hours"] > normal_limit + 1e-6).sum()) if len(done) and normal_limit else 0,
        by_strategy={sid: dict(net=p["final"] - capital, fees=p["fees"], trades=p["trades"], max_dd_pct=p["max_dd_pct"], avg_hold_h=p["avg_hold_h"])
                     for sid, p in parts.items()},
    )
    return out


def run_study(strats, d, start, capital: float = 1000.0, variants=tuple(VARIANTS), tp_modes=tuple(TAKE_PROFIT)) -> dict:
    """Every variant, with and without take-profit. -> {(tp mode, variant): dict(figures=..., results={sid: BacktestResult})}"""
    out, base = {}, ExecConfig(initial_capital=capital)
    for mode in tp_modes:
        for v in variants:
            cfg, rule = config_for(v, mode == "with_tp", base)
            res = {st.id: run_strategy(st, d, cfg, start, rule) for st in strats}
            out[(mode, v)] = dict(figures=measure(res, capital, base.max_hold_hours), results=res)
    return out


def compare_saved(figures: dict, summary: pd.DataFrame, capital: float = 1000.0, tol: float = 1.0) -> list[str]:
    """Does 'A with take-profit' equal the saved backtest (results/summary.csv)? -> the differences (empty = it does).
    The saved file holds rounded numbers, so each figure may differ by `tol`."""
    diffs = []
    saved = {int(r["n"]): r for _, r in summary.iterrows() if pd.notna(r.get("final"))}
    for sid, p in figures["by_strategy"].items():
        s = saved.get(int(sid))
        if s is None:
            diffs.append(f"strategy {sid}: not in the saved results")
            continue
        for mine, theirs, what in ((capital + p["net"], s["final"], "final"), (p["fees"], s["fees"], "fees"), (p["trades"], s["trades"], "trades")):
            if abs(float(mine) - float(theirs)) > tol:
                diffs.append(f"strategy {sid}: {what} {float(mine):,.1f} here, {float(theirs):,.1f} saved")
    return diffs
