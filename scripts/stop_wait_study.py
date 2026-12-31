"""OFFLINE study: waiting after a stop-loss before the same trade is opened again. It reads the saved market data and writes a report.
It changes no rule, no setting and nothing the bot does. See src/stop_wait_study.py for the variants.

    python scripts/stop_wait_study.py [--days 180] [--capital 1000] [--out results_stop_wait_study]

No internet, no key. It writes into its own folder only.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import BACKTEST_DAYS, ROOT, UNIVERSE  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.stop_wait_study import SHORTS, SOON_HOURS, WAITS, lineup, run_study  # noqa: E402

DEFAULT_OUT = "results_stop_wait_study"
RULES = {False: "no 24-hour close (the demo server's setting)", True: "closed at 24 hours (the file's default)"}
COINS = ("BTC", "ETH", "XRP", "SOL", "ADA", "DOGE", "LINK")


def money(v) -> str:
    return f"{v:+,.0f}" if abs(v) >= 0.5 else "0"


def total(study, w) -> dict:
    return {k: sum(vs[w][k] for vs in study.values()) for k in ("net", "fees", "trades", "stops", "again", "again_net", "again_won")}


def verdict(v: float) -> str:
    return "profit" if v >= 0.5 else "loss" if v <= -0.5 else "zero"


def report(studies, names, start, end, capital, market) -> str:
    out = ["# Waiting after a stop-loss: an offline study", "",
           f"Period: {start.date()} to {end.date()}. {len(names)} strategies, each starting with {capital:,.0f} USDT, as the demo server runs them "
           f"(short selling on for strategies {' and '.join(str(s) for s in SHORTS)}). No take-profit. Stop-loss, fees, slip and the 4-hour minimum as in the backtest.", "",
           "**Nothing was changed by this study.** The bot still opens a trade again from the next hour after its stop-loss, while the signal is on.", "",
           "## 1. The market in this period", "", "| Coin | Start | End | Change |", "|---|---:|---:|---:|"]
    out += [f"| {c} | {a:,.4g} | {b:,.4g} | {100 * (b / a - 1):+.1f}% |" for c, (a, b) in market.items()]
    out += ["", "Almost every coin fell. A rule that makes a long-only strategy trade less looks good in such a period for that reason alone.", "",
            "## 2. The variants", "", "| | After a stop-loss |", "|---|---|"]
    out += [f"| **{w}** | {text} |" for w, text in WAITS.items()]
    for n, (limit, study) in enumerate(studies.items(), 3):
        t = {w: total(study, w) for w in WAITS}
        out += ["", f"## {n}. Results with {RULES[limit]}", "", "Net result in USDT.", "",
                "| Strategy | " + " | ".join(WAITS) + " |", "|---|" + "---:|" * len(WAITS)]
        out += [f"| {sid}. {names[sid]} | " + " | ".join(money(vs[w]["net"]) for w in WAITS) + " |" for sid, vs in study.items()]
        out += ["| **All together** | " + " | ".join(f"**{money(t[w]['net'])}**" for w in WAITS) + " |",
                "| Profit or loss | " + " | ".join(verdict(t[w]["net"]) for w in WAITS) + " |",
                "| Trades | " + " | ".join(str(t[w]["trades"]) for w in WAITS) + " |",
                "| Stop-losses | " + " | ".join(str(t[w]["stops"]) for w in WAITS) + " |",
                "| Fees | " + " | ".join(f"{t[w]['fees']:,.0f}" for w in WAITS) + " |", "",
                f"Trades that today's rule opened again within {SOON_HOURS:g} hours after a stop-loss (same coin, same direction):", "",
                "| Strategy | Such trades | Won | Their net result |", "|---|---:|---:|---:|"]
        out += [f"| {sid}. {names[sid]} | {vs['0']['again']} | {vs['0']['again_won']} | {money(vs['0']['again_net'])} |" for sid, vs in study.items()]
        out += [f"| **All together** | {t['0']['again']} | {t['0']['again_won']} | **{money(t['0']['again_net'])}** |"]
    out += ["", "## What this study cannot tell", "",
            "- It is one period of six months in a falling market. The figures do not move steadily with the length of the wait, which is what chance looks like.",
            "- Most of what a wait gains comes from the long-only strategies trading less while prices fell. That is not proof that waiting is a good rule.",
            "- Dual momentum, the one strategy with a clear profit, earns less with every wait that was tried: its trades right after a stop-loss were good ones here.",
            "- Choosing a different wait for each strategy from this table would fit the rule to this one period.",
            "- Each strategy is counted alone with its own money. Nothing Claude does is in here."]
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=BACKTEST_DAYS)
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--out", type=str, default=DEFAULT_OUT)
    args = ap.parse_args(argv)
    out = (ROOT / args.out).resolve()
    if out.parent != ROOT.resolve() or not out.name.startswith("results_") or out.name == "results":
        raise SystemExit(f"Refused: the study writes only to a folder of its own named results_... inside {ROOT}.")
    d = load_all(UNIVERSE)
    if "BTC" not in d.candles.get("1d", {}) or "BTC" not in d.candles.get("1h", {}):
        print("No market data found in data/. Run: python scripts/download_data.py")
        return 2
    end = min(df.index[-1] for df in d.candles["1d"].values())
    start = end - pd.Timedelta(days=args.days)
    studies = {limit: run_study(d, start, args.capital, time_limit=limit) for limit in RULES}
    names = {st.id: st.name.replace(" (cross-sectional momentum)", "") for st in lineup()}
    market = {c: (float(d.candles["1d"][c]["close"].loc[start:end].iloc[0]), float(d.candles["1d"][c]["close"].loc[start:end].iloc[-1])) for c in COINS}
    out.mkdir(parents=True, exist_ok=True)
    rows = [dict(time_limit=limit, n=sid, strategy=names[sid], wait=w, **{k: round(x, 2) for k, x in f.items()})
            for limit, study in studies.items() for sid, vs in study.items() for w, f in vs.items()]
    pd.DataFrame(rows).to_csv(out / "summary.csv", index=False)
    text = report(studies, names, start, end, args.capital, market)
    (out / "REPORT.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"Saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
