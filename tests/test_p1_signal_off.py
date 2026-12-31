"""Phase 1: only a valid, completed signal candle may close a trade with "signal off". Missing, old, broken or failed data never does - and it never
holds up the stop-loss or the 24-hour limit either."""
import dataclasses

import numpy as np
import pandas as pd
import pytest

from src import data_loader as dl
from src import strategies
from src.config import ExecConfig
from src.live import settings as st
from src.live import signals as sg
from src.live.book import Book
from src.live.feed import LiveFeed, last_boundary
from src.live.monitor import Monitor
from tests.helpers import proven
from tests.test_live_monitor import FakeEx, make, patched  # noqa: F401
from tests.test_live_orders import rig

DAY, H = pd.Timedelta(days=1), pd.Timedelta(hours=1)
OPEN = pd.Timestamp("2026-12-22 10:00", tz="UTC")             # the trade opens on the candle of 21 December ...
NEXT = pd.Timestamp("2026-12-23 00:10", tz="UTC")             # ... and 14 hours later the candle of 22 December is complete


# ====================================================================== a small world: strategy 1 (own daily candles, unchanged rules) and its data
def candles(last_day, off, n=260):
    """Daily candles that make 'Trend following' say ON; off=True: the last one closes below the average, which really ends the signal."""
    idx = pd.date_range(end=last_day, periods=n, freq="D")
    c = 100 + 0.01 * np.arange(n)
    if off:
        c[-1] = 99.0
    return pd.DataFrame(dict(open=c, high=c + 1, low=c - 1, close=c, volume=1.0), index=idx)


class World:
    def __init__(self, tmp_path):
        self.now, self.dir = OPEN, tmp_path
        self.feed = LiveFeed(clock=lambda: self.now)
        self.feed.refresh = lambda: None
        self.price = 100.0
        self.start()

    def start(self):
        """(Also used for a restart: a new program, the same files.)"""
        self.m = Monitor(st.LiveSettings(state_dir=self.dir), feed=self.feed, clock=lambda: self.now, strategy_list=[strategies.TrendFollowing()] if hasattr(
            strategies, "TrendFollowing") else [s for s in strategies.get() if s.id == 1])
        self.book = Book(ExecConfig(), self.dir / "book.json", 1000.0)               # the trading rules, fed with the program's own signals

    def load(self, off=False, damage=None):
        last = last_boundary(self.now, "1d") - DAY
        self.feed.data.candles["1d"] = {c: candles(last, off) for c in ("BTC", "ETH")}
        self.feed.loaded["1d"] = last_boundary(self.now, "1d")
        if damage:
            damage(self.feed)
        self.feed.version += 1

    def cycle(self, now=None):
        self.now = now or self.now
        self.feed.prices.update(BTC=self.price, ETH=self.price)
        self.feed.prices_at = self.now
        self.m.cycle()
        assert not self.m.last_cycle_error
        self.book.step(self.now, self.m._signals(self.now), self.feed.prices.copy(), self.feed.data.candles.get("1h", {}), prices_ok=self.feed.prices_fresh())
        return self.book


def opened(tmp_path):
    w = World(tmp_path)
    w.load()
    assert set(w.cycle().positions) == {"1:BTC", "1:ETH"}
    return w


def set_last(f, coin="BTC", **v):
    df = f.data.candles["1d"][coin]
    for k, x in v.items():
        df.iloc[-1, df.columns.get_loc(k)] = x


def cut(f, how, coins=("BTC", "ETH")):
    for c in coins:
        f.data.candles["1d"][c] = how(f.data.candles["1d"][c])


DAMAGE = {
    "one coin is missing": lambda f: f.data.candles["1d"].pop("ETH"),
    "no candles at all": lambda f: f.data.candles.update({"1d": {}}),
    "the newest candle did not arrive": lambda f: cut(f, lambda d: d.iloc[:-1]),
    "the newest candle of one coin did not arrive": lambda f: cut(f, lambda d: d.iloc[:-1], ("ETH",)),
    "the download failed, old data stays": lambda f: (cut(f, lambda d: d.iloc[:-1]), f.loaded.update({"1d": NEXT.floor("1D") - DAY})),
    "the data is current but not marked as complete": lambda f: f.loaded.pop("1d"),
    "a price is not a number": lambda f: set_last(f, close=np.nan),
    "a price is zero": lambda f: set_last(f, close=0.0, low=0.0),
    "a price is impossible": lambda f: set_last(f, close=20.0),                    # far below the low of its own candle
    "infinite": lambda f: set_last(f, high=np.inf),
    "a day is missing inside the history": lambda f: cut(f, lambda d: d.drop(d.index[-30])),
    "the history is too short for the averages": lambda f: cut(f, lambda d: d.iloc[-150:]),
    "one coin has a short history": lambda f: cut(f, lambda d: d.iloc[-150:], ("ETH",)),
}


@pytest.mark.parametrize("name", DAMAGE)
def test_damaged_data_never_closes_a_trade_and_never_holds_up_the_stop_or_the_24_hours(tmp_path, name):
    w = opened(tmp_path)
    w.now = NEXT
    w.load(off=True, damage=DAMAGE[name])
    assert set(w.cycle().positions) == {"1:BTC", "1:ETH"}, name                    # the numbers LOOK like "off": nothing is closed
    row = next(r for r in w.m.build_snapshot()["strategies"] if r["n"] == 1)
    assert row["exits_paused"]                                                     # and the dashboard says why
    w.price = 90.0                                                                 # the stop-loss still works ...
    assert not w.cycle(NEXT + pd.Timedelta(minutes=1)).positions and {t["reason"] for t in w.book.closed} == {"sl"}

    w2 = opened(tmp_path / "b")
    w2.now = NEXT
    w2.load(off=True, damage=DAMAGE[name])
    w2.cycle(OPEN + 23 * H + pd.Timedelta(minutes=59))
    assert len(w2.book.positions) == 2
    w2.cycle(OPEN + 24 * H)                                                        # ... and so does the 24-hour limit
    assert not w2.book.positions and {t["reason"] for t in w2.book.closed} == {"time"}


def test_a_real_signal_off_on_good_data_closes_the_trade(tmp_path):
    w = opened(tmp_path)
    w.now = NEXT
    w.load(off=True)
    assert not w.cycle().positions and {t["reason"] for t in w.book.closed} == {"signal"}
    assert not next(r for r in w.m.build_snapshot()["strategies"] if r["n"] == 1)["exits_paused"]


def test_the_exit_happens_as_soon_as_the_data_is_good_again(tmp_path):
    w = opened(tmp_path)
    w.now = NEXT
    w.load(off=True, damage=DAMAGE["one coin is missing"])
    assert len(w.cycle().positions) == 2
    w.load(off=True)
    assert not w.cycle(NEXT + H).positions


def test_good_data_with_the_signal_still_on_keeps_the_trade(tmp_path):
    w = opened(tmp_path)
    w.now = NEXT
    w.load(off=False)
    assert len(w.cycle().positions) == 2


def test_a_signal_that_goes_off_before_four_hours_waits_for_the_four_hours(tmp_path):
    w = World(tmp_path)
    w.now = pd.Timestamp("2026-12-22 21:30", tz="UTC")
    w.load()
    assert len(w.cycle().positions) == 2
    w.now = NEXT                                                                   # only 2h40 later the candle says off
    w.load(off=True)
    assert len(w.cycle().positions) == 2
    assert not w.cycle(pd.Timestamp("2026-12-23 01:30", tz="UTC")).positions


def test_a_restart_without_any_data_closes_nothing(tmp_path):
    w = opened(tmp_path)
    w.feed.data = dl.MarketData(candles={tf: {} for tf in ("1d", "4h", "1h")})
    w.feed.loaded.clear()
    w.feed.version += 1
    w.now = NEXT
    w.start()
    assert set(w.cycle().positions) == {"1:BTC", "1:ETH"}


def test_a_strategy_that_crashes_closes_nothing(tmp_path, monkeypatch):
    w = opened(tmp_path)
    monkeypatch.setattr(w.m.strategies[0], "signals", lambda d: 1 / 0)
    w.now = NEXT
    w.load(off=True)
    assert len(w.cycle().positions) == 2


def test_a_trade_whose_strategy_sends_no_signal_at_all_still_has_its_stop_and_its_24_hours(tmp_path):
    for k, (price, when, reason) in enumerate([(90.0, OPEN + H, "sl"), (100.0, OPEN + 24 * H, "time")]):
        w = opened(tmp_path / str(k))
        w.m.strategies = []                                                        # e.g. the strategy was switched off
        w.feed.version += 1
        w.cycle(OPEN + pd.Timedelta(minutes=30))
        assert len(w.book.positions) == 2
        w.price = price
        assert not w.cycle(when).positions and {t["reason"] for t in w.book.closed} == {reason}


def test_a_check_that_crashes_is_not_a_pass(tmp_path, monkeypatch):
    import src.live.monitor as mo
    w = opened(tmp_path)
    monkeypatch.setattr(mo, "input_problem", lambda *a: 1 / 0)
    w.now = NEXT
    w.load(off=True)
    assert len(w.cycle().positions) == 2


@pytest.mark.parametrize("name,closes", [("one coin is missing", False), ("a price is impossible", False), (None, True)])
def test_the_same_rule_holds_for_real_demo_orders(tmp_path, name, closes):
    w = World(tmp_path / "state")
    w.load()
    w.cycle()
    ex, fx, g = rig(tmp_path)
    ex.step(OPEN.floor("1D") - H, [], {"BTC": 45000.0}, {}, prices_ok=True)          # running since before that candle closed
    ex.step(OPEN, [dataclasses.replace(s, atr={"BTC": 500.0, "ETH": 500.0}) for s in w.m._signals(OPEN)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert fx.positions
    n = len(fx.writes())
    w.now = NEXT
    w.load(off=True, damage=DAMAGE.get(name))
    w.m._compute_raw()
    ex.step(NEXT, w.m._signals(NEXT), {"BTC": 45000.0}, {}, prices_ok=True)
    assert bool(fx.positions) != closes and (len(fx.writes()) > n) == closes
    assert not closes or ex.trades[-1]["reason"] == "signal"


# ====================================================================== the proof itself
def book_at_exit(tmp_path, change):
    b = Book(ExecConfig(), None, 1000.0, True)
    b.step(OPEN, [proven(1, "S1", "1d", {"BTC": 1.0}, {"BTC": 10.0}, OPEN.floor("1D") - DAY)], {"BTC": 1000.0}, {})
    assert b.positions
    off = proven(1, "S1", "1d", {"BTC": 0.0}, {"BTC": 10.0}, OPEN.floor("1D") - DAY)
    b.step(NEXT, [change(off)], {"BTC": 1000.0}, {})
    return b


R = dataclasses.replace


@pytest.mark.parametrize("change", [
    lambda s: R(s, exit_ok=False), lambda s: R(s, error="x"), lambda s: R(s, table=None), lambda s: R(s, table=s.table.iloc[:0]),
    lambda s: R(s, signal_time=s.table.index[0]),                                                # not newer than the candle that opened the trade
    lambda s: R(s, table=s.table.iloc[1:]),                                                      # the opening candle is not in the calculation any more
    lambda s: R(s, table=s.table * 0.0),                                                         # the calculation now says it was never on: it changed, not the market
    lambda s: R(s, table=s.table.where(s.table > 0)),                                            # the newest answer is "unknown", not "off"
    lambda s: R(s, table=s.table.rename(columns={"BTC": "ETH"})),
])
def test_each_missing_piece_of_proof_blocks_the_exit(tmp_path, change):
    b = book_at_exit(tmp_path, change)
    assert b.positions
    b.step(OPEN + 24 * H, [], {"BTC": 1000.0}, {})
    assert b.closed[-1]["reason"] == "time"


def test_with_the_full_proof_the_exit_happens_and_a_flip_to_the_other_side_counts_too(tmp_path):
    assert book_at_exit(tmp_path, lambda s: s).closed[-1]["reason"] == "signal"
    flip = lambda s: R(s, weights={"BTC": -1.0}, table=s.table.replace(0.0, -1.0))               # noqa: E731
    assert book_at_exit(tmp_path, flip).closed[-1]["reason"] == "signal"


# ====================================================================== every strategy, with its own candles and its own extra data
def loaded(tmp):
    m, feed = make(tmp)
    m.cycle()
    return m, feed.data


def problem(m, data, sid):
    s = next(x for x in m.strategies if x.id == sid)
    t = s.signals(data)
    return sg.input_problem(s, data, t.index[-1])


def test_good_data_passes_for_every_strategy(patched):  # noqa: F811
    m, d = loaded(patched)
    assert {s.id: m._raw[s.id]["problem"] for s in m.strategies} == {s.id: "" for s in m.strategies}
    assert all(s.exit_ok for s in m._signals(m.clock()))


def test_every_strategy_notices_a_damaged_candle_of_its_own_timeframe(patched):  # noqa: F811
    m, d = loaded(patched)
    for s in m.strategies:
        when = s.signals(d).index[-1]
        for coin in s.bases:
            good = d.candles[s.timeframe][coin]
            for bad in (good.iloc[:-1], good.drop(good.index[-5]), good.assign(low=good["low"].where(good.index != good.index[-3], 0.0)), good.iloc[-1:]):
                if s.id == 8 and len(bad) == 1:
                    continue                                                       # Fear & Greed uses one candle only
                d.candles[s.timeframe][coin] = bad
                assert sg.input_problem(s, d, when), (s.id, coin)
            d.candles[s.timeframe][coin] = good
        assert not sg.input_problem(s, d, when)


def test_missing_funding_fear_greed_or_mvrv_is_noticed(patched):  # noqa: F811
    m, d = loaded(patched)
    by = {s.id: s for s in m.strategies}
    when = by[4].signals(d).index[-1]
    f = d.funding["ETH"]
    inside = f.index[f.index < when + DAY][-3]                                      # one settlement of the averaged days
    for bad in (f.iloc[:0], f.drop(inside), f.where(f.index != inside)):
        d.funding["ETH"] = bad
        assert "funding" in sg.input_problem(by[4], d, when)
    d.funding["ETH"] = f
    for sid, name, day in ((8, "fng", when), (7, "mvrv", when - DAY)):
        good = getattr(d, name)
        for bad in (None, good.drop(day), good.where(good.index != day)):
            setattr(d, name, bad)
            assert sg.input_problem(by[sid], d, when), name
        setattr(d, name, good)
        assert not sg.input_problem(by[sid], d, when)


def test_the_entry_rules_of_the_strategies_do_not_use_the_new_checks():
    """Entries are unchanged: the strategies do not know this module, and a signal without the exit proof still opens a trade."""
    from pathlib import Path
    root = Path(sg.__file__).resolve().parents[1]
    assert not [p for p in (root / "strategies").glob("*.py") if "src.live" in p.read_text(encoding="utf-8") or "..live" in p.read_text(encoding="utf-8")]
    b = Book(ExecConfig(), None, 1000.0, True)
    b.step(OPEN, [R(proven(1, "S1", "1d", {"BTC": 1.0}, {"BTC": 10.0}, OPEN.floor("1D") - DAY), exit_ok=False, table=None)], {"BTC": 1000.0}, {})
    assert b.positions
