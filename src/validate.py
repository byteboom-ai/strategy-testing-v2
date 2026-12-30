"""Offline checks of the downloaded data (nothing here touches the network).

    python scripts/validate_data.py            # checks data/ for a 180-day (6-month) backtest

Levels: FAIL = a strategy cannot be backtested correctly, WARN = look at it, INFO = for the record.
"""
from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from .config import BACKTEST_DAYS, DATA_DIR, TIMEFRAMES, UNIVERSE
from .data_loader import MarketData, load_all

WARMUP_DAYS_1D = 200 + 5          # longest daily look-back (200-day moving average) + margin
FUNDING_AVG_DAYS = 7
FUNDING_STEP_HOURS = 8
PERP_ONLY_1H = tuple(UNIVERSE)
SPOT_BASES = ("BTC", "ETH")

# data each strategy needs, as (kind, bases): used for the readiness table
NEEDS = {
    1: [("perp", ("BTC", "ETH"))], 2: [("perp", ("BTC",))], 3: [("perp", ("BTC",))],
    4: [("perp", SPOT_BASES), ("spot", SPOT_BASES), ("funding", SPOT_BASES)],
    6: [("perp", ("BTC", "ETH"))],                    # (5, News trading, was archived: src/strategies/archive/)
    7: [("perp", ("BTC",)), ("mvrv", ())], 8: [("perp", ("BTC",)), ("fng", ())],
    9: [("perp", tuple(UNIVERSE))], 10: [("perp", ("BTC", "ETH"))],
}
NAMES = {1: "Trend following", 2: "Mean reversion", 3: "Volatility targeting", 4: "Funding carry",
         6: "Dual momentum", 7: "On-chain value (MVRV)", 8: "Fear & Greed", 9: "Top-3 coins", 10: "Pairs trading"}


# the engine charges funding on every perpetual trade, so every strategy also needs funding for the coins it trades
NEEDS = {k: v + [("funding", b) for kind, b in v if kind == "perp" and ("funding", b) not in v] for k, v in NEEDS.items()}

SKIPPED: dict = {}         # in the set but switched off, with the reason: none today


@dataclass
class Issue:
    level: str          # FAIL / WARN / INFO
    dataset: str
    message: str


def _fmt(ts) -> str:
    return f"{ts:%Y-%m-%d %H:%M}"


def check_candles(df: pd.DataFrame, tf: str, label: str, need_from: pd.Timestamp, need_to: pd.Timestamp) -> list[Issue]:
    out: list[Issue] = []
    step = pd.Timedelta(hours=TIMEFRAMES[tf])
    if df is None or len(df) == 0:
        return [Issue("FAIL", label, "no data")]
    idx = df.index
    if idx.duplicated().any():
        out.append(Issue("FAIL", label, f"{int(idx.duplicated().sum())} duplicate timestamps"))
    if not idx.is_monotonic_increasing:
        out.append(Issue("FAIL", label, "timestamps not sorted"))
    base = idx[0].normalize()
    off = (idx - base) % step
    if (off != pd.Timedelta(0)).any():
        out.append(Issue("FAIL", label, f"{int((off != pd.Timedelta(0)).sum())} candles not aligned to a {tf} boundary (UTC)"))
    if idx[0] > need_from:
        out.append(Issue("FAIL", label, f"starts {_fmt(idx[0])}, needs {_fmt(need_from)}"))
    if idx[-1] + step < need_to:
        out.append(Issue("FAIL", label, f"ends {_fmt(idx[-1] + step)}, needs {_fmt(need_to)}"))
    window = df[(idx >= need_from) & (idx <= need_to)]
    if len(window):
        full = pd.date_range(window.index[0], window.index[-1], freq=step)
        miss = full.difference(window.index)
        if len(miss):
            share = len(miss) / len(full)
            runs = (pd.Series(miss).diff() != step).cumsum().value_counts()
            out.append(Issue("FAIL" if share > 0.005 else "WARN", label,
                             f"{len(miss)} missing candles in the test window ({share:.2%}), longest gap {int(runs.max())} candle(s), "
                             f"first at {_fmt(miss[0])}"))
    bad = ((df["high"] < df[["open", "close"]].max(axis=1) - 1e-9) | (df["low"] > df[["open", "close"]].min(axis=1) + 1e-9)
           | (df[["open", "high", "low", "close"]] <= 0).any(axis=1) | df[["open", "high", "low", "close"]].isna().any(axis=1))
    if bad.any():
        out.append(Issue("FAIL", label, f"{int(bad.sum())} candles with impossible OHLC values or NaN"))
    jump = df["close"].pct_change().abs()
    if (jump > 0.5).any():
        out.append(Issue("WARN", label, f"{int((jump > 0.5).sum())} close-to-close moves above 50% (bad tick?)"))
    if (df["volume"] == 0).mean() > 0.01:
        out.append(Issue("WARN", label, f"{(df['volume'] == 0).mean():.1%} of candles have zero volume"))
    return out


def check_cross_timeframe(d: MarketData, base: str, need_from: pd.Timestamp) -> list[Issue]:
    """The 1d and 4h candles must agree with the 1h candles they are made of (same clock, same prices)."""
    out: list[Issue] = []
    h = d.candles.get("1h", {}).get(base)
    if h is None:
        return out
    for tf, rule in (("4h", "4h"), ("1d", "1D")):
        c = d.candles.get(tf, {}).get(base)
        if c is None:
            continue
        agg = h[h.index >= need_from].resample(rule).agg({"open": "first", "close": "last", "high": "max", "low": "min"})
        both = agg.join(c, how="inner", lsuffix="_h")
        both = both[both.index < h.index[-1].floor(rule)]  # skip the unfinished last bucket
        if len(both) < 5:
            out.append(Issue("WARN", f"{base} {tf}", "too little overlap with 1h candles to compare"))
            continue
        o_err = ((both["open_h"] / both["open"] - 1).abs() > 0.002).mean()
        c_err = ((both["close_h"] / both["close"] - 1).abs() > 0.002).mean()
        if o_err > 0.02 or c_err > 0.02:
            out.append(Issue("FAIL", f"{base} {tf}", f"disagrees with 1h candles: open off in {o_err:.1%}, close off in {c_err:.1%} of candles"))
    return out


def check_spot_vs_perp(d: MarketData, base: str) -> list[Issue]:
    sp, pp = d.spot.get("1h", {}).get(base), d.candles.get("1h", {}).get(base)
    if sp is None or pp is None:
        return []
    j = sp[["close"]].join(pp[["close"]], how="inner", lsuffix="_spot")
    if len(j) < 100:
        return [Issue("FAIL", f"{base} spot/perp", "spot and perp 1h candles barely overlap")]
    basis = (j["close"] / j["close_spot"] - 1)
    out = [Issue("INFO", f"{base} spot/perp", f"basis (perp/spot - 1): median {basis.median():.3%}, 99th pct of |basis| {basis.abs().quantile(.99):.3%}, "
                                              f"{len(j)} common hours")]
    if basis.abs().median() > 0.01:
        out.append(Issue("FAIL", f"{base} spot/perp", "median basis above 1%: the two series are probably different instruments or misaligned"))
    return out


def check_funding(s: pd.Series | None, base: str, need_from: pd.Timestamp, need_to: pd.Timestamp) -> list[Issue]:
    label = f"funding {base}"
    if s is None or len(s) == 0:
        return [Issue("FAIL", label, "no data")]
    out: list[Issue] = []
    if s.index.duplicated().any():
        out.append(Issue("FAIL", label, f"{int(s.index.duplicated().sum())} duplicate settlements"))
    need_start = need_from - pd.Timedelta(days=FUNDING_AVG_DAYS)
    days = (s.index[-1] - s.index[0]).days
    steps = s.index.to_series().diff().dropna()
    common = steps.mode().iloc[0] if len(steps) else pd.Timedelta(hours=FUNDING_STEP_HOURS)
    out.append(Issue("INFO", label, f"{len(s)} settlements, {_fmt(s.index[0])} -> {_fmt(s.index[-1])} ({days} days), usual spacing {common}, "
                                    f"hours of day {sorted(set(s.index.hour))}"))
    if s.index[0] > need_start:
        out.append(Issue("FAIL", label, f"covers only {days} days (from {_fmt(s.index[0])}); a backtest starting {_fmt(need_from)} "
                                        f"needs funding from {_fmt(need_start)}. Funding Carry cannot be tested over the full window."))
    if s.index[-1] < need_to - pd.Timedelta(hours=FUNDING_STEP_HOURS * 2):
        out.append(Issue("FAIL", label, f"ends {_fmt(s.index[-1])}, needs {_fmt(need_to)}"))
    if (s.index != s.index.round("min")).any() or (s.index.minute != 0).any():
        out.append(Issue("FAIL", label, "settlement timestamps are not on the hour (not normalised: the engine would mis-assign them)"))
    if (steps != common).any():
        big = steps[steps > common * 1.5]
        out.append(Issue("FAIL" if len(big) else "INFO", label,
                         f"{int((steps != common).sum())} irregular spacings, {len(big)} gaps longer than 1.5x usual"
                         + (f" (first before {_fmt(big.index[0])})" if len(big) else "")))
    if s.abs().max() > 0.02:
        out.append(Issue("WARN", label, f"a funding rate of {s.abs().max():.2%} in one settlement, check the units"))
    return out


def check_daily_series(s: pd.Series | None, label: str, need_from: pd.Timestamp, need_to: pd.Timestamp, lag_note: str = "") -> list[Issue]:
    if s is None or len(s) == 0:
        return [Issue("FAIL", label, "no data" + lag_note)]
    out: list[Issue] = []
    if s.index.duplicated().any():
        out.append(Issue("FAIL", label, "duplicate dates"))
    if s.index[0] > need_from:
        out.append(Issue("FAIL", label, f"starts {s.index[0]:%Y-%m-%d}, needs {need_from:%Y-%m-%d}"))
    if s.index[-1] < need_to - pd.Timedelta(days=2):
        out.append(Issue("FAIL", label, f"ends {s.index[-1]:%Y-%m-%d}, needs {need_to:%Y-%m-%d}"))
    w = s[(s.index >= need_from) & (s.index <= need_to)]
    miss = pd.date_range(w.index[0], w.index[-1], freq="1D").difference(w.index) if len(w) else []
    if len(miss):
        out.append(Issue("WARN", label, f"{len(miss)} missing days in the test window (forward-filled by the strategy), first {miss[0]:%Y-%m-%d}"))
    if s.isna().any():
        out.append(Issue("FAIL", label, "NaN values"))
    return out


def validate(d: MarketData, days: int = BACKTEST_DAYS, bases_1h=PERP_ONLY_1H) -> tuple[list[Issue], pd.DataFrame]:
    """Returns (issues, per-strategy readiness table). The test window is the last `days` days of the daily candles."""
    issues: list[Issue] = []
    btc1d = d.candles.get("1d", {}).get("BTC")
    if btc1d is None or len(btc1d) == 0:
        return [Issue("FAIL", "candles BTC 1d", "no data, run download_data.py")], pd.DataFrame()
    end = btc1d.index[-1]                                  # runner uses the last daily candle's open as window end
    start = end - pd.Timedelta(days=days)
    need_to = end + pd.Timedelta(days=1)                   # that last day must be fully covered
    warm_from = start - pd.Timedelta(days=WARMUP_DAYS_1D)

    failed: dict[str, list[str]] = {}

    def note(kind: str, base: str, iss: list[Issue]) -> None:
        issues.extend(iss)
        if any(i.level == "FAIL" for i in iss):
            failed.setdefault(kind, []).append(base)

    for b in UNIVERSE:
        note("perp", b, check_candles(d.candles.get("1d", {}).get(b), "1d", f"{b} perp 1d", warm_from, need_to))
        note("perp", b, check_candles(d.candles.get("4h", {}).get(b), "4h", f"{b} perp 4h", warm_from, need_to))
        note("perp", b, check_candles(d.candles.get("1h", {}).get(b), "1h", f"{b} perp 1h", start, need_to))
        note("perp", b, check_cross_timeframe(d, b, start))
    for b in SPOT_BASES:
        note("spot", b, check_candles(d.spot.get("1h", {}).get(b), "1h", f"{b} spot 1h", start, need_to))
        note("spot", b, check_spot_vs_perp(d, b))
    for b in UNIVERSE:
        note("funding", b, check_funding(d.funding.get(b), b, start, need_to))
    note("mvrv", "", check_daily_series(d.mvrv, "MVRV", warm_from, end, " (strategy 7)"))
    note("fng", "", check_daily_series(d.fng, "Fear & Greed", warm_from, end, " (strategy 8)"))
    rows = []
    for sid, needs in NEEDS.items():
        if sid in SKIPPED:
            rows.append(dict(n=sid, strategy=NAMES[sid], status="SKIPPED", problems=SKIPPED[sid]))
            continue
        bad = []
        for kind, bases in needs:
            f = failed.get(kind, [])
            hit = [b for b in f if (not bases or b in bases or b == "")]
            if hit:
                bad.append(f"{kind}{'/' + ','.join(h for h in hit if h) if any(hit) else ''}")
        rows.append(dict(n=sid, strategy=NAMES[sid], status="BLOCKED" if bad else "READY", problems="; ".join(bad)))
    return issues, pd.DataFrame(rows)


def run(days: int = BACKTEST_DAYS) -> int:
    d = load_all(UNIVERSE)
    issues, table = validate(d, days)
    order = {"FAIL": 0, "WARN": 1, "INFO": 2}
    for lv in ("FAIL", "WARN", "INFO"):
        for i in (x for x in issues if x.level == lv):
            print(f"[{i.level}] {i.dataset}: {i.message}")
    print()
    if len(table):
        print(table.to_string(index=False))
    src = DATA_DIR / "SOURCE.txt"
    print("\nData source:", src.read_text().splitlines()[0] if src.exists() else "not recorded (synthetic or unknown)")
    fails = sum(i.level == "FAIL" for i in issues)
    print(f"\n{fails} FAIL, {sum(i.level == 'WARN' for i in issues)} WARN. "
          + ("Data is ready for the backtest." if fails == 0 else "Fix or accept the FAIL items before trusting a backtest."))
    return 1 if fails else 0
