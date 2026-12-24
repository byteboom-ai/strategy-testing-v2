"""Hourly simulator for the funding-carry position (long spot + short perpetual).

Same rules as `engine.run_engine`, adapted to a two-leg position:

* Executed on 1h candles using the REAL spot and perpetual prices of each leg (no approximation).
* Entry/exit at the open of the first 1h candle after the daily signal candle has closed.
* Holding rule: a signal exit only after `min_hold_hours` (and only if the exit signal still exists);
  force-close after `max_hold_hours`; a position open when the data ends is labelled "end_of_data".
* SL/TP are active from the first candle. They act on the COMBINED price P&L of the two legs, as a fraction
  of the notional of one leg (`sl_pct` / `tp_pct`). That P&L is checked at the open, high, low and close of
  each candle, assuming both legs make their extremes together (they are almost perfectly correlated; the
  OHLC data does not tell which leg moved first). SL wins if both are crossed in one candle. Because the
  position is delta-neutral this only triggers on a large basis move, which is rare.
* Funding is received on the perp short (rate x perp notional at that candle's open); negative rates cost
  money. A settlement is only paid to a position that was already open before the settlement instant.
* Costs: perp taker fee + spot fee + slippage on both legs, on entry and on exit.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from .config import ExecConfig
from .engine import TRADE_COLS, BacktestResult, funding_by_bar, signal_rows

EXTRA_COLS = ["spot_entry", "spot_exit"]


def run_carry(
    perp: dict,
    spot: dict,
    targets: pd.DataFrame,
    cfg: ExecConfig,
    signal_hours: float,
    funding: dict,
    start: pd.Timestamp | None = None,
    name: str = "",
    perp_leverage: float = 3.0,
    spot_fee: float | None = None,
    exec_hours: float = 1.0,
) -> BacktestResult:
    syms = list(targets.columns)
    sig_idx = targets.index
    idx = None
    for s in syms:
        ix = perp[s].index.intersection(spot[s].index)
        idx = ix if idx is None else idx.union(ix)
    idx = idx[idx >= sig_idx[0] + pd.Timedelta(hours=signal_hours)]
    n = len(idx)
    th = ((idx - idx[0]) / pd.Timedelta(hours=1)).to_numpy(float)
    step_h, eps = float(exec_hours), 1e-9

    k = signal_rows(sig_idx, signal_hours, idx)
    W_sig = np.nan_to_num(targets.to_numpy(float))
    W = np.where((k >= 0)[:, None], W_sig[np.maximum(k, 0)], 0.0)

    P, S, valid, fin, fat = {}, {}, {}, {}, {}
    for s in syms:
        p, q = perp[s].reindex(idx), spot[s].reindex(idx)
        valid[s] = (p["open"].notna() & q["open"].notna()).to_numpy()
        pc, sc = p["close"].ffill(), q["close"].ffill()
        P[s] = {"o": p["open"].fillna(pc).to_numpy(float), "h": p["high"].fillna(pc).to_numpy(float),
                "l": p["low"].fillna(pc).to_numpy(float), "c": pc.to_numpy(float)}
        S[s] = {"o": q["open"].fillna(sc).to_numpy(float), "h": q["high"].fillna(sc).to_numpy(float),
                "l": q["low"].fillna(sc).to_numpy(float), "c": sc.to_numpy(float)}
        fin[s], fat[s] = funding_by_bar(funding.get(s), idx, exec_hours)

    eff = 1.0 / (1.0 + 1.0 / perp_leverage)             # notional per $1 of capital (spot + perp margin)
    i0 = 0 if start is None else int(idx.searchsorted(start))
    min_h = cfg.min_hold_hours or None
    max_h = cfg.max_hold_hours
    spot_fee = cfg.spot_fee_rate if spot_fee is None else spot_fee
    slip = cfg.slippage

    cash = cfg.initial_capital
    pos: dict[str, dict] = {}
    blocked = {s: 0 for s in syms}
    trades: list[dict] = []

    def pnl(p: dict, sp: float, pp: float) -> float:
        return p["q"] * ((sp - p["spot_e"]) - (pp - p["perp_e"]))

    def exit_trade(s: str, i: int, reason: str, gross_price_pnl: float | None, slipped: bool) -> None:
        nonlocal cash
        p = pos.pop(s)
        sp, pp = S[s]["o"][i], P[s]["o"][i]
        if reason in ("time", "end_of_data"):
            sp, pp = S[s]["c"][i], P[s]["c"][i]
        sx, px = (sp * (1 - slip), pp * (1 + slip)) if slipped else (sp, pp)
        if gross_price_pnl is None:                       # exit at the prices of this candle
            gross = pnl(p, sx, px)
        else:                                             # SL / TP: P&L fixed at the threshold, less exit slippage
            gross = gross_price_pnl - (p["q"] * (sp + pp) * slip if slipped else 0.0)
        fee_out = p["q"] * sx * spot_fee + p["q"] * px * cfg.fee_rate
        cash += gross - fee_out
        fees = p["fee_in"] + fee_out
        held = (th[i] - th[p["i"]]) + (0.0 if reason == "signal" else step_h)
        trades.append(dict(
            symbol=s, direction="carry", entry_time=idx[p["i"]], exit_bar=idx[i], reason=reason,
            incomplete=reason == "end_of_data", bars_held=int(round(held / step_h)), hold_hours=held,
            entry_price=p["perp_e"], exit_price=px, notional=p["N"], gross_pnl=gross, fees=fees,
            funding=p["funding"], net_pnl=gross - fees + p["funding"], spot_entry=p["spot_e"], spot_exit=sx,
        ))

    def mtm(i: int, key: str) -> float:
        return sum(pnl(p, S[s][key][i], P[s][key][i]) for s, p in pos.items())

    step = pd.Timedelta(hours=step_h)
    eq_t, eq_v = [idx[i0 - 1] if i0 > 0 else idx[0] - step], [cash]
    for i in range(i0, n):
        w = W[i]
        d = (w > 1e-9).astype(int)                      # long carry only
        for j, s in enumerate(syms):
            if blocked[s] != 0 and d[j] != blocked[s]:
                blocked[s] = 0
        for j, s in enumerate(syms):                    # deferred signal exits at the open
            p = pos.get(s)
            if p is not None and d[j] == 0 and (min_h is None or th[i] - th[p["i"]] >= min_h - eps):
                exit_trade(s, i, "signal", None, True)

        eq_now = cash + sum(pnl(p, S[s]["o"][i], P[s]["o"][i]) for s, p in pos.items())
        for j, s in enumerate(syms):                    # entries at the open
            if s in pos or d[j] == 0 or blocked[s] != 0 or eq_now <= 0 or not valid[s][i]:
                continue
            N = eq_now * w[j] * eff
            if N <= 0:
                continue
            spot_e, perp_e = S[s]["o"][i] * (1 + slip), P[s]["o"][i] * (1 - slip)
            q = N / spot_e
            fee_in = q * spot_e * spot_fee + q * perp_e * cfg.fee_rate
            cash -= fee_in
            pos[s] = dict(q=q, spot_e=spot_e, perp_e=perp_e, N=N, i=i, fee_in=fee_in, funding=0.0,
                          sl=-cfg.sl_pct * N, tp=cfg.tp_pct * N)

        for j, s in enumerate(syms):                    # funding, then SL / TP / max-hold
            p = pos.get(s)
            if p is None:
                continue
            first = p["i"] == i
            rate = fin[s][i] + (0.0 if first else fat[s][i])
            fa = p["q"] * P[s]["o"][i] * rate           # short perp: receives positive funding
            cash += fa
            p["funding"] += fa
            pts = [pnl(p, S[s][x][i], P[s][x][i]) for x in ("o", "h", "l", "c")]
            lo_pnl, hi_pnl = min(pts[1:] if first else pts), max(pts[1:] if first else pts)
            out = None
            if lo_pnl <= p["sl"]:
                out = ("sl", p["sl"] if (first or pts[0] > p["sl"]) else pts[0])
            elif hi_pnl >= p["tp"]:
                out = ("tp", p["tp"] if (first or pts[0] < p["tp"]) else pts[0])
            if out is None and max_h is not None and th[i] + step_h - th[p["i"]] >= max_h - eps:
                out = ("time", None)
            if out is not None:
                exit_trade(s, i, out[0], out[1], True)
                again = cfg.reenter_after_time if out[0] == "time" else cfg.reenter_after_sl_tp
                blocked[s] = 0 if again else 1

        eq_t.append(idx[i])
        eq_v.append(cash + mtm(i, "c"))

    for s in list(pos):
        exit_trade(s, n - 1, "end_of_data", None, False)
    eq_v[-1] = cash

    trades_df = pd.DataFrame(trades, columns=TRADE_COLS + EXTRA_COLS)
    return BacktestResult(name, pd.Series(eq_v, index=eq_t, name=name), trades_df, exec_hours)
