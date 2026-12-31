"""The offline study of waiting after a stop-loss: research only. These tests prove two things.

1. Nothing changed for the real strategy: the engine behaves exactly as before unless the study's own switch is passed, and no strategy, no result
   script and nothing in the bot passes it.
2. The switch does what the report says: after a stop-loss the same coin stays closed in the same direction for the given hours, counted from the
   first hour today's rule would open it again; the other direction is not held back."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from src import stop_wait_study as sw
from src import strategies
from src.config import UNIVERSE, ExecConfig
from src.data_loader import load_all
from tests.test_holding_rule import START, cfg, hourly, run, signals

ROOT = Path(__file__).resolve().parents[1]
H = pd.Timedelta(hours=1)


def stopped_at_3(n=30, more=None):
    """Flat at 100; in hour 3 the price drops to 97 (a long with a 2% stop is out at 98) and is back at 100 the next hour."""
    return hourly(n, overrides={3: (100.0, 100.0, 97.0, 100.0), **(more or {})})


def c2(**kw):
    return cfg(sl_pct=0.02, max_hold_hours=None, **kw)


# ====================================================================== nothing changed for the real strategy
def test_without_the_switch_the_same_trade_is_opened_again_the_next_hour_as_before():
    df, t = stopped_at_3(), signals(30, 1, [1] * 30)
    plain, zero = run(df, t, c2(), 1.0), run(df, t, c2(), 1.0, stop_wait_hours=0)
    first, second = plain.trades.iloc[0], plain.trades.iloc[1]
    assert (first.reason, first.entry_time, first.exit_bar, first.exit_price) == ("sl", START + H, START + 3 * H, 98.0)
    assert second.entry_time == START + 4 * H and second.direction == "long"
    pd.testing.assert_frame_equal(plain.trades, zero.trades)
    pd.testing.assert_series_equal(plain.equity, zero.equity)
    assert ExecConfig().reenter_after_sl_tp is True


def test_only_the_study_uses_the_switch_and_the_bot_does_not_know_the_study():
    users = sorted(p.relative_to(ROOT).as_posix() for folder in ("src", "scripts") for p in (ROOT / folder).rglob("*.py") if "stop_wait_hours" in p.read_text(encoding="utf-8"))
    assert users == ["src/engine.py", "src/stop_wait_study.py"]
    mentions = sorted(p.relative_to(ROOT).as_posix() for folder in ("src", "scripts") for p in (ROOT / folder).rglob("*.py") if "stop_wait_study" in p.read_text(encoding="utf-8"))
    assert mentions == ["scripts/stop_wait_study.py", "src/engine.py"]                                 # its own script, and the engine's description of the switch
    assert not [ln for ln in (ROOT / "src/engine.py").read_text(encoding="utf-8").splitlines() if ln.startswith(("import ", "from ")) and "study" in ln]


# ====================================================================== what the switch does
@pytest.mark.parametrize("wait", [1, 4, 12])
def test_after_a_stop_loss_the_same_trade_waits_that_many_hours_more(wait):
    r = run(stopped_at_3(), signals(30, 1, [1] * 30), c2(), 1.0, stop_wait_hours=wait)
    assert r.trades.iloc[0].reason == "sl" and r.trades.iloc[1].entry_time == START + (4 + wait) * H


def test_a_second_stop_loss_starts_a_new_wait():
    df = stopped_at_3(more={9: (100.0, 100.0, 97.0, 100.0)})                                   # back in at hour 8 (wait 4), out again in hour 9
    t = run(df, signals(30, 1, [1] * 30), c2(), 1.0, stop_wait_hours=4).trades
    assert list(t.entry_time[:3]) == [START + H, START + 8 * H, START + 14 * H] and list(t.reason[:2]) == ["sl", "sl"]


def test_the_other_direction_is_not_held_back():
    vals = [1, 1, 1] + [-1] * 27                                                            # the signal turns round in the hour of the stop
    t = run(stopped_at_3(), signals(30, 1, vals), c2(), 1.0, stop_wait_hours=12).trades
    assert (t.iloc[0].reason, t.iloc[1].direction, t.iloc[1].entry_time) == ("sl", "short", START + 4 * H)


def test_only_a_stop_loss_starts_a_wait():
    vals = [1, 1, 0, 0, 0, 0, 1, 1] + [1] * 22                                              # the signal goes off and comes back: no stop, no wait
    t = run(hourly(30), signals(30, 1, vals), c2(), 1.0, stop_wait_hours=12).trades
    assert t.iloc[0].reason == "signal" and t.iloc[1].entry_time == START + 7 * H


def test_until_the_signal_changes_is_the_engines_own_old_switch():
    df, t = stopped_at_3(), signals(30, 1, [1] * 12 + [0, 0] + [1] * 16)
    tr = run(df, t, c2(reenter_after_sl_tp=False), 1.0).trades
    assert tr.iloc[0].reason == "sl" and tr.iloc[1].entry_time == START + 15 * H            # not again until the signal went off and came back


# ====================================================================== the study itself
def test_trades_opened_again_soon_after_a_stop_loss_are_found():
    row = lambda sym, d, a, b, why, net: dict(symbol=sym, direction=d, entry_time=START + a * H, exit_bar=START + b * H, reason=why, net_pnl=net)   # noqa: E731
    t = pd.DataFrame([row("BTC", "long", 0, 5, "sl", -10.0), row("BTC", "long", 6, 20, "signal", 4.0),          # again one hour after the stop
                      row("BTC", "short", 21, 30, "sl", -3.0), row("BTC", "long", 31, 40, "signal", 1.0),       # 26 hours after the long's stop: not soon
                      row("ETH", "long", 6, 9, "signal", 2.0), row("BTC", "short", 60, 70, "signal", 7.0)])     # another coin; 30 hours after the short's stop
    soon = sw.again_soon(t)
    assert list(soon.entry_time) == [START + 6 * H] and list(soon.symbol) == ["BTC"]
    assert list(sw.again_soon(t, within=48).entry_time) == [START + 6 * H, START + 31 * H, START + 60 * H] and len(sw.again_soon(t.iloc[:0])) == 0


@pytest.fixture(scope="module")
def data():
    ddir = Path(os.environ["STRAT_DATA_DIR"])
    if not ((ddir / "candles_BTC_1d.csv").exists() and (ddir / "candles_BTC_1h.csv").exists() and (ddir / "spot_BTC_1h.csv").exists()):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_synthetic.py")], check=True)
    return load_all(UNIVERSE)


def test_the_study_runs_the_servers_strategies_and_its_today_column_is_todays_rule(data):
    line = sw.lineup()
    assert [st.id for st in line] == [1, 2, 3, 6, 7, 8, 9, 10] and [st.id for st in line if getattr(st, "shorts", False)] == [1, 6]
    assert sw.config_for(False).max_hold_hours is None and sw.config_for(True).max_hold_hours == 24.0 and sw.config_for(True).tp_atr == 0
    assert list(sw.WAITS)[0] == "0" and list(sw.WAITS)[-1] == "signal"
    end = min(df.index[-1] for df in data.candles["1d"].values())
    start = end - pd.Timedelta(days=60)
    out = sw.run_study(data, start)
    assert sorted(out) == [1, 2, 3, 6, 7, 8, 9, 10] and all(set(per) == set(sw.WAITS) for per in out.values())
    st = next(s for s in line if s.id == 9)
    plain = st.backtest(data, sw.config_for(False, ExecConfig(initial_capital=1000.0)), start)       # the strategy's own backtest, without any switch
    assert out[9]["0"]["net"] == pytest.approx(float(plain.equity.iloc[-1]) - 1000.0, abs=1e-6)
    for per in out.values():
        assert all(f["again"] <= f["trades"] + 1 and f["stops"] >= 0 for f in per.values())


@pytest.mark.parametrize("name", ["results", "data", "state_v2", "../elsewhere", "results_x/deeper"])
def test_the_study_refuses_to_write_anywhere_but_its_own_folder(name):
    spec = importlib.util.spec_from_file_location("stop_wait_script", ROOT / "scripts" / "stop_wait_study.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with pytest.raises(SystemExit, match="Refused"):
        m.main(["--out", name])
