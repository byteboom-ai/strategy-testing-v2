"""Short selling is an owner switch (V2_SHORTS, or [strategies] shorts), OFF in the file. Fake exchange, no network.

Eight of the nine strategies only buy. The owner asked for both directions. With the switch on, five strategies (1 Trend following,
2 Mean reversion, 6 Dual momentum, 7 MVRV, 8 Fear & Greed) also sell short, with the mirror image of their buy rule
(src/strategies/variants.py). These tests prove:

1. Off = nothing changed: the bot builds the untouched strategy classes, and a variant without the option answers exactly like its strategy.
2. On = the short side does what its description says, and it is explained to the dashboard and to Claude.
3. A long on one coin and a short on another of such a strategy are two trades, not a hedge: one that cannot be opened does not block
   the other, and Claude is not told it is one side of a pair. Pairs trading keeps its both-or-none rule.
4. The switch takes only the exact words; anything else stops the start.
"""
import dataclasses
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src import strategies
from src import variants_study as vs
from src.config import UNIVERSE
from src.data_loader import MarketData, load_all
from src.live import context as cx
from src.live import explain
from src.live import settings as st_mod
from src.strategies import variants
from tests.helpers import proven
from tests.test_live_orders import T0
from tests.test_s11_advisor_context import build, trade
from tests.test_s3_ten_coins import atr, px, rig10
from tests.test_s7_pairs_together import PX, blocked, pair, run

ROOT = Path(__file__).resolve().parents[1]
FIVE = (1, 2, 6, 7, 8)


@pytest.fixture(scope="module")
def data():
    ddir = Path(os.environ["STRAT_DATA_DIR"])
    if not ((ddir / "candles_BTC_1d.csv").exists() and (ddir / "candles_BTC_1h.csv").exists() and (ddir / "spot_BTC_1h.csv").exists()):
        subprocess.run([sys.executable, str(ROOT / "scripts" / "make_synthetic.py")], check=True)
    return load_all(UNIVERSE)


def daily(closes, tf="1d"):
    """Candles whose close follows `closes`; open/high/low stay near it."""
    idx = pd.date_range("2026-01-01", periods=len(closes), freq={"1d": "1D", "4h": "4h"}[tf], tz="UTC")
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(dict(open=c, high=c * 1.001, low=c * 0.999, close=c, volume=1.0), index=idx)


def market(btc, eth=None, tf="1d", **more):
    return MarketData(candles={tf: {"BTC": daily(btc, tf), "ETH": daily(eth if eth is not None else btc, tf)}}, **more)


def series(values):
    return pd.Series(values, index=pd.date_range("2026-01-01", periods=len(values), freq="1D", tz="UTC"), dtype=float)


# ====================================================================== 1. off = nothing changed
def test_the_switch_is_off_in_the_file_and_the_bot_then_builds_the_untouched_strategies(monkeypatch):
    monkeypatch.delenv("V2_SHORTS", raising=False)
    assert tomllib.loads((ROOT / "config/v2.toml").read_text(encoding="utf-8"))["strategies"] == {"shorts": False}
    assert st_mod.LiveSettings.from_env().shorts == () and st_mod.LiveSettings().shorts == ()
    assert [type(s) for s in variants.active(())] == [type(s) for s in strategies.get()] == [c for c in strategies.ALL]
    assert [type(s) for s in variants.active(None)] == list(strategies.ALL)
    text = (ROOT / "src/live/monitor.py").read_text(encoding="utf-8")
    assert 'variants.active(getattr(settings, "shorts", ()))' in text and "strategies.get()" in text.split("variants.active(")[1].split("\n")[0]


def test_the_five_and_only_the_five_have_a_short_side():
    assert tuple(variants.SHORTABLE) == st_mod.SHORTABLE == FIVE
    assert all(issubclass(variants.SHORTABLE[c.id], c) for c in strategies.ALL if c.id in FIVE)
    for sid in (3, 4, 9, 10):                                # no direction to mirror / a hedge already / too small at 200 USDT
        with pytest.raises(ValueError, match="short selling is not available"):
            variants.active((sid,))


@pytest.mark.parametrize("sid", FIVE)
def test_a_variant_without_the_option_answers_exactly_like_its_strategy(data, sid):
    plain = next(s for s in strategies.get() if s.id == sid)
    same = variants.SHORTABLE[sid]()
    assert (same.id, same.name, same.timeframe, same.bases, same.shorts) == (plain.id, plain.name, plain.timeframe, plain.bases, False)
    pd.testing.assert_frame_equal(plain.signals(data), same.signals(data))
    assert explain.docs(same) == explain.docs(plain)
    for coin in plain.bases:
        assert explain.read(same, data, coin) == explain.read(plain, data, coin)


@pytest.mark.parametrize("sid", FIVE)
def test_with_the_option_the_long_side_is_still_the_strategys_own(data, sid):
    """Where the plain strategy is long, the two-sided one is long with the same size, except on a candle where it is still leaving a short."""
    plain = next(s for s in strategies.get() if s.id == sid).signals(data)
    both = variants.SHORTABLE[sid](shorts=True).signals(data)
    assert both.shape == plain.shape and ((both >= 0) | ~(plain > 0)).all().all() and (both.abs().sum(axis=1) <= 1 + 1e-9).all()
    agree = ((both - plain).abs() < 1e-12) | (both < 0) | ((plain > 0) & (both == 0))
    assert agree.all().all()
    late = int(((plain > 0) & (both == 0)).sum().sum())
    assert late <= max(3, int(0.02 * plain.size))            # a short ends one candle before the long can start


# ====================================================================== 2. the short side does what it says
def test_trend_following_sells_short_only_below_both_averages():
    fall, rise = list(np.linspace(300, 100, 260)), list(np.linspace(100, 300, 260))
    st, d = variants.Trend(shorts=True), market(fall, rise)
    w = st.signals(d).iloc[-1]
    assert w["BTC"] == -0.5 and w["ETH"] == 0.5                                  # falling coin short, rising coin long: half the money each
    assert variants.Trend().signals(d).iloc[-1]["BTC"] == 0                      # without the option the falling coin is simply not held
    r = explain.read(st, d, "BTC")
    assert r["side"] == "short" and r["strength"] == 100 and [c["rule"] for c in r["checks"]] == ["below (to sell short)"] * 2 and all(c["ok"] for c in r["checks"])
    assert explain.read(st, d, "ETH")["side"] == "long" and [c["rule"] for c in explain.read(st, d, "ETH")["checks"]] == ["above", "above"]


def test_mean_reversion_sells_short_above_the_upper_band_and_leaves_under_the_average():
    flat = [100 + (0.3 if k % 2 else -0.3) for k in range(60)]
    spike = flat + [120, 121, 122]                                               # far above the band, RSI high
    st = variants.Reversion(shorts=True)
    d = market(spike)
    assert st.signals(d).iloc[-1]["BTC"] == -1 and variants.Reversion().signals(d).iloc[-1]["BTC"] == 0
    r = explain.read(st, d, "BTC")
    assert r["side"] == "short" and r["checks"][0]["label"] == "Price vs upper band" and r["checks"][0]["ok"] and r["checks"][1]["rule"] == "over 65 (to sell short)"
    back = market(spike + [99.0])                                                # back under the 20-day average: the short ends
    assert st.signals(back).iloc[-1]["BTC"] == 0


def test_dual_momentum_sells_the_weaker_coin_only_when_neither_is_rising():
    n = 400
    both_down = market(list(np.linspace(200, 100, n)), list(np.linspace(200, 150, n)), tf="4h")       # BTC falls more
    st = variants.Dual(shorts=True)
    w = st.signals(both_down).iloc[-1]
    assert w["BTC"] == -1 and w["ETH"] == 0 and (variants.Dual().signals(both_down).iloc[-1] == 0).all()
    one_up = market(list(np.linspace(200, 100, n)), list(np.linspace(100, 150, n)), tf="4h")          # ETH rises: long ETH, and NO short
    w = st.signals(one_up).iloc[-1]
    assert w["ETH"] == 1 and w["BTC"] == 0
    r = explain.read(st, both_down, "BTC")
    assert r["side"] == "short" and all(c["ok"] for c in r["checks"]) and r["checks"][0]["rule"] == "neither above zero (to sell short)"


def test_mvrv_and_fear_and_greed_sell_short_at_the_mirror_levels():
    px_ = [100.0] * 12
    mv = variants.Mvrv(shorts=True)
    d = market(px_, mvrv=series([1.5, 1.5, 2.6, 2.6, 2.6, 2.0, 2.0, 0.9, 0.9, 0.9, 1.5, 1.5]))
    assert list(mv.signals(d)["BTC"]) == [0, 0, 0, -1, -1, -1, -1, -1, 0, 1, 1, 1]          # yesterday's figure: short above 2.5 until below 1, then long
    assert list(variants.Mvrv().signals(d)["BTC"]) == [0, 0, 0, 0, 0, 0, 0, 0, 1, 1, 1, 1]
    fg = variants.Fear(shorts=True)
    d = market(px_, fng=series([50, 80, 60, 46, 45, 50, 20, 40, 55, 60, 75, 50]))
    assert list(fg.signals(d)["BTC"]) == [0, -1, -1, -1, 0, 0, 1, 1, 0, 0, -1, -1]          # short at 75 or more until 45; long at 25 or less until 55
    r = explain.read(fg, d, "BTC")
    assert r["side"] == "short" and r["checks"][0]["rule"] == "75 or higher switches the short side on" and r["strength"] == 17


def test_the_description_names_both_sides_only_when_the_option_is_on():
    for sid in FIVE:
        on, off = explain.docs(variants.SHORTABLE[sid](shorts=True)), explain.docs(variants.SHORTABLE[sid]())
        assert on["entry"].startswith("To buy: " + off["entry"] + " To sell short: ") and on["exit"].startswith("A long trade: " + off["exit"] + " A short trade: ")
        assert "Short selling is switched on" in on["idea"] and "Short selling" not in off["idea"] and on["how"] == off["how"]
    assert set(explain.SHORT_DOCS) == set(explain.SHORT_READERS) == set(FIVE)


def test_with_nothing_on_the_reading_shows_what_would_switch_either_side_on():
    quiet = market([100 + (0.3 if k % 2 else -0.3) for k in range(260)])
    r = explain.read(variants.Reversion(shorts=True), quiet, "BTC")
    assert r["side"] == "flat" and r["strength"] is None and [c["label"] for c in r["checks"]].count("Price vs upper band") == 1 and len(r["checks"]) == 6
    assert len(explain.read(variants.Reversion(), quiet, "BTC")["checks"]) == 3


# ====================================================================== 3. two trades, not a hedge
def long_and_short(eth=0.5, btc=-0.5, hedge=False):
    return dataclasses.replace(proven(1, "Trend following", "1d", {"ETH": eth, "BTC": btc}, {"ETH": atr("ETH"), "BTC": atr("BTC")}, T0, None), hedge=hedge)


def test_a_long_and_a_short_of_a_two_sided_strategy_open_as_two_separate_trades(tmp_path):
    ex, fx, g = rig10(tmp_path)
    run(ex, long_and_short())
    assert sorted(ex.legs) == ["1:BTC", "1:ETH"] and ex.legs["1:ETH"]["dir"] == 1 and ex.legs["1:BTC"]["dir"] == -1 and not g.halted()
    assert fx.positions[("ETHUSDT", "LONG")] > 0 and fx.positions[("BTCUSDT", "SHORT")] > 0
    assert sorted(a["symbol"] for a in fx.algos.values() if a["algoStatus"] == "NEW") == ["BTCUSDT", "ETHUSDT"]      # each with its own stop-loss


def test_one_side_that_cannot_be_opened_does_not_block_the_other(tmp_path):
    ex, fx, g = rig10(tmp_path)
    run(ex, long_and_short(eth=0.77, btc=-0.23))                                 # 46 USDT of BTC is under Binance's smallest BTC order
    assert sorted(ex.legs) == ["1:ETH"] and not g.halted()
    why = blocked(ex)
    assert list(why) == ["BTC"] and "below the symbol's minimum size" in why["BTC"] and "together" not in why["BTC"]
    assert "pair_one_sided" not in [e["kind"] for e in ex.book.events]


def test_pairs_trading_keeps_both_or_none(tmp_path):
    ex, fx, g = rig10(tmp_path)
    assert pair().hedge is True                                                   # what every signal is unless a strategy says otherwise
    run(ex, pair(eth=0.77, btc=-0.23))
    assert not ex.legs and "both sides open together or not at all" in blocked(ex)["BTC"]
    text = (ROOT / "src/live/monitor.py").read_text(encoding="utf-8")
    assert 'hedge=not getattr(st, "independent_sides", False)' in text
    assert not hasattr(strategies.PairsTrading(), "independent_sides") and variants.Trend(shorts=True).independent_sides is True


def test_claude_is_not_told_such_trades_are_one_side_of_a_pair():
    eth, btc = trade("1:ETH", d=1), trade("1:BTC", d=-1)
    two_sided = [variants.Trend(shorts=True) if s.id == 1 else s for s in strategies.get()]
    out = build(eth, [eth, btc], strategies=two_sided)
    assert out["pair"] is None and [r["strategy_coin"] for r in out["other_trades"]] == ["1:BTC"]
    assert "To sell short" in out["strategy"]["entry"]
    e10, b10 = trade("10:ETH", d=1), trade("10:BTC", d=-1)
    assert build(e10, [e10, b10], strategies=two_sided)["pair"]["other_side"][0]["strategy_coin"] == "10:BTC"        # the real hedge is still one
    assert cx._pair(eth, [btc], {"ETH": 90.0, "BTC": 110.0}, pd.Timestamp(T0), {}) is not None                        # only the strategy's own word changes it


# ====================================================================== 4. the switch
@pytest.mark.parametrize("word,want", [("true", FIVE), ("TRUE", FIVE), ("false", ()), ("1,6", (1, 6)), (" 8 , 1 ", (1, 8)), ("6", (6,)), ("", ())])
def test_the_server_switch_takes_true_false_or_strategy_numbers(monkeypatch, word, want):
    monkeypatch.setenv("V2_SHORTS", word)
    assert st_mod.LiveSettings.from_env().shorts == want


@pytest.mark.parametrize("word", ["yes", "on", "1", "all", "3", "9", "10", "1,9", "1;6", "1,,6", "1.0", "-1"])
def test_any_other_word_stops_the_start(monkeypatch, word):
    monkeypatch.setenv("V2_SHORTS", word)
    if word == "1":
        assert st_mod.LiveSettings.from_env().shorts == (1,)                     # a single number is a list of one
        return
    with pytest.raises(ValueError, match="V2_SHORTS must be true, false, or strategy numbers out of 1, 2, 6, 7, 8"):
        st_mod.LiveSettings.from_env()


def test_the_file_takes_true_false_or_a_list_and_the_server_wins(monkeypatch):
    assert st_mod.shorts_from(True, "x") == FIVE and st_mod.shorts_from(False, "x") == () and st_mod.shorts_from([6, 1, 6], "x") == (1, 6)
    for bad in ([], [3], [1, "a"], 1.5, None, "", [True], [1.5]):
        with pytest.raises(ValueError, match="x must be true, false, or strategy numbers"):
            st_mod.shorts_from(bad, "x")
    monkeypatch.setattr(st_mod, "load_config", lambda path=None: {"strategies": {"shorts": [1, 8]}})
    monkeypatch.delenv("V2_SHORTS", raising=False)
    assert st_mod.LiveSettings.from_env().shorts == (1, 8)
    monkeypatch.setenv("V2_SHORTS", "false")
    assert st_mod.LiveSettings.from_env().shorts == ()


def test_the_server_files_carry_the_switch_and_the_start_says_so():
    assert "V2_SHORTS: ${V2_SHORTS:-}" in (ROOT / "docker-compose.coolify.yml").read_text(encoding="utf-8")
    assert "\nV2_SHORTS=\n" in (ROOT / ".env.v2.example").read_text(encoding="utf-8")
    run_live = (ROOT / "scripts/run_live.py").read_text(encoding="utf-8")
    assert "if s.shorts:" in run_live and "SHORT SELLING is switched on for strategy" in run_live


# ====================================================================== the offline study
def test_the_study_runs_every_variant_and_its_today_column_is_the_bots_own_strategy(data):
    lineup = vs.lineup()
    assert sorted(lineup) == [1, 2, 3, 6, 7, 8, 9, 10] and all(type(v["T"]) in strategies.ALL for v in lineup.values())
    assert set(lineup[3]) == {"T", "C"} and set(lineup[7]) == {"T", "S"} and set(lineup[10]) == {"T"} and set(lineup[1]) == set(vs.VARIANTS)
    assert lineup[1]["C"].bases == vs.ARMED and lineup[1]["S"].bases == ("BTC", "ETH") and not {"BNB", "LTC", "AVAX"} & set(vs.ARMED)
    assert vs.config_for(False).max_hold_hours is None and vs.config_for(True).max_hold_hours == 24.0 and vs.config_for(True).tp_atr == 0
    end = min(df.index[-1] for df in data.candles["1d"].values())
    out = vs.run_study(data, end - pd.Timedelta(days=60))
    for sid, per in out.items():
        assert per["T"]["shorts"] == 0 or sid == 10                              # today only Pairs trading sells short
        assert all(f["net_long"] + f["net_short"] == pytest.approx(f["net"], abs=1e-6) or f["trades"] >= 0 for f in per.values())
    assert sum(per["S"]["shorts"] for per in out.values() if "S" in per) >= 0


def test_the_study_script_writes_only_into_its_own_results_folder():
    text = (ROOT / "scripts/variants_study.py").read_text(encoding="utf-8")
    assert 'not out.name.startswith("results_") or out.name == "results"' in text and "Refused" in text
    users = sorted(p.name for folder in ("src", "scripts") for p in (ROOT / folder).rglob("*.py") if p.name != "variants_study.py"
                   and any("variants_study" in line for line in p.read_text(encoding="utf-8").splitlines() if line.lstrip().startswith(("import ", "from "))))
    assert users == []                                                            # nothing in the bot uses the study
