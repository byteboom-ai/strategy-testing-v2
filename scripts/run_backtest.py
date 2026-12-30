"""Step 5: backtest all strategies over the last N days.

    python scripts/run_backtest.py                 # previous 6 months (180 days), strategies 1-4 and 6-10
    python scripts/run_backtest.py --only 1,2,3,4  # just some
    python scripts/run_backtest.py --pct-stops     # fixed % SL/TP instead of ATR-based

Every strategy is executed on 1h candles with the manager's 4-24h holding rule. It is also run once without
holding limits, shown in a separate "research baseline" table, so you can see what the rule costs.
Results are written to results/.
"""
import argparse
import sys
from dataclasses import replace
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, RESULTS_DIR, UNIVERSE, ExecConfig  # noqa: E402
from src.data_loader import MissingData, load_all  # noqa: E402
from src.metrics import summarize  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=BACKTEST_DAYS, help="length of the backtest window (default 180 = 6 months)")
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--only", type=str, default="")
    ap.add_argument("--pct-stops", action="store_true")
    ap.add_argument("--sl", type=float, default=None, help="SL: ATR multiple (or fraction with --pct-stops)")
    ap.add_argument("--tp", type=float, default=None, help="TP: ATR multiple (or fraction with --pct-stops)")
    args = ap.parse_args()

    cfg = ExecConfig(initial_capital=args.capital)
    if args.pct_stops:
        cfg = replace(cfg, sl_mode="pct")
    if args.sl is not None:
        cfg = replace(cfg, sl_pct=args.sl, sl_atr=args.sl)
    if args.tp is not None:
        cfg = replace(cfg, tp_pct=args.tp, tp_atr=args.tp)

    d = load_all(UNIVERSE)
    if "BTC" not in d.candles["1d"]:
        sys.exit("No data found. Run: python scripts/download_data.py")
    if "BTC" not in d.candles.get("1h", {}):
        sys.exit("No 1h candles found. Run: python scripts/download_data.py")
    end = min(df.index[-1] for df in d.candles["1d"].values())
    start = end - pd.Timedelta(days=args.days)
    print(f"Backtest window: {start.date()} -> {end.date()}  start capital ${cfg.initial_capital:,.0f}\n")

    ids = {int(x) for x in args.only.split(",") if x} or None
    rows, base_rows, equities = [], [], {}
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    for st in strategies.get(ids, include_skipped=True):
        if st.skip_reason:                                            # a strategy of the set that is switched off (none today)
            rows.append(dict(n=st.id, strategy=st.name, tf=st.timeframe, note=st.skip_reason))
            print(f"[{st.id}] {st.name}: {st.skip_reason}")
            continue
        try:
            real = st.backtest(d, cfg, start, limits=True)            # the actual strategy: 4-24h rule
            base = st.backtest(d, cfg, start, limits=False)           # research baseline: no holding limits
        except MissingData as e:
            rows.append(dict(n=st.id, strategy=st.name, tf=st.timeframe, note=str(e)))
            print(f"[{st.id}] {st.name}: SKIPPED - {e}")
            continue
        except Exception as e:  # noqa: BLE001
            rows.append(dict(n=st.id, strategy=st.name, tf=st.timeframe, note=f"error: {e}"))
            print(f"[{st.id}] {st.name}: ERROR - {e}")
            continue
        a, b = summarize(real), summarize(base)
        btc = d.candles["1h"]["BTC"]["close"].reindex(real.equity.index)
        hold = cfg.initial_capital * btc.iloc[-1] / btc.iloc[0]
        rows.append(dict(
            n=st.id, strategy=st.name, tf=st.timeframe, final=round(a["final"], 0), btc_hold=round(hold, 0),
            max_dd=round(a["max_dd_pct"]), sharpe=round(a["sharpe"], 2), trades=a["trades"],
            incomplete_end_of_data=a["incomplete_trades"], win_rate=round(a["win_rate"]), fees=round(a["fees"], 0),
            avg_hold_h=round(a["avg_hold_h"], 1), min_hold_h=round(a["min_hold_h"], 1),
            max_hold_h=round(a["max_hold_h"], 1), exits=a["exits"],
        ))
        base_rows.append(dict(
            n=st.id, strategy=st.name + " - UNRESTRICTED (research only)", final=round(b["final"], 0),
            max_dd=round(b["max_dd_pct"]), sharpe=round(b["sharpe"], 2), trades=b["trades"],
            incomplete_end_of_data=b["incomplete_trades"], fees=round(b["fees"], 0), avg_hold_h=round(b["avg_hold_h"], 1),
        ))
        real.trades.to_csv(RESULTS_DIR / f"trades_{st.id:02d}_4_24h_rule.csv", index=False)
        base.trades.to_csv(RESULTS_DIR / f"trades_{st.id:02d}_unrestricted_baseline.csv", index=False)
        equities[f"{st.id:02d} {st.name}"] = real.equity
        equities[f"{st.id:02d} {st.name} (unrestricted baseline)"] = base.equity

    table, base_table = pd.DataFrame(rows), pd.DataFrame(base_rows)
    table.to_csv(RESULTS_DIR / "summary.csv", index=False)
    base_table.to_csv(RESULTS_DIR / "baseline_unrestricted.csv", index=False)
    if equities:
        pd.concat(equities, axis=1, sort=True).to_csv(RESULTS_DIR / "equity_curves.csv")
    with pd.option_context("display.width", 250, "display.max_columns", 30, "display.max_colwidth", 60):
        print(f"RESULTS: 4-24h holding rule (min {cfg.min_hold_hours}h, max {cfg.max_hold_hours}h), 1h execution\n")
        print(table.to_string(index=False))
        print("\nRESEARCH BASELINE ONLY (no holding limits; not the manager's strategy):\n")
        print(base_table.to_string(index=False))
    print(f"\nSaved to {RESULTS_DIR}")


if __name__ == "__main__":
    main()
