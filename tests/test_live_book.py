"""Paper-position rules: 4-24h, stop-loss and take-profit immediately, no duplicates, restart safety."""
import json

import pandas as pd
import pytest

from src.config import ExecConfig
from src.live.book import Book, Signal
from tests.helpers import proven

T0 = pd.Timestamp("2026-01-05 10:05", tz="UTC")
H = pd.Timedelta(hours=1)


def sig(w=1.0, atr=100.0, fresh=True, sid=1, coin="BTC", carry=False, error="", was=None):
    return proven(sid, f"S{sid}", "1d", {coin: w}, {coin: atr}, T0.floor("1D") - pd.Timedelta(days=1), None if was is None else {coin: was},
                  fresh=fresh, carry=carry, error=error)


def candles(rows=()):
    """rows = [(hour_open, high, low)]"""
    if not rows:
        return {}
    idx = pd.DatetimeIndex([r[0] for r in rows])
    return {"BTC": pd.DataFrame({"open": 1000.0, "high": [r[1] for r in rows], "low": [r[2] for r in rows], "close": 1000.0}, index=idx)}


def book(tmp_path=None, **kw):
    return Book(ExecConfig(), (tmp_path / "s.json") if tmp_path else None, 1000.0, kw.pop("enter_existing", True))


def go(b, now, w=1.0, price=1000.0, c=None, **kw):
    b.step(now, [sig(w, **kw)], {"BTC": price}, c or {}, prices_ok=kw.get("prices_ok", True) if False else True)


def test_one_entry_no_matter_how_often_it_is_evaluated():
    b = book()
    for k in range(10):
        go(b, T0 + pd.Timedelta(minutes=k))
    assert len(b.positions) == 1 and len([e for e in b.events if e["kind"] == "entry"]) == 1
    p = b.positions["1:BTC"]
    assert p["entry_price"] == 1000 and p["sl"] == pytest.approx(850) and p["tp"] == pytest.approx(1300)   # stop 1.5 x ATR 100, take-profit 3 x ATR


def test_signal_exit_is_not_allowed_before_four_hours():
    b = book()
    go(b, T0)
    go(b, T0 + pd.Timedelta(hours=3, minutes=59), w=0.0)
    assert "1:BTC" in b.positions
    go(b, T0 + pd.Timedelta(hours=4), w=0.0)
    assert not b.positions and b.closed[-1]["reason"] == "signal"


def test_signal_exit_needs_the_exit_signal_to_still_exist_after_four_hours():
    b = book()
    go(b, T0)
    go(b, T0 + pd.Timedelta(hours=2), w=0.0)               # exit signal appears early ...
    go(b, T0 + pd.Timedelta(hours=4), w=1.0)               # ... but is gone again at 4h: no exit
    assert "1:BTC" in b.positions


def test_the_stop_loss_is_active_immediately_and_the_take_profit_takes_a_big_gain():
    b = book(); go(b, T0)
    go(b, T0 + pd.Timedelta(minutes=10), price=849.0)
    assert not b.positions and b.closed[-1]["reason"] == "sl"
    b2 = book(); go(b2, T0)
    go(b2, T0 + 2 * H, price=1299.0, c=candles([(T0.floor("1h") + H, 1400.0, 990.0)]))     # a candle's high is no price the bot can sell at
    assert "1:BTC" in b2.positions and not b2.closed
    go(b2, T0 + 2 * H + pd.Timedelta(minutes=1), price=1301.0)                             # the live price is at the take-profit (1300)
    assert not b2.positions and b2.closed[-1]["reason"] == "tp" and b2.closed[-1]["exit_price"] == 1301.0
    b3 = book(); go(b3, T0, w=-1.0)
    assert b3.positions["1:BTC"]["tp"] == pytest.approx(700)
    go(b3, T0 + pd.Timedelta(minutes=10), price=699.0)
    assert not b3.positions and b3.closed[-1]["reason"] == "tp"


def test_short_stop_loss():
    b = book(); go(b, T0, w=-1.0)
    assert b.positions["1:BTC"]["sl"] == pytest.approx(1150)
    go(b, T0 + pd.Timedelta(minutes=5), w=-1.0, price=1151.0)
    assert b.closed[-1]["reason"] == "sl" and b.closed[-1]["gross_pnl"] < 0


def test_a_closed_candle_that_touched_the_stop_closes_the_trade():
    b = book(); go(b, T0)
    c = candles([(T0.floor("1h") + H, 1400.0, 800.0)])          # (the entry hour itself: tests/test_p1_entry_candle.py)
    go(b, T0 + 2 * H, c=c)
    assert b.closed[-1]["reason"] == "sl"


def test_forced_close_at_24h_then_reentry_only_from_the_next_hour():
    b = book(); go(b, T0)
    go(b, T0 + pd.Timedelta(hours=23, minutes=59))
    assert "1:BTC" in b.positions
    t24 = T0 + pd.Timedelta(hours=24)
    go(b, t24)
    assert not b.positions and b.closed[-1]["reason"] == "time" and b.closed[-1]["hold_hours"] == pytest.approx(24.0)
    go(b, t24 + pd.Timedelta(minutes=20))                       # same clock hour as the exit: no re-entry yet
    assert not b.positions
    go(b, t24.floor("1h") + H)                                  # next hour: signal still on -> new trade
    assert "1:BTC" in b.positions and len(b.closed) == 1


def test_restart_does_not_duplicate_entries_or_forget_positions(tmp_path):
    b = book(tmp_path); go(b, T0)
    again = book(tmp_path)                                      # app restarted
    assert "1:BTC" in again.positions
    go(again, T0 + pd.Timedelta(minutes=3))
    assert len(again.positions) == 1 and len([e for e in again.events if e["kind"] == "entry"]) == 1


def test_restart_right_after_a_stop_loss_does_not_reopen_in_the_same_hour(tmp_path):
    b = book(tmp_path); go(b, T0)
    go(b, T0 + pd.Timedelta(minutes=5), price=800.0)
    assert not b.positions
    again = book(tmp_path)
    go(again, T0 + pd.Timedelta(minutes=10))
    assert not again.positions
    go(again, T0.floor("1h") + H)
    assert again.positions


def test_stop_loss_hit_while_the_app_was_off_is_applied_on_restart(tmp_path):
    b = book(tmp_path); go(b, T0)
    again = book(tmp_path)
    c = candles([(T0.floor("1h") + H, 1010.0, 700.0)])          # crashed through the stop while we were away
    go(again, T0 + pd.Timedelta(hours=3), c=c)
    assert again.closed[-1]["reason"] == "sl"


def test_max_hold_enforced_after_long_downtime(tmp_path):
    b = book(tmp_path); go(b, T0)
    again = book(tmp_path)
    go(again, T0 + pd.Timedelta(days=3))
    assert again.closed[-1]["reason"] == "time"


def test_no_new_entries_on_stale_data_or_missing_prices_but_exits_still_work():
    b = book()
    go(b, T0, fresh=False)
    assert not b.positions
    b.step(T0, [sig()], {"BTC": 1000.0}, {}, prices_ok=False)
    assert not b.positions
    go(b, T0)
    go(b, T0 + pd.Timedelta(hours=5), w=0.0, fresh=False)       # stale data is never a "signal off" ...
    assert "1:BTC" in b.positions
    go(b, T0 + pd.Timedelta(hours=5), w=0.0, fresh=False, price=849.0)        # ... and never holds up the stop-loss (or the 24h limit)
    assert not b.positions and b.closed[-1]["reason"] == "sl"
    b.step(T0 + 2 * H, [sig(error="boom")], {"BTC": 1000.0}, {})
    assert not b.positions


def test_atr_missing_means_no_entry():
    b = book(); go(b, T0, atr=float("nan"))
    assert not b.positions


def test_one_position_per_strategy_and_coin_but_strategies_are_independent():
    b = book()
    b.step(T0, [sig(1.0, sid=1), sig(-1.0, sid=2)], {"BTC": 1000.0}, {})
    assert set(b.positions) == {"1:BTC", "2:BTC"}               # tracked separately (the dashboard shows each one)
    b.step(T0 + pd.Timedelta(minutes=1), [sig(1.0, sid=1), sig(-1.0, sid=2)], {"BTC": 1000.0}, {})
    assert len(b.positions) == 2


def test_weights_split_the_reference_capital_and_cap_gross_exposure():
    b = book()
    s = Signal(9, "Top3", "4h", T0.floor("4h") - pd.Timedelta(hours=4), {"BTC": 1 / 3, "ETH": 1 / 3, "SOL": 1 / 3},
               {"BTC": 10.0, "ETH": 10.0, "SOL": 10.0}, True)
    b.step(T0, [s], {"BTC": 100.0, "ETH": 100.0, "SOL": 100.0}, {})
    assert sorted(p["notional"] for p in b.positions.values()) == pytest.approx([1000 / 3] * 3)
    b2 = book()
    s2 = Signal(10, "Pairs", "1d", T0, {"BTC": 0.9, "ETH": -0.9}, {"BTC": 10.0, "ETH": 10.0}, True)
    b2.step(T0, [s2], {"BTC": 100.0, "ETH": 100.0}, {})
    assert sum(p["notional"] for p in b2.positions.values()) == pytest.approx(1000.0)   # 1.8 gross scaled to 1.0


def test_pnl_includes_estimated_fees_and_slippage():
    b = book(); go(b, T0)
    go(b, T0 + pd.Timedelta(hours=24), price=1010.0)
    t = b.closed[-1]
    assert t["gross_pnl"] == pytest.approx(10.0)                                       # +1% of $1000
    assert t["net_pnl"] == pytest.approx(10.0 - 2 * 1000 * (0.0005 + 0.0002))          # fee 0.05% + slippage 0.02% per side


def test_existing_signals_can_be_ignored_until_a_new_one_appears():
    b = book(enter_existing=False)
    old = Signal(1, "S1", "1d", T0 - pd.Timedelta(days=10), {"BTC": 1.0}, {"BTC": 100.0}, True)
    b.step(T0, [old], {"BTC": 1000.0}, {})
    assert not b.positions
    new = Signal(1, "S1", "1d", T0.floor("1D") - pd.Timedelta(days=1) + pd.Timedelta(hours=24), {"BTC": 1.0}, {"BTC": 100.0}, True)
    b.step(T0 + pd.Timedelta(minutes=1), [new], {"BTC": 1000.0}, {})
    assert b.positions


def test_carry_is_tracked_for_timing_without_price_levels():
    b = book()
    carry = lambda w: proven(4, "Carry", "1d", {"BTC": w}, {}, T0, {"BTC": 0.5}, carry=True)                      # noqa: E731
    b.step(T0, [carry(0.5)], {"BTC": 1000.0}, {})
    p = b.positions["4:BTC"]
    assert p["side"] == "carry" and p["sl"] is None
    b.step(T0 + pd.Timedelta(hours=2), [carry(0.0)], {"BTC": 5000.0}, {})
    assert "4:BTC" in b.positions                                                       # price moves never close a carry; 4h lock applies
    b.step(T0 + pd.Timedelta(hours=4), [carry(0.0)], {"BTC": 5000.0}, {})
    assert not b.positions


def test_damaged_state_file_is_kept_aside_not_overwritten(tmp_path):
    (tmp_path / "s.json").write_text("{ not json")
    b = book(tmp_path)
    assert not b.positions and (tmp_path / "s.damaged").exists()


def test_state_is_written_atomically_and_is_valid_json(tmp_path):
    b = book(tmp_path); go(b, T0)
    assert not (tmp_path / "s.tmp").exists()
    s = json.loads((tmp_path / "s.json").read_text())
    assert "1:BTC" in s["positions"] and s["processed"]


# ====================================================================== after an exit decided by Claude
def at(b, now, candle_open, tf="1d", w=1.0):
    """One evaluation with the signal of the candle that opened at `candle_open`."""
    b.step(now, [proven(1, "S1", tf, {"BTC": w}, {"BTC": 100.0}, candle_open)], {"BTC": 1000.0}, {}, prices_ok=True)


@pytest.mark.parametrize("tf, hours", [("4h", 4), ("1d", 24)])
def test_after_claudes_exit_the_trade_waits_for_the_strategys_next_candle(tmp_path, tf, hours):
    step = pd.Timedelta(hours=hours)
    old = T0.floor(step) - step                                 # the newest closed candle at T0
    b = book(tmp_path)
    at(b, T0, old, tf)
    assert b.close_by_decision("1:BTC", T0 + pd.Timedelta(minutes=20), 990.0, "ai") and not b.positions
    at(b, T0.floor("1h") + H, old, tf)                          # the next hour, the same candle: the signal Claude has just judged
    assert not b.positions
    b = book(tmp_path)                                          # a restart does not forget it
    at(b, old + 2 * step - pd.Timedelta(seconds=1), old, tf)
    assert not b.positions
    at(b, old + 2 * step + pd.Timedelta(minutes=1), old + step, tf)
    assert "1:BTC" in b.positions                               # a candle closed after the exit and the strategy still wants the trade


def test_the_wait_belongs_to_that_trade_and_to_claudes_exits_only():
    b = book()
    old = T0.floor("1D") - pd.Timedelta(days=1)
    at(b, T0, old)
    assert b.close_by_person("1:BTC", T0 + pd.Timedelta(minutes=20), 990.0)
    at(b, T0.floor("1h") + H, old)
    assert "1:BTC" in b.positions                               # a person's close: from the next hour, as after a stop-loss
    assert b.close_by_decision("1:BTC", T0.floor("1h") + H + pd.Timedelta(minutes=5), 990.0, "ai")
    later = T0.floor("1h") + 3 * H
    b.step(later, [sig(1.0, sid=2)], {"BTC": 1000.0}, {}, prices_ok=True)
    assert set(b.positions) == {"2:BTC"}                        # another strategy on the same coin is not held back
