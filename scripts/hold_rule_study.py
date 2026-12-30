"""OFFLINE study of the 24-hour holding rule. It reads the saved market data and writes a report. It changes no rule and no setting.

    python scripts/hold_rule_study.py [--days 180] [--out results_hold_study]

Compares, over the same six months and the same strategies as the saved backtest:
  A   today's rule (closed at 24 hours)            B   no 24-hour close (signal exit or stop-loss)
  C1  extension past 24 hours, breakeven only      C2  extension past 24 hours, breakeven and at least 2% profit
each with and without take-profit. See src/hold_study.py for what C1 / C2 stand for (a fixed rule, not the AI).

It needs no internet and no key, never touches data/ or results/ (it refuses to write there), and has nothing to do with the bot.
The 24-hour rule is the manager's. This script only produces numbers for that decision.
"""
import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import strategies  # noqa: E402
from src.config import BACKTEST_DAYS, DATA_DIR, RESULTS_DIR, ROOT, UNIVERSE, ExecConfig  # noqa: E402
from src.data_loader import load_all  # noqa: E402
from src.hold_study import CARRY, TAKE_PROFIT, VARIANTS, compare_saved, run_study  # noqa: E402

DEFAULT_OUT = "results_hold_study"
KEEP_OUT = ("data", "results", "state", "state_v2", "exports", "src", "scripts", "tests", "config", "docs")


def out_folder(name: str) -> Path:
    """Where the study writes. Never the market data, the saved results, the bot's records or the code."""
    p = (ROOT / name).resolve()
    for other in [DATA_DIR, RESULTS_DIR] + [ROOT / k for k in KEEP_OUT]:
        o = Path(other).resolve()
        if p == o or o in p.parents:
            raise SystemExit(f"Refused: {p} is (inside) {o}. The study writes to its own folder only, for example {DEFAULT_OUT}.")
    if p == ROOT.resolve() or ROOT.resolve() not in p.parents:
        raise SystemExit(f"Refused: {p} is not a folder of its own inside {ROOT}.")
    return p


def money(v) -> str:
    return f"{v:+,.0f}" if abs(v) >= 0.5 else "0"


def table(study, mode) -> list[str]:
    rows = ["| Rule | Net result (USDT) | Fees (USDT) | Result before fees | Trades | Average hold | Longest hold | Biggest fall, all together | "
            "Biggest fall, worst strategy | Winning trades | Held past 24h |", "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for v in VARIANTS:
        f = study[(mode, v)]["figures"]
        rows.append(f"| **{v}** | {money(f['net'])} | {f['fees']:,.0f} | {money(f['net'] + f['fees'])} | {f['trades']:,} | {f['avg_hold_h']:.1f} h | "
                    f"{f['max_hold_h']:,.0f} h | {f['max_dd_pct']:.1f}% | {f['worst_strategy_dd_pct']:.0f}% | {f['win_rate']:.0f}% | {f['past_limit']:,} |")
    return rows


def by_strategy(study, mode, strats) -> list[str]:
    rows = ["| Strategy | " + " | ".join(f"{v}: net" for v in VARIANTS) + " | " + " | ".join(f"{v}: trades" for v in VARIANTS) + " |",
            "|---|" + "---:|" * (2 * len(VARIANTS))]
    for st in strats:
        per = [study[(mode, v)]["figures"]["by_strategy"][st.id] for v in VARIANTS]
        rows.append(f"| {st.id}. {st.name} | " + " | ".join(money(p["net"]) for p in per) + " | " + " | ".join(f"{p['trades']:,}" for p in per) + " |")
    return rows


def versus(study, mode, v) -> str:
    a, f = study[(mode, "A")]["figures"], study[(mode, v)]["figures"]
    better = "better" if f["net"] > a["net"] else "worse"
    return (f"**{v}** against A: net result {money(f['net'] - a['net'])} USDT ({better}), fees {money(f['fees'] - a['fees'])} USDT, "
            f"{f['trades'] - a['trades']:+,} trades, average hold {f['avg_hold_h']:.1f} h instead of {a['avg_hold_h']:.1f} h, "
            f"biggest fall {f['max_dd_pct']:.1f}% instead of {a['max_dd_pct']:.1f}%.")


def report(study, strats, start, end, capital, diffs, saved_found) -> str:
    cfg = ExecConfig()
    a_tp, n = study[("with_tp", "A")]["figures"], len(strats)
    c1, c2 = study[("no_tp", "C1")]["figures"], study[("no_tp", "C2")]["figures"]
    a, b = study[("no_tp", "A")]["figures"], study[("no_tp", "B")]["figures"]
    total = n * capital
    share = lambda f: abs(f["net"] - a["net"]) / total      # noqa: E731
    out = [
        "# Holding-rule study (offline)", "",
        f"Period: {start.date()} to {end.date()}. {n} strategies, each starting with {capital:,.0f} USDT ({n * capital:,.0f} USDT together). "
        f"Costs as in the backtest: fee {cfg.fee_rate:.2%} and slip {cfg.slippage:.2%} per side. Stop-loss {cfg.sl_atr} x ATR and the "
        f"{cfg.min_hold_hours:.0f}-hour minimum are the same in every row.", "",
        "**Nothing was changed by this study.** The 24-hour rule is still in force in the backtest and in the bot. The rule belongs to the manager: "
        "these numbers are for that decision, they are not the decision.", "",
        "## 1. Check first: does the study reproduce the saved backtest?", "",
        f"Rule A with take-profit is the saved backtest. Here it gives {money(a_tp['net'])} USDT, {a_tp['fees']:,.0f} USDT fees and {a_tp['trades']:,} trades.",
        ("The saved results (`results/summary.csv`) were not found, so this could not be compared." if not saved_found else
         "That is **the same** as the saved results (`results/summary.csv`), strategy by strategy." if not diffs else
         "That is **NOT the same** as the saved results. Do not use the tables below until this is explained:"),
        *[f"- {x}" for x in diffs], "",
        "## 2. The four rules", "",
        "| | Rule |", "|---|---|", *[f"| **{k}** | {v} |" for k, v in VARIANTS.items()], "",
        "C1 and C2 stand in for an extension managed by the AI. No AI ran here. A fixed rule plays its part: the trade is kept only while the "
        "strategy's own signal still points the same way, 4 hours at a time, 72 hours at most. In C1 the stop-loss is moved to breakeven with costs "
        "when the extension starts. In C2 the trade must also be at least 2% in profit, and it is closed as soon as it falls below 2%.", "",
        "## 3. Results without take-profit (how the bot trades)", "", *table(study, "no_tp"), "",
        "## 4. Results with the take-profit of the saved backtest (3 x ATR)", "", *table(study, "with_tp"), "",
        "\"Biggest fall\" is the largest drop from a high point to a later low point, in percent. \"All together\" adds the strategies up; "
        "\"worst strategy\" is the single strategy that fell the most.", "",
        "## 5. Net result by strategy, without take-profit (USDT)", "", *by_strategy(study, "no_tp", strats), "",
        "Trades still open when the data ends are counted in the net result, not in the number of trades.", "",
        "## 6. What the numbers say (without take-profit)", "",
        *[f"- {versus(study, 'no_tp', v)}" for v in ("B", "C1", "C2")],
        f"- Every rule loses money in this period. The best one, by net result, is {max(VARIANTS, key=lambda v: study[('no_tp', v)]['figures']['net'])}.",
        f"- Most of the gap between A and B is fees: B pays {a['fees'] - b['fees']:,.0f} USDT less in fees, and its net result is "
        f"{money(b['net'] - a['net'])} USDT better. Before fees the two are {money(a['net'] + a['fees'])} and {money(b['net'] + b['fees'])} USDT.",
        "- Why A has so many trades: at 24 hours the trade is closed and, when the signal is still on, opened again on the next candle. "
        "Every such round costs two fees and two slips for a position the strategy wanted to keep anyway.",
        f"- The price of B: no time limit at all. Its longest trade stayed open {b['max_hold_h'] / 24:,.0f} days, and its result rests on "
        f"{b['trades']:,} trades instead of {a['trades']:,}, so luck weighs more.",
        f"- C1 and C2 differ from A by {share(c1):.1%} and {share(c2):.1%} of the {total:,.0f} USDT. That is small; in another period it could "
        "point the other way.",
        f"- Before fees, C1 ({money(c1['net'] + c1['fees'])}) and C2 ({money(c2['net'] + c2['fees'])}) are not better than A "
        f"({money(a['net'] + a['fees'])}). Where they end up ahead of A, it comes from paying fewer fees, not from better exits."
        if max(c1['net'] + c1['fees'], c2['net'] + c2['fees']) <= a['net'] + a['fees'] else
        f"- Before fees: A {money(a['net'] + a['fees'])}, C1 {money(c1['net'] + c1['fees'])}, C2 {money(c2['net'] + c2['fees'])} USDT.",
        f"- Trades that stayed past 24 hours: {c1['past_limit']:,} in C1 and {c2['past_limit']:,} in C2. In C1 a trade that falls back to its "
        f"breakeven stop ends at about zero and is not counted as a winning trade; that is why C1 shows {c1['win_rate']:.0f}% winning trades "
        f"against {a['win_rate']:.0f}% in A. It gives back profit that A would have taken at 24 hours, in exchange for letting other trades run.", "",
        "## 7. Breakeven or 2%: two different rules, not yet decided", "",
        "The original requirement was: a trade may stay past 24 hours only when it is protected at **breakeven** (its stop-loss sits where the "
        "trade ends at about zero). That is C1. The bot's settings today also ask for at least **2% profit** (`config/v2.toml`, "
        "`[hold] min_profit = 0.02`), which is C2. These are not the same rule: C2 lets far fewer trades stay. Which one applies is the manager's "
        "choice, and this study does not make it.", "",
        f"- C1 (breakeven only): {c1['past_limit']:,} trades stayed past 24 hours; net result {money(c1['net'])} USDT.",
        f"- C2 (breakeven and 2%): {c2['past_limit']:,} trades stayed past 24 hours; net result {money(c2['net'])} USDT.", "",
        "## 8. What this study cannot tell", "",
        "- It is one period of six months. A different market gives different numbers; a rule that looks better here is not proven better.",
        "- C1 and C2 use a fixed stand-in rule, not Claude. They show what the limits around the AI allow, not the quality of its decisions.",
        "- Nothing the AI might do before 24 hours (move a stop, close early) is in here.",
        "- Prices are 1-hour candles. Inside one candle the stop-loss is assumed to come first; real fills can differ.",
        "- Funding carry (strategy 4) is left out: it has its own rule and made no trade in this period. News trading (5) is archived.",
        "- Each strategy is counted alone with its own 1,000 USDT. Limits that the bot applies across strategies are not simulated.", "",
        "## 9. Whose decision", "",
        "The 24-hour close is a manager-owned rule (`src/config.py`, `max_hold_hours = 24`). Changing it, or allowing extensions in live trading, "
        "needs the manager's approval. Until then nothing changes: this study writes only into its own folder.", "",
    ]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=BACKTEST_DAYS)
    ap.add_argument("--capital", type=float, default=1000.0)
    ap.add_argument("--out", type=str, default=DEFAULT_OUT)
    args = ap.parse_args(argv)
    out = out_folder(args.out)
    d = load_all(UNIVERSE)
    if "BTC" not in d.candles.get("1d", {}) or "BTC" not in d.candles.get("1h", {}):
        print("No market data found in data/. Run: python scripts/download_data.py")
        return 2
    end = min(df.index[-1] for df in d.candles["1d"].values())
    start = end - pd.Timedelta(days=args.days)
    strats = [st for st in strategies.get(None) if st.id != CARRY]
    print(f"Holding-rule study: {start.date()} -> {end.date()}, {len(strats)} strategies, {len(VARIANTS) * len(TAKE_PROFIT)} runs each. Nothing is changed.")
    study = run_study(strats, d, start, args.capital)
    saved = RESULTS_DIR / "summary.csv"
    same_setup = args.days == BACKTEST_DAYS and args.capital == 1000.0
    diffs = compare_saved(study[("with_tp", "A")]["figures"], pd.read_csv(saved), args.capital) if saved.exists() and same_setup else []
    out.mkdir(parents=True, exist_ok=True)
    rows, per = [], []
    for (mode, v), x in study.items():
        f = x["figures"]
        rows.append(dict(take_profit=mode, rule=v, what=VARIANTS[v], net=round(f["net"], 2), gross=round(f["gross"], 2), fees=round(f["fees"], 2),
                         funding=round(f["funding"], 2), trades=f["trades"], incomplete=f["incomplete"], win_rate=round(f["win_rate"], 1),
                         avg_hold_h=round(f["avg_hold_h"], 2), max_hold_h=round(f["max_hold_h"], 1), max_dd_pct=round(f["max_dd_pct"], 2),
                         worst_strategy_dd_pct=round(f["worst_strategy_dd_pct"], 1), held_past_24h=f["past_limit"], exits=f["exits"]))
        per += [dict(take_profit=mode, rule=v, n=sid, **{k: round(val, 2) for k, val in p.items()}) for sid, p in f["by_strategy"].items()]
        pd.concat([r.trades.assign(n=sid) for sid, r in x["results"].items()], ignore_index=True).to_csv(out / f"trades_{mode}_{v}.csv", index=False)
    pd.DataFrame(rows).to_csv(out / "summary.csv", index=False)
    pd.DataFrame(per).to_csv(out / "by_strategy.csv", index=False)
    text = report(study, strats, start, end, args.capital, diffs, saved.exists() and same_setup)
    (out / "REPORT.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"Saved to {out}")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
