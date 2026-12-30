"""The offline holding-rule study: research only. These tests prove two things.

1. Nothing changed for the real strategy: the 24-hour rule is still the rule, the engine behaves exactly as before unless the study's
   own switch is passed, and no strategy, no result script and nothing in the bot passes that switch.
2. The study's rules do what its report says: breakeven, the 2% floor, 4 hours at a time, 72 hours at most, and a stop that never loosens.
"""
import importlib.util
import os
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

from src import hold_study as hs
from src import strategies
from src.config import UNIVERSE, ExecConfig
from src.data_loader import load_all
from src.engine import run_engine
from tests.test_holding_rule import START, cfg, hourly, run, signals

ROOT = Path(__file__).resolve().parents[1]
COSTS = dict(fee_rate=0.0005, slippage=0.0002)


def rising(n, start=100.0, per_hour=0.25, then=None):
    """1h candles that rise by `per_hour` each hour; `then` = {hour: (open, high, low, close)} overrides."""
    rows = {k: (start + per_hour * k, start + per_hour * (k + 1), start + per_hour * k, start + per_hour * (k + 1)) for k in range(n)}
    rows.update(then or {})
    return hourly(n, overrides=rows)


def always_long(n):
    return signals(n, 1, [1] * n)


# ====================================================================== nothing changed for the real strategy
def test_the_managers_rule_is_still_4_to_24_hours_with_the_saved_stops():
    c = ExecConfig()
    assert (c.min_hold_hours, c.max_hold_hours, c.sl_atr, c.tp_atr, c.reenter_after_time) == (4.0, 24.0, 1.5, 3.0, True)


def test_without_the_studys_switch_the_engine_closes_at_24_hours_exactly_as_before():
    df = rising(40)
    plain = run(df, always_long(40), cfg(), 1.0)
    asked = []
    refused = run(df, always_long(40), cfg(), 1.0, at_limit=lambda t: asked.append(t) or None)       # a rule that never grants anything
    first = plain.trades.iloc[0]
    assert first.reason == "time" and first.hold_hours == pytest.approx(24.0) and first.exit_bar == START + pd.Timedelta(hours=24)
    pd.testing.assert_frame_equal(plain.trades, refused.trades)
    pd.testing.assert_series_equal(plain.equity, refused.equity)
    assert len(asked) == 1 and asked[0]["held"] == pytest.approx(24.0) and asked[0]["dir"] == 1 and asked[0]["signal"] == 1


def test_only_the_study_uses_the_switch():
    users = []
    for folder in ("src", "scripts"):
        for p in (ROOT / folder).rglob("*.py"):
            if "at_limit" in p.read_text(encoding="utf-8"):
                users.append(p.relative_to(ROOT).as_posix())
    assert sorted(users) == ["src/engine.py", "src/hold_study.py"]                                    # the engine offers it, the study uses it, nobody else
    for p in (ROOT / "src" / "live").rglob("*.py"):
        assert "hold_study" not in p.read_text(encoding="utf-8"), p.name                              # the bot does not know the study exists


def test_the_studys_numbers_are_the_ones_in_the_shipped_settings():
    conf = tomllib.loads((ROOT / "config" / "v2.toml").read_text(encoding="utf-8"))
    assert (hs.PERIOD_HOURS, hs.ABSOLUTE_MAX_HOURS, hs.MIN_PROFIT) == (conf["hold"]["period_hours"], conf["hold"]["absolute_max_hours"], conf["hold"]["min_profit"])
    assert hs.STOP_GAP == conf["ai"]["min_stop_gap"]


def test_each_variant_changes_only_what_it_names():
    base = ExecConfig()
    a, rule_a = hs.config_for("A", True)
    b, rule_b = hs.config_for("B", True)
    c1, rule_1 = hs.config_for("C1", True)
    c2, rule_2 = hs.config_for("C2", False)
    assert a == base and rule_a is None                                                               # A with take-profit IS the saved backtest
    assert b == replace(base, max_hold_hours=None) and rule_b is None and b.min_hold_hours == 4.0
    assert c1 == base and rule_1 is not None
    assert c2 == replace(base, tp_atr=0.0, tp_pct=0.0) and rule_2 is not None and c2.max_hold_hours == 24.0
    assert hs.config_for("A", False)[0].sl_atr == base.sl_atr
    with pytest.raises(ValueError):
        hs.config_for("D", True)


# ====================================================================== the study's rules
def test_breakeven_is_the_stop_price_at_which_the_trade_ends_at_zero_long_and_short():
    for d in (1, -1):
        c = cfg(**COSTS, sl_pct=0.9, tp_pct=0.0)
        entry = 100.0 * (1 + d * c.slippage)
        level = hs.breakeven(entry, d, c)
        assert (level - entry) * d > 0                                                                # on the winning side of the entry
        far = 120.0 if d == 1 else 80.0
        df = hourly(30, overrides={k: (far, far, far, far) for k in range(2, 26)} | {26: (far, max(far, level), min(far, level), level)})
        r = run(df, signals(30, 1, [d] * 30), c, 1.0, at_limit=lambda t: dict(hours=4.0, sl=level))
        t = r.trades.iloc[0]
        assert t.reason == "sl" and t.hold_hours > 24 and t.net_pnl == pytest.approx(0.0, abs=1e-9)


def test_c1_keeps_a_trade_that_can_be_protected_at_breakeven_and_closes_it_there_if_it_falls_back():
    c = cfg(**COSTS, sl_pct=0.05, tp_pct=0.0)
    back = {30: (107.5, 107.5, 99.9, 99.9)} | {k: (99.9, 99.9, 99.9, 99.9) for k in range(31, 60)}    # six hours past the limit it falls back to the entry
    df = rising(60, then=back)
    held = run(df, always_long(60), c, 1.0, at_limit=hs.extension_rule(c, None)).trades.iloc[0]
    plain = run(df, always_long(60), c, 1.0).trades.iloc[0]
    assert plain.reason == "time" and plain.hold_hours == pytest.approx(24.0) and plain.net_pnl > 50  # today's rule took the profit at 24 hours
    assert held.reason == "sl" and held.hold_hours == pytest.approx(30.0)
    assert held.net_pnl == pytest.approx(0.0, abs=1e-9)                                               # C1 gave that profit back and ended at zero, not at a loss
    gap = rising(60, then={k: (99.9, 99.9, 99.9, 99.9) for k in range(30, 60)})                       # the same fall, but as a jump between two candles
    jumped = run(gap, always_long(60), c, 1.0, at_limit=hs.extension_rule(c, None)).trades.iloc[0]
    assert jumped.reason == "sl" and -5.0 < jumped.net_pnl < 0                                        # a stop cannot stop a jump: a small loss is possible


def test_c1_does_not_keep_a_trade_that_is_not_clear_of_breakeven():
    c = cfg(**COSTS, sl_pct=0.05, tp_pct=0.0)
    flat = hourly(40)                                                                                 # the price never moves: below breakeven with costs
    t = run(flat, always_long(40), c, 1.0, at_limit=hs.extension_rule(c, None)).trades.iloc[0]
    assert t.reason == "time" and t.hold_hours == pytest.approx(24.0)
    barely = rising(40, per_hour=0.012)                                                               # +0.29% at 24 hours: above breakeven, but the stop would be closer than 0.2%
    t = run(barely, always_long(40), c, 1.0, at_limit=hs.extension_rule(c, None)).trades.iloc[0]
    assert t.reason == "time" and t.hold_hours == pytest.approx(24.0)


@pytest.mark.parametrize("per_hour,kept", [(0.05, False), (0.08, False), (0.09, True), (0.25, True)])
def test_c2_keeps_a_trade_only_when_it_is_at_least_2_percent_in_profit(per_hour, kept):
    c = cfg(**COSTS, sl_pct=0.05, tp_pct=0.0)
    t = run(rising(40, per_hour=per_hour), always_long(40), c, 1.0, at_limit=hs.extension_rule(c, hs.MIN_PROFIT)).trades.iloc[0]
    assert bool(t.hold_hours > 24) == kept                                                            # 24 hours x 0.09 = +2.16%; x 0.08 = +1.92%


def test_c2_closes_the_trade_as_soon_as_it_falls_back_to_2_percent():
    c = cfg(**COSTS, sl_pct=0.05, tp_pct=0.0)
    df = rising(60, then={30: (107.5, 107.5, 101.0, 101.5)} | {k: (101.5, 101.5, 101.5, 101.5) for k in range(31, 60)})
    t = run(df, always_long(60), c, 1.0, at_limit=hs.extension_rule(c, hs.MIN_PROFIT)).trades.iloc[0]
    floor = t.entry_price * 1.02
    assert t.reason == "sl" and t.hold_hours == pytest.approx(30.0) and t.exit_price == pytest.approx(floor * (1 - c.slippage))
    assert t.net_pnl > 15                                                                             # about 2% of 1,000 less costs: the profit is kept


def test_a_kept_trade_gets_4_hours_at_a_time_and_never_more_than_72():
    c = cfg(**COSTS, sl_pct=0.05, tp_pct=0.0)
    asked = []
    rule = hs.extension_rule(c, None)

    def spy(t):
        asked.append((t["held"], t["extra"]))
        return rule(t)

    t = run(rising(80), always_long(80), c, 1.0, at_limit=spy).trades.iloc[0]
    assert t.reason == "time" and t.hold_hours == pytest.approx(72.0)
    assert [h for h, _ in asked] == [pytest.approx(24.0 + 4 * k) for k in range(13)] and asked[-1] == (pytest.approx(72.0), pytest.approx(48.0))
    rule66 = hs.extension_rule(c, None, period=10.0, absolute_max=30.0)                               # a period never reaches past the maximum
    assert rule66(dict(dir=1, entry=100.0, close=110.0, signal=1, held=24.0, extra=0.0))["hours"] == pytest.approx(6.0)
    assert rule66(dict(dir=1, entry=100.0, close=110.0, signal=1, held=30.0, extra=6.0)) is None


def test_a_trade_the_strategy_no_longer_wants_is_never_kept():
    c = cfg(**COSTS)
    for rule in (hs.extension_rule(c, None), hs.extension_rule(c, hs.MIN_PROFIT)):
        assert rule(dict(dir=1, entry=100.0, close=110.0, signal=0, held=24.0, extra=0.0)) is None
        assert rule(dict(dir=1, entry=100.0, close=110.0, signal=-1, held=24.0, extra=0.0)) is None
        assert rule(dict(dir=-1, entry=100.0, close=90.0, signal=-1, held=24.0, extra=0.0)) is not None   # a short in profit, still wanted


def test_the_rules_mirror_for_a_short_trade():
    c = cfg(**COSTS)
    be, both = hs.extension_rule(c, None), hs.extension_rule(c, hs.MIN_PROFIT)
    t = dict(dir=-1, entry=100.0, close=97.0, signal=-1, held=24.0, extra=0.0)
    assert be(t)["sl"] == pytest.approx(hs.breakeven(100.0, -1, c)) and be(t)["sl"] < 100.0
    assert both(t)["sl"] == pytest.approx(98.0)                                                       # the 2% floor of a short is below its entry
    assert both(dict(t, close=98.5)) is None and be(dict(t, close=100.5)) is None


def test_an_extension_can_tighten_a_stop_but_never_loosen_it():
    c = cfg(sl_pct=0.01, tp_pct=0.0)
    df = rising(40, then={30: (107.5, 107.5, 98.0, 98.0)} | {k: (98.0, 98.0, 98.0, 98.0) for k in range(31, 40)})
    t = run(df, always_long(40), c, 1.0, at_limit=lambda x: dict(hours=8.0, sl=50.0)).trades.iloc[0]   # a rule that asks for a far worse stop
    assert t.reason == "sl" and t.exit_price == pytest.approx(t.entry_price * 0.99)                   # the original stop is still the stop


# ====================================================================== the study as a whole, on synthetic data
@pytest.fixture(scope="module")
def data():
    ddir = Path(os.environ["STRAT_DATA_DIR"])
    if not ((ddir / "candles_BTC_1d.csv").exists() and (ddir / "candles_BTC_1h.csv").exists() and (ddir / "spot_BTC_1h.csv").exists()):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_synthetic.py")], check=True)
    return load_all(UNIVERSE)


def some(ids=(1, 6, 9)):
    return [st for st in strategies.get(None) if st.id in ids]


def test_rule_a_with_take_profit_is_exactly_the_strategys_own_backtest(data):
    start = data.candles["1d"]["BTC"].index[-1] - pd.Timedelta(days=60)
    for st in some():
        own = st.backtest(data, ExecConfig(), start, limits=True)
        mine = hs.run_strategy(st, data, hs.config_for("A", True)[0], start)
        pd.testing.assert_frame_equal(own.trades, mine.trades)
        pd.testing.assert_series_equal(own.equity, mine.equity)


def test_the_study_runs_every_variant_and_its_figures_add_up(data):
    start = data.candles["1d"]["BTC"].index[-1] - pd.Timedelta(days=60)
    study = hs.run_study(some(), data, start)
    assert set(study) == {(m, v) for m in hs.TAKE_PROFIT for v in hs.VARIANTS}
    for (mode, v), x in study.items():
        f, trades = x["figures"], pd.concat([r.trades for r in x["results"].values()])
        assert f["net"] == pytest.approx(sum(r.equity.iloc[-1] - 1000.0 for r in x["results"].values()))
        assert f["net"] == pytest.approx(trades["net_pnl"].sum(), abs=1e-6) and f["fees"] == pytest.approx(trades["fees"].sum())
        assert f["trades"] + f["incomplete"] == len(trades) and sum(f["exits"].values()) == f["trades"]
        assert set(f["by_strategy"]) == {1, 6, 9} and 0 <= f["max_dd_pct"] <= 100
        done = trades[~trades["incomplete"].astype(bool)]
        if v == "A":
            assert done["hold_hours"].max() <= 24.0 + 1e-9 and f["past_limit"] == 0
        if v in ("C1", "C2"):
            assert done["hold_hours"].max() <= 72.0 + 1e-9
        if mode == "no_tp":
            assert "tp" not in f["exits"]
    assert study[("no_tp", "C2")]["figures"]["past_limit"] <= study[("no_tp", "C1")]["figures"]["past_limit"]      # 2% is the stricter rule


def test_the_comparison_with_the_saved_results_finds_a_difference_when_there_is_one(data):
    start = data.candles["1d"]["BTC"].index[-1] - pd.Timedelta(days=60)
    f = hs.run_study(some(), data, start, variants=("A",), tp_modes=("with_tp",))[("with_tp", "A")]["figures"]
    rows = [dict(n=sid, final=round(1000 + p["net"]), fees=round(p["fees"]), trades=p["trades"]) for sid, p in f["by_strategy"].items()]
    saved = pd.DataFrame(rows + [dict(n=5, final=None, fees=None, trades=None)])
    assert hs.compare_saved(f, saved) == []
    saved.loc[saved["n"] == 6, "trades"] += 3
    assert len(hs.compare_saved(f, saved)) == 1 and "strategy 6: trades" in hs.compare_saved(f, saved)[0]
    assert hs.compare_saved(f, pd.DataFrame([r for r in rows if r["n"] != 9])) == ["strategy 9: not in the saved results"]


# ====================================================================== the script
def script():
    spec = importlib.util.spec_from_file_location("hold_rule_study", ROOT / "scripts" / "hold_rule_study.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("name", ["data", "results", "results/study", "state_v2", "state_v2/demo_exec", "exports", "src", "config", ".", "..", "../elsewhere"])
def test_the_study_refuses_to_write_anywhere_but_its_own_folder(name):
    with pytest.raises(SystemExit):
        script().out_folder(name)


def test_the_study_writes_its_report_into_its_own_folder_and_nowhere_else(data, tmp_path, monkeypatch, capsys):
    m = script()
    monkeypatch.setattr(m, "ROOT", tmp_path)
    monkeypatch.setattr(m, "RESULTS_DIR", tmp_path / "results")
    picked = some((1, 4, 6))
    monkeypatch.setattr(m.strategies, "get", lambda ids=None, include_skipped=False: picked)          # the carry strategy (4) is left out by the study
    (tmp_path / "results").mkdir()
    assert m.main(["--days", "45", "--out", "study_out"]) == 0
    out = capsys.readouterr().out
    made = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*") if p.is_file())
    assert made == sorted([f"study_out/{n}" for n in ["REPORT.md", "summary.csv", "by_strategy.csv"] + [f"trades_{mo}_{v}.csv" for mo in hs.TAKE_PROFIT for v in hs.VARIANTS]])
    text = (tmp_path / "study_out" / "REPORT.md").read_text(encoding="utf-8")
    assert "Nothing was changed by this study" in text and "manager" in text and "Breakeven or 2%" in text and "this study does not make it" in text
    assert "2 strategies" in text and "Funding carry" in text and "could not be compared" in text and "Nothing is changed." in out
    summary = pd.read_csv(tmp_path / "study_out" / "summary.csv")
    assert len(summary) == 8 and set(summary["rule"]) == set(hs.VARIANTS)
