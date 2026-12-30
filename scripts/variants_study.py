"""OFFLINE study: the same strategies with short selling, and on the seven armed coins. It reads the saved market data and writes a
report. It changes no rule, no setting and nothing the bot does. See src/variants_study.py for what each variant is.

    python scripts/variants_study.py [--days 180] [--capital 1000] [--out results_variants_study]

No internet, no key. It writes into its own folder only.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, ROOT, UNIVERSE  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.variants_study import ARMED, VARIANTS, run_study  # noqa: E402

DEFAULT_OUT = "results_variants_study"
RULES = {False: "no 24-hour close (what the owner chose for the demo account)", True: "closed at 24 hours (the file's default)"}


def money(v) -> str:
    return f"{v:+,.0f}" if abs(v) >= 0.5 else "0"


def total(study, v) -> dict:
    """All strategies together under variant v. A strategy that has no such variant counts as it is today."""
    rows = [vs.get(v, vs["T"]) for vs in study.values()]
    return {k: sum(r[k] for r in rows) for k in ("net", "fees", "trades", "net_long", "net_short", "shorts")}


def report(studies, names, start, end, capital, market) -> str:
    out = ["# Short selling and seven coins: an offline study", "",
           f"Period: {start.date()} to {end.date()}. {len(names)} strategies, each starting with {capital:,.0f} USDT. No take-profit (the bot has none). "
           "Stop-loss, fees, slip and the 4-hour minimum as in the backtest.", "",
           "**Nothing was changed by this study.** The bot still runs every strategy as before.", "",
           "## 1. The market in this period", "",
           "| Coin | Start | End | Change |", "|---|---:|---:|---:|"]
    out += [f"| {c} | {a:,.4g} | {b:,.4g} | {100 * (b / a - 1):+.1f}% |" for c, (a, b) in market.items()]
    out += ["", "Almost every coin fell. In a falling market any short sale looks good and any purchase looks bad, whatever the rule behind it. "
            "Read every figure below with that in mind.", "", "## 2. The variants", "", "| | Variant |", "|---|---|"]
    out += [f"| **{v}** | {text} |" for v, text in VARIANTS.items()]
    out += ["", f"Seven coins: {', '.join(ARMED)}. The short rule of each strategy is the mirror image of its buy rule (src/strategies/variants.py)."]
    for n, (limit, study) in enumerate(studies.items(), 3):
        out += ["", f"## {n}. Results with {RULES[limit]}", "",
                "| Strategy | " + " | ".join(f"{v}: net" for v in VARIANTS) + " | Short trades (S) | Earned by shorts (S) | Trades T / S / C / CS |", "|---|" + "---:|" * (len(VARIANTS) + 3)]
        for sid, vs in study.items():
            cell = lambda v, k="net": money(vs[v][k]) if v in vs else "n/a"      # noqa: E731
            out.append(f"| {sid}. {names[sid]} | " + " | ".join(cell(v) for v in VARIANTS) + f" | {vs['S']['shorts'] if 'S' in vs else 'n/a'} | {cell('S', 'net_short')} | "
                       + " / ".join(str(vs[v]["trades"]) if v in vs else "-" for v in VARIANTS) + " |")
        t = {v: total(study, v) for v in VARIANTS}
        out.append("| **All together** | " + " | ".join(f"**{money(t[v]['net'])}**" for v in VARIANTS) + f" | {t['S']['shorts']} | {money(t['S']['net_short'])} | "
                   + " / ".join(str(t[v]["trades"]) for v in VARIANTS) + " |")
        out += ["", '"All together" counts a strategy that has no such variant as it is today.']
    out += ["", "## What this study cannot tell", "",
            "- It is one period of six months in a falling market. In a rising market the short side would lose and the long side would gain.",
            "- Several figures rest on very few trades (the Fear & Greed short side is one trade). One trade proves nothing.",
            "- The mirror rules are the simplest possible ones. Nobody tuned them, and nobody checked them in another period.",
            "- Each strategy is counted alone with its own money. The bot's shared exposure cap and Binance's smallest order are not simulated.",
            f"- Smallest order: with 200 USDT per strategy, seven coins means about {200 / len(ARMED):.0f} USDT a trade. BTC's smallest order on the demo account was 50 USDT, "
            "so BTC would be left out unless the money per strategy is raised.",
            "- Nothing Claude does is in here."]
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
    names = {st.id: st.name.replace(" (cross-sectional momentum)", "") for st in strategies.get()}
    market = {c: (float(d.candles["1d"][c]["close"].loc[start:end].iloc[0]), float(d.candles["1d"][c]["close"].loc[start:end].iloc[-1])) for c in ARMED}
    out.mkdir(parents=True, exist_ok=True)
    rows = [dict(time_limit=limit, n=sid, strategy=names[sid], variant=v, **{k: round(x, 2) for k, x in f.items()})
            for limit, study in studies.items() for sid, vs in study.items() for v, f in vs.items()]
    pd.DataFrame(rows).to_csv(out / "summary.csv", index=False)
    text = report(studies, names, start, end, args.capital, market)
    (out / "REPORT.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"Saved to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
