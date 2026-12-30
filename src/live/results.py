"""Per-strategy results: what each strategy has actually done in live demo trading, next to its backtest. Display only: it reads trade
records, it never trades, never changes a strategy and never writes to the trade records.

Live numbers come from the real demo fills (net of real fees) when demo execution is on, otherwise from the paper book (estimated
costs). The first manual test trades (strategy 0 / reason "test") are not strategy trades and are left out. The backtest numbers are the
strict 4-24h-rule run in results/trades_XX_4_24h_rule.csv; that run still used the take-profit that Version 2 no longer has.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

import pandas as pd

RESULTS_DIR = Path(__file__).resolve().parents[2] / "results"
MIN_TRADES = 10            # below this many closed trades a strategy's result is shown but NOT judged
EXIT_KEYS = ("sl", "signal", "time")
EXIT_LABEL = {"sl": "stop-loss", "signal": "signal", "time": "24h limit", "other": "other"}
SKIPPED: dict = {}         # strategies that are in the set but switched off, with the reason. None today: News trading (5) was archived and left the set


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if v == v else None


def _sid(t: dict):
    if t.get("sid") is not None:
        return int(t["sid"])
    try:
        return int(str(t.get("key", "")).split(":")[0])
    except ValueError:
        return None


def normalize(t: dict) -> dict | None:
    """One closed trade (demo executor record or paper-book record) in a common shape. None for manual test trades."""
    sid = _sid(t)
    if sid in (None, 0) or t.get("reason") == "test" or t.get("manual"):
        return None
    net, gross, fees = _num(t.get("net_pnl")), _num(t.get("gross_pnl")), _num(t.get("fees"))
    funding = _num(t.get("funding")) or 0.0
    if fees is None and net is not None and gross is not None:
        fees = gross - net + funding
    entry = _num(t.get("entry_price"))
    notional = _num(t.get("notional"))
    if notional is None and entry and _num(t.get("qty")):
        notional = entry * float(t["qty"])
    reason = str(t.get("reason") or "")
    return dict(sid=sid, name=t.get("strategy") or t.get("name") or f"Strategy {sid}", net=net, gross=gross, fees=fees, funding=funding,
                notional=notional, hold=_num(t.get("hold_hours")), reason=reason if reason in EXIT_KEYS else "other",
                coin=t.get("coin"), side=t.get("side"))


def load_backtest(results_dir: Path | None = None) -> dict[int, dict]:
    """Backtest figures per strategy (strict 4-24h rule run). The headline numbers are those of the published report
    (results/detailed_report.csv); the per-trade % of notional is computed from the saved trade files (completed trades)."""
    import ast

    d = Path(results_dir) if results_dir else RESULTS_DIR
    out: dict[int, dict] = {}
    try:
        rep = pd.read_csv(d / "detailed_report.csv")
        rep = rep[rep["variant"] == "4-24h rule"]
    except Exception:  # noqa: BLE001
        rep = None
    if rep is not None:
        for _, r in rep.iterrows():
            try:
                reasons = ast.literal_eval(str(r.get("exit_reasons") or "{}"))
            except (ValueError, SyntaxError):
                reasons = {}
            n = int(r["completed_trades"])
            out[int(r["n"])] = dict(trades=n, incomplete=int(r.get("incomplete_trades") or 0), net=round(float(r["net_pnl"]), 2),
                                    win_rate=None if not n else round(float(r["win_rate_pct"]), 1),
                                    avg_hold=None if not n else round(float(r["avg_hold_h"]), 1),
                                    exits={k: int(reasons.get(k, 0)) for k in EXIT_KEYS})
    for f in sorted(d.glob("trades_*_4_24h_rule.csv")):
        try:
            sid, df = int(f.name.split("_")[1]), pd.read_csv(f)
        except Exception:  # noqa: BLE001
            continue
        if "incomplete" in df.columns:
            df = df[~df["incomplete"].astype(bool)]
        n = len(df)
        if sid not in out:                                          # no report available: fall back to the trade file alone
            reasons = df["reason"].value_counts().to_dict() if "reason" in df.columns else {}
            out[sid] = dict(trades=n, incomplete=0, net=round(float(df["net_pnl"].sum()), 2) if n else 0.0,
                            win_rate=round(100 * float((df["net_pnl"] > 0).mean()), 1) if n else None,
                            avg_hold=round(float(df["hold_hours"].mean()), 1) if n else None, exits={k: int(reasons.get(k, 0)) for k in EXIT_KEYS})
        if n:
            notional = float(df["notional"].sum())
            out[sid].update(avg_net=round(float(df["net_pnl"].sum()) / n, 3), return_pct=round(100 * float(df["net_pnl"].sum()) / notional, 3) if notional else None)
    return out


def _verdict(n: int, open_n: int, net: float, ret) -> tuple[str, str]:
    if n == 0:
        return ("No closed trades yet" + (f" ({open_n} open)" if open_n else ""), "none")
    if n < MIN_TRADES:
        return (f"Too early to judge ({n} of {MIN_TRADES} trades)", "early")
    if net > 0:
        return ("Profitable so far", "good")
    return ("Losing so far", "bad")


def strategy_results(trades: list[dict], open_rows: list[dict], names: dict[int, str], backtest: dict[int, dict] | None = None) -> list[dict]:
    """One row per strategy (all of `names`, even with no trades), live results next to the backtest."""
    backtest = backtest if backtest is not None else {}
    norm = [n for n in (normalize(t) for t in trades) if n]
    open_by_name: dict[str, list[dict]] = {}
    for r in open_rows or []:
        open_by_name.setdefault(r.get("strategy"), []).append(r)
    rows = []
    for sid, name in sorted(names.items()):
        mine = [t for t in norm if t["sid"] == sid]
        known = [t for t in mine if t["net"] is not None]
        wins = sum(1 for t in known if t["net"] > 0)
        net = sum(t["net"] for t in known)
        gross = sum(t["gross"] for t in known if t["gross"] is not None)
        fees = sum(t["fees"] for t in known if t["fees"] is not None)
        funding = sum(t["funding"] for t in known)
        notional = sum(t["notional"] for t in known if t["notional"])
        holds = [t["hold"] for t in known if t["hold"] is not None]
        exits = {k: sum(1 for t in mine if t["reason"] == k) for k in EXIT_KEYS + ("other",)}
        opens = open_by_name.get(name, [])
        n = len(known)
        ret = round(100 * net / notional, 3) if notional else None
        text, kind = _verdict(n, len(opens), net, ret)
        rows.append(dict(
            sid=sid, name=name, trades=n, unknown=len(mine) - n, wins=wins, losses=n - wins,
            win_rate=round(100 * wins / n, 1) if n else None, gross=round(gross, 2), fees=round(fees, 2), funding=round(funding, 2), net=round(net, 2),
            avg_net=round(net / n, 3) if n else None, return_pct=ret, avg_hold=round(sum(holds) / len(holds), 1) if holds else None,
            best=round(max(t["net"] for t in known), 2) if known else None, worst=round(min(t["net"] for t in known), 2) if known else None,
            exits=exits, open=len(opens), open_pnl=round(sum(r.get("pnl_usd") or 0.0 for r in opens), 2) if opens else 0.0,
            verdict=text, verdict_kind=kind, backtest=backtest.get(sid)))
    return rows


def totals(rows: list[dict]) -> dict:
    n = sum(r["trades"] for r in rows)
    return dict(trades=n, wins=sum(r["wins"] for r in rows), net=round(sum(r["net"] for r in rows), 2), fees=round(sum(r["fees"] for r in rows), 2), funding=round(sum(r["funding"] for r in rows), 2),
                open=sum(r["open"] for r in rows), open_pnl=round(sum(r["open_pnl"] for r in rows), 2))


# ------------------------------------------------------------------ export
CSV_COLUMNS = ["strategy_id", "strategy", "closed_trades", "wins", "losses", "win_rate_pct", "gross_pnl_usd", "fees_usd", "funding_usd", "net_pnl_usd",
               "avg_net_per_trade_usd", "return_on_notional_pct", "avg_hold_hours", "best_trade_usd", "worst_trade_usd", "exits_stop_loss",
               "exits_signal", "exits_24h_limit", "open_trades", "open_pnl_usd", "verdict", "backtest_trades",
               "backtest_win_rate_pct", "backtest_net_pnl_usd", "backtest_return_on_notional_pct", "backtest_avg_hold_hours"]


def to_csv(rows: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for r in rows:
        b = r.get("backtest") or {}
        w.writerow([r["sid"], r["name"], r["trades"], r["wins"], r["losses"], r["win_rate"], r["gross"], r["fees"], r["funding"], r["net"], r["avg_net"],
                    r["return_pct"], r["avg_hold"], r["best"], r["worst"], r["exits"]["sl"], r["exits"]["signal"],
                    r["exits"]["time"], r["open"], r["open_pnl"], r["verdict"], b.get("trades"), b.get("win_rate"), b.get("net"),
                    b.get("return_pct"), b.get("avg_hold")])
    return buf.getvalue()


def to_text(rows: list[dict], source: str, generated: str) -> str:
    t = totals(rows)
    demo = source.lower().startswith("binance demo")          # anything else is the paper book: simulated, and it must say so
    title = "STRATEGY RESULTS (Binance DEMO account, virtual funds)" if demo else "STRATEGY RESULTS (SIMULATED paper book: no orders were sent to Binance)"
    out = [title, f"Source: {source}", f"Generated: {generated}", "",
           f"All strategies: {t['trades']} closed trades, net {t['net']:+.2f} USDT after fees and funding ({t['fees']:.2f} fees, {t['funding']:+.2f} funding); "
           f"{t['open']} open trades, open P&L {t['open_pnl']:+.2f} USDT.", ""]
    for r in rows:
        b = r.get("backtest") or {}
        out.append(f"{r['sid']:>2}. {r['name']}")
        out.append(f"    Live: {r['trades']} closed trades, win rate {'-' if r['win_rate'] is None else str(r['win_rate']) + '%'}, "
                   f"net {r['net']:+.2f} USDT (fees {r['fees']:.2f}, funding {r['funding']:+.2f}), avg {'-' if r['avg_net'] is None else format(r['avg_net'], '+.3f')} per trade, "
                   f"{r['open']} open. -> {r['verdict']}")
        ex = ", ".join(f"{EXIT_LABEL[k]} {r['exits'][k]}" for k in EXIT_KEYS if r["exits"][k])
        if ex:
            out.append(f"    Closed by: {ex}")
        if b.get("trades"):
            out.append(f"    Backtest (6 months, strict 4-24h rule): {b['trades']} trades, win rate {b['win_rate']}%, net {b['net']:+.2f} USDT "
                       f"on 1,000 capital, {b['return_pct']}% of traded notional per trade on average.")
        elif b:
            out.append("    Backtest: no trades.")
        out.append("")
    for sid, text in SKIPPED.items():
        out.append(f"{sid:>2}. {text}")
    out += ["", f"A strategy is only judged after {MIN_TRADES} closed trades. Before that the numbers are shown, not interpreted.",
            "The backtest still used a take-profit, which Version 2 does not have. Live and backtest also differ in sizing and costs; compare win rate and the per-trade % of notional rather than dollars.",
            "Manual test trades are excluded."]
    return "\n".join(out) + "\n"
