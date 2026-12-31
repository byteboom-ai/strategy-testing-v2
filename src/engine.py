"""Backtest engine shared by every strategy.

How it works
------------
* A strategy produces `targets`: for each SIGNAL candle close, a weight per coin
  (+0.5 = long half the account, -0.5 = short half, 0 = flat). Signals keep their own timeframe (1d or 4h).
* Trades are simulated on the EXECUTION grid (1h candles, `exec_candles`). A signal decided at the close of a
  signal candle is acted on at the first execution candle that opens at or after that close. Without
  `exec_candles` the execution grid is the signal grid (used by the small hand-made engine tests).
* Each trade gets a stop-loss and a take-profit (ATR multiples of the signal timeframe by default).
  SL and TP are active from the very first execution candle after the fill.
* Holding rule (manager's): a signal exit is allowed only after `min_hold_hours`, and only if the exit signal
  still exists at that moment (a flip that reverts before then is ignored). Whatever is still open
  `max_hold_hours` after the fill is force-closed at the close of that candle.
* A position still open when the data ends is closed with reason "end_of_data" and `incomplete=True`.
  It is outside the holding rule and is reported separately.
* Inside one candle, if both SL and TP could have been hit, the SL is assumed to hit first.
* Fees and slippage are charged on every entry and exit. Funding is charged if provided; a settlement
  is only paid to a position that was already open before the settlement instant.
* `at_limit` is for RESEARCH ONLY (src/hold_study.py) and is off unless a caller passes it. It is asked when a trade reaches
  its time limit and may give the trade more time and a tighter stop. No strategy and no script that produces results/ passes it.
* `stop_wait_hours` is for RESEARCH ONLY too (src/stop_wait_study.py) and is off unless a caller passes it. After a stop-loss the
  same coin is not opened again in the same direction until that many hours have passed, counted from the first moment today's
  rule would open it again (the next candle). 0 hours is today's rule. A signal in the other direction is not held back.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from .config import ExecConfig
from .indicators import atr as _atr

TRADE_COLS = ["symbol", "direction", "entry_time", "exit_bar", "reason", "incomplete", "bars_held", "hold_hours",
              "entry_price", "exit_price", "notional", "gross_pnl", "fees", "funding", "net_pnl"]


@dataclass
class BacktestResult:
    name: str
    equity: pd.Series
    trades: pd.DataFrame
    bar_hours: float


def signal_rows(signal_index: pd.DatetimeIndex, signal_hours: float, exec_index: pd.DatetimeIndex) -> np.ndarray:
    """For every execution candle, the row of the latest signal whose candle has CLOSED by that candle's open
    (-1 if none). A signal row is labelled with its candle's open time, so it closes at label + signal_hours."""
    closes = signal_index + pd.Timedelta(hours=signal_hours)
    return closes.searchsorted(exec_index, side="right") - 1


def funding_by_bar(funding: pd.Series | None, idx: pd.DatetimeIndex, step_hours: float) -> tuple[np.ndarray, np.ndarray]:
    """Funding rate per execution candle, split in two:
    (settlements strictly inside the candle, settlements exactly at its open instant)."""
    inside, at_open = np.zeros(len(idx)), np.zeros(len(idx))
    if funding is None or len(funding) == 0:
        return inside, at_open
    step = pd.Timedelta(hours=step_hours)
    k = idx.searchsorted(funding.index, side="right") - 1
    for kk, ts, r in zip(k, funding.index, funding.to_numpy(float)):
        if 0 <= kk < len(idx) and ts < idx[kk] + step:
            (at_open if ts == idx[kk] else inside)[kk] += r
    return inside, at_open


def prepare_grid(exec_candles: dict, syms: list, start_after: pd.Timestamp) -> pd.DatetimeIndex:
    idx = None
    for s in syms:
        ix = exec_candles[s].index
        idx = ix if idx is None else idx.union(ix)
    return idx[idx >= start_after]


def run_engine(
    candles: dict,
    targets: pd.DataFrame,
    cfg: ExecConfig,
    bar_hours: float,
    funding: dict | None = None,
    start: pd.Timestamp | None = None,
    name: str = "",
    exec_candles: dict | None = None,
    exec_hours: float | None = None,
    at_limit=None,
    stop_wait_hours: float | None = None,
) -> BacktestResult:
    """`candles`/`targets`/`bar_hours` are on the signal timeframe; `exec_candles`/`exec_hours` on the 1h grid."""
    syms = list(targets.columns)
    sig_idx = targets.index
    exec_mode = exec_candles is not None
    if exec_candles is None:
        exec_candles, exec_hours = candles, bar_hours
        idx = sig_idx
    else:
        exec_hours = exec_hours or 1.0
        idx = prepare_grid(exec_candles, syms, sig_idx[0] + pd.Timedelta(hours=bar_hours))
    n, step = len(idx), pd.Timedelta(hours=exec_hours)
    th = ((idx - idx[0]) / pd.Timedelta(hours=1)).to_numpy(float)       # hours since the first candle
    step_h, eps = float(exec_hours), 1e-9

    k = signal_rows(sig_idx, bar_hours, idx)
    W_sig = np.nan_to_num(targets.to_numpy(float))
    W = np.where((k >= 0)[:, None], W_sig[np.maximum(k, 0)], 0.0)        # weights in force at each exec open

    o, h, l, c, valid, atr_x = {}, {}, {}, {}, {}, {}  # noqa: E741
    for j, s in enumerate(syms):
        x = exec_candles[s].reindex(idx)
        valid[s] = x["open"].notna().to_numpy()
        cl = x["close"].ffill()
        c[s] = cl.to_numpy(float)
        o[s] = x["open"].fillna(cl).to_numpy(float)
        h[s] = x["high"].fillna(cl).to_numpy(float)
        l[s] = x["low"].fillna(cl).to_numpy(float)
        a_sig = _atr(candles[s].reindex(sig_idx), cfg.atr_period).to_numpy(float)   # known at the signal close
        atr_x[s] = np.where(k >= 0, a_sig[np.maximum(k, 0)], np.nan)

    fin, fat = {}, {}
    for s in syms:
        fin[s], fat[s] = funding_by_bar(funding.get(s) if funding else None, idx, exec_hours)

    lo = 0 if exec_mode else 1                         # same-grid mode: candle 0 has no earlier signal
    i0 = lo if start is None else max(lo, int(idx.searchsorted(start)))
    min_h = cfg.min_hold_hours or None
    max_h = cfg.max_hold_hours

    cash = cfg.initial_capital
    pos: dict[str, dict] = {}
    blocked = {s: 0 for s in syms}
    waits = {s: (0, -np.inf) for s in syms}            # research only: (direction that was stopped out, hour until which it stays closed)
    trades: list[dict] = []

    def exit_trade(s: str, i: int, raw: float, reason: str, slip: bool) -> None:
        nonlocal cash
        p = pos.pop(s)
        px = raw * (1 - p["dir"] * cfg.slippage) if slip else raw
        gross = p["dir"] * p["qty"] * (px - p["entry"])
        fee_out = p["qty"] * px * cfg.fee_rate
        cash += gross - fee_out
        fees = p["fee_in"] + fee_out
        held = (th[i] - th[p["i"]]) + (0.0 if reason == "signal" else step_h)
        trades.append(
            dict(
                symbol=s, direction="long" if p["dir"] > 0 else "short",
                entry_time=idx[p["i"]], exit_bar=idx[i], reason=reason, incomplete=reason == "end_of_data",
                bars_held=int(round(held / step_h)), hold_hours=held,
                entry_price=p["entry"], exit_price=px, notional=p["notional"],
                gross_pnl=gross, fees=fees, funding=p["funding"],
                net_pnl=gross - fees + p["funding"],
            )
        )

    eq_t, eq_v = [idx[i0 - 1] if i0 > 0 else idx[0] - step], [cash]
    for i in range(i0, n):
        w = W[i]                                       # decided at a signal candle that has closed
        d = np.sign(w) * (np.abs(w) > 1e-9)
        gross_w = np.abs(w).sum()
        scale = min(1.0, cfg.max_gross / gross_w) if gross_w > 0 else 1.0

        for j, s in enumerate(syms):                   # a changed signal lifts a block
            if blocked[s] != 0 and d[j] != blocked[s]:
                blocked[s] = 0
        for j, s in enumerate(syms):                   # deferred signal exits at the open
            p = pos.get(s)
            if p is not None and d[j] != p["dir"] and (min_h is None or th[i] - th[p["i"]] >= min_h - eps):
                exit_trade(s, i, o[s][i], "signal", slip=True)

        eq_now = cash + sum(p["dir"] * p["qty"] * (o[s][i] - p["entry"]) for s, p in pos.items())
        for j, s in enumerate(syms):                   # entries at the open
            if s in pos or d[j] == 0 or blocked[s] != 0 or eq_now <= 0 or not valid[s][i]:
                continue
            if d[j] == waits[s][0] and th[i] < waits[s][1] - eps:
                continue
            a = atr_x[s][i]
            if cfg.sl_mode == "atr":
                if np.isnan(a) or a <= 0:
                    continue
                sl_d, tp_d = cfg.sl_atr * a, cfg.tp_atr * a
            else:
                px0 = o[s][i]
                sl_d, tp_d = cfg.sl_pct * px0, cfg.tp_pct * px0
            entry = o[s][i] * (1 + d[j] * cfg.slippage)
            notional = eq_now * abs(w[j]) * scale * cfg.leverage
            if notional <= 0:
                continue
            fee_in = notional * cfg.fee_rate
            cash -= fee_in
            pos[s] = dict(
                dir=int(d[j]), entry=entry, qty=notional / entry, notional=notional, i=i, fee_in=fee_in, funding=0.0,
                sl=entry - d[j] * sl_d if sl_d > 0 else -d[j] * np.inf,
                tp=entry + d[j] * tp_d if tp_d > 0 else d[j] * np.inf,
            )

        for j, s in enumerate(syms):                   # funding, then SL / TP / max-hold
            p = pos.get(s)
            if p is None:
                continue
            first = p["i"] == i
            rate = fin[s][i] + (0.0 if first else fat[s][i])
            fa = -p["dir"] * p["notional"] * rate
            cash += fa
            p["funding"] += fa
            dr = p["dir"]
            op, hi, lo, cl = o[s][i], h[s][i], l[s][i], c[s][i]
            out = None
            if dr == 1:
                if not first and op <= p["sl"]:
                    out = (op, "sl", True)
                elif not first and op >= p["tp"]:
                    out = (op, "tp", False)
                elif lo <= p["sl"]:
                    out = (p["sl"], "sl", True)
                elif hi >= p["tp"]:
                    out = (p["tp"], "tp", False)
            else:
                if not first and op >= p["sl"]:
                    out = (op, "sl", True)
                elif not first and op <= p["tp"]:
                    out = (op, "tp", False)
                elif hi >= p["sl"]:
                    out = (p["sl"], "sl", True)
                elif lo <= p["tp"]:
                    out = (p["tp"], "tp", False)
            if out is None and max_h is not None and th[i] + step_h - th[p["i"]] >= max_h + p.get("extra", 0.0) - eps:
                more = None if at_limit is None else at_limit(dict(
                    symbol=s, dir=dr, entry=p["entry"], close=cl, sl=p["sl"], signal=int(d[j]), held=th[i] + step_h - th[p["i"]],
                    extra=p.get("extra", 0.0)))
                if more:                               # research only: more time, and a stop that can only move in the trade's favour
                    p["extra"] = p.get("extra", 0.0) + float(more["hours"])
                    p["sl"] = max(p["sl"], more["sl"]) if dr == 1 else min(p["sl"], more["sl"])
                else:
                    out = (cl, "time", True)
            if out is not None:
                exit_trade(s, i, out[0], out[1], out[2])
                again = cfg.reenter_after_time if out[1] == "time" else cfg.reenter_after_sl_tp
                blocked[s] = 0 if again else dr
                if stop_wait_hours and out[1] == "sl":
                    waits[s] = (dr, th[i] + step_h + float(stop_wait_hours))

        eq_t.append(idx[i])
        eq_v.append(cash + sum(p["dir"] * p["qty"] * (c[s][i] - p["entry"]) for s, p in pos.items()))

    for s in list(pos):                                # incomplete trades: data ended while still open
        exit_trade(s, n - 1, c[s][n - 1], "end_of_data", slip=False)
    eq_v[-1] = cash

    return BacktestResult(name, pd.Series(eq_v, index=eq_t, name=name), pd.DataFrame(trades, columns=TRADE_COLS), exec_hours)
