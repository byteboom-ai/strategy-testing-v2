"""RESEARCH ONLY - backtest experiment: evaluate strategies on 1H candles with the SAME real-world lookbacks (Meaning A).

Reads data/ (read-only) and research/tf_experiment_1h/data/ (extra 1h history). Uses src/ unchanged (engine, indicators,
strategies, metrics are imported, never edited). Writes ONLY to research/tf_experiment_1h/results/.
No network, no API keys, no orders, no live files.

Variants per strategy
  BASE  : the existing strategy on its own timeframe (1d, or 4h for S6)         [reproduced; must match results/summary.csv]
  1H-a  : same rule, windows scaled to 1h candles, stop width kept (ATR from the original-timeframe candles, last CLOSED one)
  1H-b  : same rule, windows scaled, ATR taken from 1h candles over the same real time (what a plain timeframe switch does)
S7, S8, S9 are not changed (reference rows only, and part of the 8-strategy portfolio).
"""
import json
import sys
from dataclasses import replace
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

import src.engine as eng  # noqa: E402
from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, TIMEFRAMES, UNIVERSE, ExecConfig  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.engine import BacktestResult, run_engine  # noqa: E402
from src.indicators import atr, realized_vol  # noqa: E402
from src.metrics import summarize  # noqa: E402
from src.strategies.s01_trend import TrendFollowing  # noqa: E402
from src.strategies.s02_mean_reversion import MeanReversion  # noqa: E402
from src.strategies.s03_vol_target import VolatilityTargeting  # noqa: E402
from src.strategies.s06_dual_momentum import DualMomentum  # noqa: E402
from src.strategies.s10_pairs import PairsTrading  # noqa: E402

HERE = Path(__file__).resolve().parent
RES = HERE / "results"
RES.mkdir(parents=True, exist_ok=True)
CAP = 1000.0
LOG: list[str] = []


def say(s: str = "") -> None:
    print(s)
    LOG.append(s)


# ---- the only process-local hook: let a candle table carry its own ATR column (used by variant 1H-a) -------------------
_orig_atr = eng._atr
eng._atr = lambda df, n: df["atr_ext"] if "atr_ext" in df.columns else _orig_atr(df, n)


class VolTarget1H(VolatilityTargeting):
    """S3 with the annualisation factor of hourly candles (365 days -> 365*24 hours). Everything else identical."""

    def signals(self, d):
        px = d.panel(self.timeframe, self.bases)["BTC"]
        vol = realized_vol(px, self.window, 365 * 24)
        w = (self.target_vol / vol).clip(upper=self.max_weight).replace([np.inf, -np.inf], np.nan)
        return pd.DataFrame({"BTC": w}, index=px.index).fillna(0.0)


# sid -> (class, kwargs for 1H, original tf hours, ATR period in 1h candles for variant b, warm-up candles needed)
SPECS = {
    1: (TrendFollowing, dict(fast=50 * 24, slow=200 * 24), 24.0, 14 * 24, 200 * 24),
    2: (MeanReversion, dict(bb_n=20 * 24, rsi_n=14 * 24), 24.0, 14 * 24, 20 * 24),
    3: (VolTarget1H, dict(window=20 * 24), 24.0, 14 * 24, 20 * 24 + 1),
    6: (DualMomentum, dict(lookback=180 * 4), 4.0, 14 * 4, 180 * 4 + 1),
    10: (PairsTrading, dict(window=60 * 24), 24.0, 14 * 24, 2 * 60 * 24 - 1),    # rolling beta, then rolling z of the residual
}


def make_1h(sid: int):
    cls, kw, *_ = SPECS[sid]
    st = cls(**kw)
    st.timeframe = "1h"
    return st


def mapped_atr(orig: pd.DataFrame, sig_index: pd.DatetimeIndex, orig_hours: float, n: int = 14) -> pd.Series:
    """ATR(14) of the ORIGINAL timeframe, as known at the close of each 1h signal candle (last original candle already closed)."""
    a = atr(orig, n)
    closes = a.index + pd.Timedelta(hours=orig_hours)
    pos = closes.searchsorted(sig_index + pd.Timedelta(hours=1), side="right") - 1
    vals = np.where(pos >= 0, a.to_numpy(float)[np.maximum(pos, 0)], np.nan)
    return pd.Series(vals, index=sig_index)


def run_1h(st, sid: int, d, cfg, start, variant: str) -> BacktestResult:
    _, _, ohrs, atr_n_b, _ = SPECS[sid]
    targets = st.signals(d).fillna(0.0)
    bases = list(targets.columns)
    candles = {b: d.candles["1h"][b] for b in bases}
    c = cfg
    if variant == "a":
        orig_tf = "1d" if ohrs == 24.0 else "4h"
        candles = {b: candles[b].assign(atr_ext=mapped_atr(d.candles[orig_tf][b], d.candles["1h"][b].index, ohrs, cfg.atr_period))
                   for b in bases}
    else:
        c = replace(cfg, atr_period=atr_n_b)
    return run_engine(candles, targets, c, 1.0, d.funding, start, f"{st.name} 1H-{variant}",
                      exec_candles={b: d.candles["1h"][b] for b in bases}, exec_hours=1.0)


# ---------------------------------------------------------------------------------------------------------------------
def row(res: BacktestResult, label: str, d, coins, capital: float) -> dict:
    a = summarize(res)
    t = res.trades
    tc = t[~t["incomplete"].astype(bool)] if len(t) else t
    n = max(len(tc), 1)
    ex = {k: int(v) for k, v in tc["reason"].value_counts().items()} if len(tc) else {}
    eq = res.equity
    hold = {}
    for c in ("BTC", "ETH"):
        px = d.candles["1h"][c]["close"].reindex(eq.index)
        hold[c] = capital * px.iloc[-1] / px.iloc[0]
    bh_set = np.mean([hold[c] for c in coins]) if coins else np.nan
    return dict(
        variant=label, net_pnl=round(a["final"] - capital, 1), final=round(a["final"], 1), ret_pct=round(a["ret_pct"], 1),
        trades=a["trades"], open_at_end=a["incomplete_trades"], win_rate=round(a["win_rate"], 1),
        profit_factor=round(a["profit_factor"], 2) if np.isfinite(a["profit_factor"]) else float("inf"),
        max_dd_pct=round(a["max_dd_pct"], 1), sl_exits=ex.get("sl", 0), sl_pct=round(100 * ex.get("sl", 0) / n, 1),
        tp_exits=ex.get("tp", 0), time_exits=ex.get("time", 0), signal_exits=ex.get("signal", 0),
        avg_hold_h=round(a["avg_hold_h"], 1), fees=round(a["fees"], 1),
        hold_btc=round(hold["BTC"] - capital, 1), hold_eth=round(hold["ETH"] - capital, 1),
        hold_coinset=None if not coins else round(bh_set - capital, 1),
    )


def combine(results: list, name: str) -> BacktestResult:
    eqs = pd.concat([r.equity for r in results], axis=1).sort_index().ffill()
    eqs = eqs.fillna(CAP)
    trades = pd.concat([r.trades for r in results], ignore_index=True)
    return BacktestResult(name, eqs.sum(axis=1), trades, 1.0)


def main() -> None:
    base_d = load_all(UNIVERSE)                                           # read-only
    d = load_all(UNIVERSE)
    for b in ("BTC", "ETH"):                                              # same hours, plus earlier history (research folder)
        ext = pd.read_csv(HERE / "data" / f"candles_{b}_1h.csv", index_col=0, parse_dates=True)
        ext.index = pd.to_datetime(ext.index, utc=True)
        d.candles["1h"][b] = ext.sort_index()
    cfg = ExecConfig(initial_capital=CAP)
    end = min(df.index[-1] for df in base_d.candles["1d"].values())
    start = end - pd.Timedelta(days=BACKTEST_DAYS)
    say(f"Window: {start} -> data end {d.candles['1h']['BTC'].index[-1]}   capital {CAP:.0f} per strategy   "
        f"fee {cfg.fee_rate:.2%} slippage {cfg.slippage:.2%}  SL {cfg.sl_atr}xATR TP {cfg.tp_atr}xATR  hold {cfg.min_hold_hours}-{cfg.max_hold_hours}h\n")

    # ---- CHECK 1: the existing versions must be reproduced exactly --------------------------------------------------------
    say("CHECK 1 - reproduce results/summary.csv (existing 1d/4h versions, same engine, extended 1h exec history)")
    ref = pd.read_csv(ROOT / "results" / "summary.csv").set_index("n")
    base: dict[int, BacktestResult] = {}
    ok = True
    for st in strategies.get({1, 2, 3, 6, 7, 8, 9, 10}):
        base[st.id] = st.backtest(d, cfg, start, limits=True)
        a = summarize(base[st.id])
        mine = (round(a["final"], 0), a["trades"], round(a["win_rate"]), round(a["fees"], 0), round(a["max_dd_pct"]))
        r = ref.loc[st.id]
        theirs = (r["final"], r["trades"], r["win_rate"], r["fees"], r["max_dd"])
        same = all(abs(float(x) - float(y)) < 1e-9 for x, y in zip(mine, theirs))
        ok &= same
        say(f"  S{st.id:<2} final/trades/win%/fees/maxDD  mine {mine}  existing {tuple(float(x) for x in theirs)}  -> {'MATCH' if same else 'MISMATCH'}")
    if not ok:
        say("\nSTOP: the existing results were not reproduced, so the comparison would not be valid.")
        (RES / "report.txt").write_text("\n".join(LOG), encoding="utf-8")
        sys.exit(1)

    # ---- CHECK 2: warm-up -------------------------------------------------------------------------------------------------
    say("\nCHECK 2 - warm-up: hourly candles available before the test start vs. needed")
    for sid, (_, _, _, atr_n, need) in SPECS.items():
        have = int((d.candles["1h"]["BTC"].index < start).sum())
        need_all = max(need, atr_n + 1)                                   # signal windows vs. the 1H-b ATR window
        say(f"  S{sid:<2} needs {need_all:>5}  has {have:>5}  -> {'OK' if have >= need_all else 'NOT ENOUGH'}")
        assert have >= need_all
    # (the existing 1d/4h versions were validated when the original backtest was run; their warm-up is unchanged)

    # ---- CHECK 3: no look-ahead in the 1H signals (cut the data at time T; the last signal must equal the full-data one) --
    say("\nCHECK 3 - look-ahead test: signal on data cut at T == signal on all data at T (10 times per strategy)")
    stamps = pd.date_range(start + pd.Timedelta(hours=7), d.candles["1h"]["BTC"].index[-1] - pd.Timedelta(hours=5), periods=10).floor("1h")
    for sid in SPECS:
        st = make_1h(sid)
        full = st.signals(d).fillna(0.0)
        bad = 0
        for ts in stamps:
            cut = st.signals(d.truncate(ts)).fillna(0.0)
            if not np.allclose(cut.iloc[-1].to_numpy(float), full.loc[cut.index[-1]].to_numpy(float), atol=1e-9, equal_nan=True):
                bad += 1
        say(f"  S{sid:<2} differences: {bad} of {len(stamps)}  -> {'OK' if bad == 0 else 'LOOK-AHEAD FOUND'}")
        assert bad == 0

    # ---- CHECK 4: the stop-width mapping (1H-a) only uses closed original candles ---------------------------------------
    say("\nCHECK 4 - 1H-a stop width: ATR changes only when a daily (or 4h) candle has just closed; value = that candle's ATR")
    for sid in (1, 6):
        ohrs = SPECS[sid][2]
        orig = d.candles["1d" if ohrs == 24.0 else "4h"]["BTC"]
        m = mapped_atr(orig, d.candles["1h"]["BTC"].index, ohrs)
        chg = m.index[(m.diff().fillna(0) != 0)]
        off = [t for t in chg if ((t + pd.Timedelta(hours=1)).hour * 60 + (t + pd.Timedelta(hours=1)).minute) % int(ohrs * 60) != 0]
        a0 = atr(orig, 14)
        t = pd.Timestamp("2026-09-15 13:00", tz="UTC")
        label = (t + pd.Timedelta(hours=1)).floor(f"{int(ohrs)}h") - pd.Timedelta(hours=ohrs)
        say(f"  S{sid:<2} change points off the close boundary: {len(off)}   spot check {t}: {m.loc[t]:.4f} vs ATR of candle {label}: {a0.loc[label]:.4f}")
        assert len(off) == 0 and abs(m.loc[t] - a0.loc[label]) < 1e-9

    # ---- the experiment ----------------------------------------------------------------------------------------------------
    results = {(sid, "BASE"): base[sid] for sid in base}
    for sid in SPECS:
        st = make_1h(sid)
        results[(sid, "1H-a")] = run_1h(st, sid, d, cfg, start, "a")
        results[(sid, "1H-b")] = run_1h(st, sid, d, cfg, start, "b")

    names = {s.id: s.name for s in strategies.get({1, 2, 3, 6, 7, 8, 9, 10})}
    coins = {1: ["BTC", "ETH"], 2: ["BTC"], 3: ["BTC"], 6: ["BTC", "ETH"], 7: ["BTC"], 8: ["BTC"], 9: [], 10: ["BTC", "ETH"]}
    tf0 = {1: "1d", 2: "1d", 3: "1d", 6: "4h", 7: "1d", 8: "1d", 9: "4h", 10: "1d"}
    rows = []
    for sid in sorted(names):
        for var in ("BASE", "1H-a", "1H-b"):
            if (sid, var) in results:
                r = row(results[(sid, var)], var if var != "BASE" else f"BASE ({tf0[sid]})", d, coins[sid], CAP)
                rows.append(dict(sid=sid, strategy=names[sid], **r))
    summary = pd.DataFrame(rows)
    summary.to_csv(RES / "summary_by_strategy.csv", index=False)

    comb_rows = []
    sets = {"5 tested strategies (S1,S2,S3,S6,S10)": [1, 2, 3, 6, 10], "all 8 tradeable (S7,S8,S9 unchanged)": [1, 2, 3, 6, 7, 8, 9, 10]}
    for label, ids in sets.items():
        for var in ("BASE", "1H-a", "1H-b"):
            rs = [results[(i, var if i in SPECS else "BASE")] for i in ids]
            comb = combine(rs, f"{label} {var}")
            cap = CAP * len(ids)
            r = row(comb, var, d, ["BTC", "ETH"], cap)
            r["hold_coinset"] = round(np.mean([r["hold_btc"], r["hold_eth"]]), 1)       # 50/50 BTC/ETH of the whole capital
            comb_rows.append(dict(portfolio=label, capital=cap, **r))
    combined = pd.DataFrame(comb_rows)
    combined.to_csv(RES / "summary_combined.csv", index=False)

    for (sid, var), res in results.items():
        res.trades.to_csv(RES / f"trades_S{sid:02d}_{var}.csv", index=False)
    pd.concat({f"S{sid:02d}_{var}": r.equity for (sid, var), r in results.items()}, axis=1, sort=True).to_csv(RES / "equity_curves.csv")

    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", 40)
    cols = ["variant", "net_pnl", "trades", "open_at_end", "win_rate", "profit_factor", "max_dd_pct", "sl_exits", "sl_pct",
            "tp_exits", "time_exits", "signal_exits", "avg_hold_h", "fees", "hold_btc", "hold_eth", "hold_coinset"]
    say("\n" + "=" * 100 + "\nRESULTS PER STRATEGY (net_pnl and buy&hold in USDT on 1,000; hold_* = buy-and-hold net P/L over the same window)\n" + "=" * 100)
    for sid in sorted(names):
        say(f"\nS{sid} {names[sid]}")
        say(summary[summary.sid == sid][cols].to_string(index=False))
    say("\n" + "=" * 100 + "\nCOMBINED PORTFOLIOS (independent 1,000 USDT sleeves added together; hold_* on the whole capital, 50/50 BTC/ETH)\n" + "=" * 100)
    for label in sets:
        say(f"\n{label}")
        say(combined[combined.portfolio == label][cols].to_string(index=False))
    (RES / "report.txt").write_text("\n".join(LOG), encoding="utf-8")
    (RES / "settings.json").write_text(json.dumps(dict(
        window_start=str(start), data_end=str(d.candles["1h"]["BTC"].index[-1]), capital=CAP, fee=cfg.fee_rate, slippage=cfg.slippage,
        sl_atr=cfg.sl_atr, tp_atr=cfg.tp_atr, min_hold_h=cfg.min_hold_hours, max_hold_h=cfg.max_hold_hours,
        scaled_windows={str(k): v[1] for k, v in SPECS.items()}), indent=2), encoding="utf-8")
    say(f"\nSaved to {RES}")


if __name__ == "__main__":
    main()
