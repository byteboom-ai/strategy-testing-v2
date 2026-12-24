"""RESEARCH ONLY - diagnostics for the 1H experiment (read-only; writes results/diagnostics.txt)."""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import run_experiment as rx  # noqa: E402  (importing it only defines functions and the process-local ATR hook; main() is not run)
from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, UNIVERSE, ExecConfig  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.indicators import rsi, sma  # noqa: E402

OUT: list[str] = []


def say(s=""):
    print(s)
    OUT.append(s)


def main():
    base_d = load_all(UNIVERSE)
    d = load_all(UNIVERSE)
    for b in ("BTC", "ETH"):
        e = pd.read_csv(HERE / "data" / f"candles_{b}_1h.csv", index_col=0, parse_dates=True)
        e.index = pd.to_datetime(e.index, utc=True)
        d.candles["1h"][b] = e.sort_index()
    cfg = ExecConfig(initial_capital=1000.0)
    start = min(df.index[-1] for df in base_d.candles["1d"].values()) - pd.Timedelta(days=BACKTEST_DAYS)

    say("S2 Mean reversion - why 1H makes no trade (test window only)")
    for label, tf, bb_n, rsi_n in (("1d (existing)", "1d", 20, 14), ("1h (scaled)", "1h", 480, 336)):
        px = d.panel(tf, ["BTC"])["BTC"]
        mid = sma(px, bb_n)
        lower = mid - 2.0 * px.rolling(bb_n).std()
        r = rsi(px, rsi_n)
        w = px.index >= start
        say(f"  {label:14} candles {int(w.sum()):>5} | price below lower band: {int(((px < lower) & w).sum()):>4} | RSI<35: {int(((r < 35) & w).sum()):>4} "
            f"| both: {int((((px < lower) & (r < 35)) & w).sum()):>4} | RSI min {r[w].min():.1f} max {r[w].max():.1f}")

    say("\nHow noisy is a 6-month result? approximate standard error of total net P/L = sd(trade P/L) x sqrt(trades) (treats trades as independent)")
    for sid in (1, 3, 6, 10):
        for var in ("BASE", "1H-a", "1H-b"):
            if var == "BASE":
                st = strategies.get({sid})[0]
                res = st.backtest(d, cfg, start, limits=True)
            else:
                st = rx.make_1h(sid)
                res = rx.run_1h(st, sid, d, cfg, start, var[-1])
            t = res.trades[~res.trades["incomplete"].astype(bool)]
            sd = t["net_pnl"].std()
            say(f"  S{sid:<2} {var:5} trades {len(t):>3}  mean {t['net_pnl'].mean():+6.2f}  sd {sd:6.2f}  total {t['net_pnl'].sum():+8.1f}  approx. +/- {sd * np.sqrt(len(t)):5.1f}")

    say("\nEntry timing: share of entries that did NOT happen at 00:00 UTC (in both versions, re-entries after a stop, target or 24h exit can fall on other hours)")
    for sid in (1, 3, 10):
        for var in ("BASE", "1H-a"):
            if var == "BASE":
                res = strategies.get({sid})[0].backtest(d, cfg, start, limits=True)
            else:
                res = rx.run_1h(rx.make_1h(sid), sid, d, cfg, start, "a")
            et = pd.to_datetime(res.trades["entry_time"], utc=True)
            say(f"  S{sid:<2} {var:5} entries {len(et):>3}  not at 00:00 UTC: {100 * (et.dt.hour != 0).mean():5.1f}%")
    (rx.RES / "diagnostics.txt").write_text("\n".join(OUT), encoding="utf-8")


if __name__ == "__main__":
    main()
