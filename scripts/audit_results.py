"""Audit a finished backtest: rebuild every number from the trade files, equity curves and raw funding data.

    python scripts/audit_results.py

Reads results/ (written by run_backtest.py) and data/. Writes results/detailed_report.csv and results/audit_report.txt.
Nothing here changes a strategy or a result; it only recomputes and compares.

Slippage is not stored in the trade files: it is built into the fill prices. It is recovered exactly from the fill rules in
engine.py:  entry fill = raw*(1+dir*slip);  exit fill = raw*(1-dir*slip) except take-profit and end-of-data exits, which are
filled at the raw price. So per trade:  entry slip = notional*slip/(1+dir*slip),  exit slip = qty*exit_price*slip/(1-dir*slip).
Gross P&L before slippage = gross_pnl (after slippage, as logged) + slippage.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from src import strategies  # noqa: E402
from src.config import DATA_DIR, ExecConfig  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.config import UNIVERSE  # noqa: E402

RES = Path(__file__).resolve().parents[1] / "results"
CFG = ExecConfig()
TOL = 1e-6
NO_SLIP_EXIT = {"tp", "end_of_data"}


def load_trades(path: Path) -> pd.DataFrame:
    t = pd.read_csv(path)
    for c in ("entry_time", "exit_bar"):
        t[c] = pd.to_datetime(t[c], utc=True)
    t["incomplete"] = t["incomplete"].astype(bool)
    return t


def slippage_cost(t: pd.DataFrame) -> pd.Series:
    """Exact dollar slippage per perpetual trade (see module docstring)."""
    if t.empty:
        return pd.Series(dtype=float)
    d = np.where(t["direction"] == "long", 1.0, -1.0)
    s = CFG.slippage
    entry = t["notional"] * s / (1 + d * s)
    qty = t["notional"] / t["entry_price"]
    exit_ = np.where(t["reason"].isin(NO_SLIP_EXIT), 0.0, qty * t["exit_price"] * s / (1 - d * s))
    return pd.Series(entry + exit_, index=t.index)


def carry_slippage_cost(t: pd.DataFrame) -> pd.Series:
    """Funding carry: long spot, short perp, slippage on all four fills."""
    if t.empty:
        return pd.Series(dtype=float)
    s = CFG.slippage
    q = t["notional"] / t["spot_entry"]
    return q * (t["spot_entry"] / (1 + s) * s + t["entry_price"] / (1 - s) * s) + \
        np.where(t["reason"] == "end_of_data", 0.0, q * (t["spot_exit"] / (1 - s) * s + t["exit_price"] / (1 + s) * s))


def expected_funding(t: pd.DataFrame, funding: dict) -> pd.Series:
    """Funding recomputed from the raw settlements. A settlement is paid when entry < ts <= exit bar (a signal exit happens
    at the open, before that open's settlement, so for signal exits ts < exit bar). All settlements sit on 8h marks, i.e.
    exactly on a candle open, never strictly inside a 1h candle."""
    out = []
    for _, r in t.iterrows():
        f = funding.get(r["symbol"])
        if f is None:
            out.append(np.nan)
            continue
        hi = r["exit_bar"] if r["reason"] != "signal" else r["exit_bar"] - pd.Timedelta(microseconds=1)
        rates = f[(f.index > r["entry_time"]) & (f.index <= hi)]
        sign = 1.0 if r["direction"] == "long" else -1.0
        out.append(-sign * r["notional"] * rates.sum() if r["direction"] != "carry" else r["notional"] * rates.sum())
    return pd.Series(out, index=t.index)


def max_drawdown_pct(eq: pd.Series) -> float:
    return float(((eq.cummax() - eq) / eq.cummax()).max() * 100)


def main() -> int:
    data = load_all(UNIVERSE)
    summary = pd.read_csv(RES / "summary.csv").set_index("n")
    base = pd.read_csv(RES / "baseline_unrestricted.csv").set_index("n")
    curves = pd.read_csv(RES / "equity_curves.csv", index_col=0, parse_dates=True)
    names = {s.id: s.name for s in strategies.get(include_skipped=True)}

    problems: list[str] = []
    lines: list[str] = []
    rows: list[dict] = []

    def log(msg: str) -> None:
        lines.append(msg)

    def bad(msg: str) -> None:
        problems.append(msg)
        log(f"  PROBLEM: {msg}")

    for variant, suffix, col_suffix, tab in (("4-24h rule", "4_24h_rule", "", summary),
                                              ("UNRESTRICTED baseline (research only)", "unrestricted_baseline", " (unrestricted baseline)", base)):
        log(f"\n===== {variant} =====")
        for sid in sorted(names):
            p = RES / f"trades_{sid:02d}_{suffix}.csv"
            if not p.exists():
                log(f"[{sid}] {names[sid]}: no trade file ({'SKIPPED' if sid == 5 else 'missing'})")
                if sid != 5:
                    bad(f"[{sid}] {variant}: trade file missing")
                continue
            t = load_trades(p)
            done, inc = t[~t.incomplete], t[t.incomplete]
            carry = (t["direction"] == "carry").any()
            slip = carry_slippage_cost(t) if carry else slippage_cost(t)
            log(f"[{sid}] {names[sid]}: {len(t)} trades ({len(done)} completed, {len(inc)} incomplete)")

            # 1. per-trade identities
            if len(t):
                if ((t.net_pnl - (t.gross_pnl - t.fees + t.funding)).abs() > TOL).any():
                    bad(f"[{sid}] {variant}: net != gross - fees + funding on some trades")
                if not carry:
                    d = np.where(t.direction == "long", 1.0, -1.0)
                    g = d * (t.notional / t.entry_price) * (t.exit_price - t.entry_price)
                    if ((g - t.gross_pnl).abs() > 1e-6).any():
                        bad(f"[{sid}] {variant}: gross_pnl does not match prices on some trades")
                    qty = t.notional / t.entry_price
                    fee = t.notional * CFG.fee_rate + qty * t.exit_price * CFG.fee_rate
                    if ((fee - t.fees).abs() > 1e-6).any():
                        bad(f"[{sid}] {variant}: fees do not match 0.05% per side on some trades")
                else:
                    q = t.notional / t.spot_entry
                    fee = q * t.spot_entry * CFG.spot_fee_rate + q * t.entry_price * CFG.fee_rate + \
                        q * t.spot_exit * CFG.spot_fee_rate + q * t.exit_price * CFG.fee_rate
                    if ((fee - t.fees).abs() > 1e-6).any():
                        bad(f"[{sid}] {variant}: carry fees do not match spot 0.10% + perp 0.05% on both legs")
                ef = expected_funding(t, data.funding)
                if (carry is False) and ((ef - t.funding).abs() > 1e-6).any():
                    bad(f"[{sid}] {variant}: funding differs from the raw settlements on {(ef - t.funding).abs().gt(1e-6).sum()} trades")
                # 2. holding rule (only for the strict variant)
                if suffix == "4_24h_rule":
                    if (t.hold_hours > 24 + 1e-9).any():
                        bad(f"[{sid}] {variant}: a trade is held longer than 24h")
                    sig = t[t.reason == "signal"]
                    if (sig.hold_hours < 4 - 1e-9).any():
                        bad(f"[{sid}] {variant}: a signal exit happened before 4h")
                # 3. no overlap per symbol
                for sym, g in t.sort_values("entry_time").groupby("symbol"):
                    if (g.entry_time.iloc[1:].to_numpy() < g.exit_bar.iloc[:-1].to_numpy()).any():
                        bad(f"[{sid}] {variant}: overlapping trades on {sym}")

            # 4. equity curve vs trades vs summary
            col = f"{sid:02d} {names[sid]}{col_suffix}"
            eq = curves[col].dropna() if col in curves else None
            if eq is None:
                bad(f"[{sid}] {variant}: no equity curve column '{col}'")
                continue
            net = float(t.net_pnl.sum()) if len(t) else 0.0
            if abs(eq.iloc[-1] - (CFG.initial_capital + net)) > 1e-4:
                bad(f"[{sid}] {variant}: final equity {eq.iloc[-1]:.4f} != 1000 + sum(net_pnl) {CFG.initial_capital + net:.4f}")
            row = tab.loc[sid] if sid in tab.index else None
            dd = max_drawdown_pct(eq)
            if row is not None:
                if abs(round(eq.iloc[-1]) - row["final"]) > 1:
                    bad(f"[{sid}] {variant}: summary final {row['final']} != equity curve {eq.iloc[-1]:.1f}")
                if abs(dd - row["max_dd"]) > 1:
                    bad(f"[{sid}] {variant}: summary max drawdown {row['max_dd']} != recomputed {dd:.1f}")
                nt = int(row["trades"]) if "trades" in row else None
                if nt is not None and nt != len(done):
                    bad(f"[{sid}] {variant}: summary trades {nt} != completed trades in file {len(done)}")
                if "win_rate" in row and len(done):
                    wr = 100 * (done.net_pnl > 0).mean()
                    if abs(wr - row["win_rate"]) > 1:
                        bad(f"[{sid}] {variant}: summary win rate {row['win_rate']} != recomputed {wr:.1f}")

            gross_after = float(t.gross_pnl.sum()) if len(t) else 0.0
            sl = float(slip.sum()) if len(t) else 0.0
            fees, fund = (float(t.fees.sum()), float(t.funding.sum())) if len(t) else (0.0, 0.0)
            rows.append(dict(
                n=sid, strategy=names[sid], variant="4-24h rule" if suffix == "4_24h_rule" else "unrestricted (research only)",
                completed_trades=len(done), incomplete_trades=len(inc),
                win_rate_pct=round(100 * (done.net_pnl > 0).mean(), 1) if len(done) else np.nan,
                gross_pnl_before_costs=round(gross_after + sl, 2), slippage=round(-sl, 2), fees=round(-fees, 2), funding=round(fund, 2),
                net_pnl=round(net, 2), final_equity=round(float(eq.iloc[-1]), 2), return_pct=round(100 * net / CFG.initial_capital, 2),
                max_drawdown_pct=round(dd, 1),
                avg_hold_h=round(done.hold_hours.mean(), 1) if len(done) else np.nan,
                median_hold_h=round(done.hold_hours.median(), 1) if len(done) else np.nan,
                exit_reasons=str(t.reason.value_counts().to_dict()),
            ))
            # identity: before-costs gross - slippage - fees + funding == net
            r = rows[-1]
            if abs(r["gross_pnl_before_costs"] + r["slippage"] + r["fees"] + r["funding"] - r["net_pnl"]) > 0.02:
                bad(f"[{sid}] {variant}: gross + slippage + fees + funding != net")

    # Funding Carry: explain why there are no trades, from the raw funding data
    log("\n===== Funding Carry: why no trades? =====")
    st = [s for s in strategies.get() if s.id == 4][0]
    daily = st._daily_funding(data)
    avg = daily.rolling(st.avg_days).mean()
    win = avg[avg.index >= pd.Timestamp("2026-06-23", tz="UTC")]
    log(f"  entry threshold: 7-day average funding >= {st.enter:.4%} per day")
    for b in st.bases:
        log(f"  {b}: highest 7-day average in the test window = {win[b].max():.4%} per day "
            f"(days above threshold: {(win[b] >= st.enter).sum()} of {len(win)})")
    if (win >= st.enter).any().any():
        bad("Funding Carry has days above its entry threshold but made no trades")

    rep = pd.DataFrame(rows)
    rep.to_csv(RES / "detailed_report.csv", index=False)
    log("\n===== RESULT =====")
    log(f"{len(problems)} problems" if problems else "0 problems: every figure reconciles with the trade records, equity curves and raw funding data.")
    (RES / "audit_report.txt").write_text("\n".join(lines))
    print("\n".join(lines))
    with pd.option_context("display.width", 250, "display.max_columns", 30, "display.max_colwidth", 60):
        print("\n", rep.drop(columns=["exit_reasons"]).to_string(index=False))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
