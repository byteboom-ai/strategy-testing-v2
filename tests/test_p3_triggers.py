"""Phase 3 triggers: every rule just below and just above its threshold, long and short; one record per event; cooldown and queue.

LOG ONLY: the manager has no exchange client at all, so these tests cannot send anything. What they check is what gets written.
"""
import pandas as pd
import pytest

from src.live import manage_indicators as mi
from src.live import triggers as tg
from src.live.settings import LiveSettings, ManageConfig, load_config
from src.live.venue import PRODUCTION, VenuePrices, WrongVenue
from tests.p3_helpers import FILL, H, MIN, SEC, T1, TID, Minutes, at, candles, ind, manager, minutes, px, records, reasons, trade

SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
EPS = 1e-6


def look(m, now, t, price, c1h=None, ok=True):
    m.step(now, [t] if t else [], px(price), ok, c1h)
    return m.store.trades[TID]


def quiet(monkeypatch, **kw):
    """The hourly indicators say: nothing special (so only the rule under test can fire)."""
    box = dict(kw)
    monkeypatch.setattr(mi, "snapshot", lambda df, now, n: dict(box["ind"]) if box.get("ind") else dict(ready=False, why="test"))
    return box


# ====================================================================== profit milestones
@SIDES
def test_each_milestone_is_recorded_once_when_the_profit_first_reaches_it(tmp_path, d):
    m, t = manager(tmp_path, cooldown_minutes=0, pullback_without_atr=0.5), trade(d)
    look(m, T1, t, at(d, 100, 0.0099))
    assert records(tmp_path) == []                                              # +0.99%: not yet
    look(m, T1 + 20 * SEC, t, at(d, 100, 0.01 + EPS))
    look(m, T1 + 40 * SEC, t, at(d, 100, 0.015))                                # still above +1%: nothing new
    look(m, T1 + 60 * SEC, t, at(d, 100, 0.005))                                # falls back under it ...
    look(m, T1 + 80 * SEC, t, at(d, 100, 0.012))                                # ... and reaches it again: it was recorded the FIRST time only
    look(m, T1 + 100 * SEC, t, at(d, 100, 0.02 + EPS))
    look(m, T1 + 120 * SEC, t, at(d, 100, 0.03 + EPS))
    look(m, T1 + 140 * SEC, t, at(d, 100, 0.05))
    ms = records(tmp_path, "milestone")
    assert [r["milestone"] for r in ms] == ["M1", "M2", "M3"] and all(r["evidence"] == "observed" and "label" not in r for r in ms)
    assert ms[0]["price"] == pytest.approx(at(d, 100, 0.01 + EPS)) and ms[0]["profit"] == pytest.approx(0.01, abs=1e-5) and ms[0]["side"] == ("long" if d > 0 else "short")
    assert reasons(tmp_path) == [["M1"], ["M2"], ["M3"]]
    assert all(r["action"].startswith("none") for r in records(tmp_path, "trigger"))


@SIDES
def test_a_jump_past_all_three_records_all_three_in_one_trigger(tmp_path, d):
    m, t = manager(tmp_path), trade(d)
    look(m, T1, t, at(d, 100, 0.031))
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1", "M2", "M3"] and reasons(tmp_path) == [["M1", "M2", "M3"]]
    st = look(m, T1 + 30 * MIN, t, at(d, 100, 0.04))
    assert len(records(tmp_path)) == 4 and st["max_profit_observed"] == pytest.approx(0.04)


@SIDES
def test_profit_is_counted_in_the_trades_favour_only(tmp_path, d):
    m, t = manager(tmp_path, stop_distance_left=0.01), trade(d)
    look(m, T1, t, at(d, 100, -0.035))                                          # 3.5% the WRONG way is not a milestone
    assert records(tmp_path, "milestone") == []


def test_a_closed_trade_records_nothing_more(tmp_path):
    m, t = manager(tmp_path, cooldown_minutes=0), trade()
    look(m, T1, t, 100.5)
    st = look(m, T1 + 20 * SEC, None, 103.5)                                    # the trade is gone from the open trades
    assert st["closed"] and records(tmp_path) == [] and m.view()["trades"] == []
    look(m, T1 + 40 * SEC, None, 110.0)
    assert records(tmp_path) == []


def test_the_picture_of_a_trigger_holds_the_position_the_tracking_and_the_reasons(tmp_path, monkeypatch):
    c1h = {"BTC": candles([100.0] * 100, FILL.floor("1h"))}
    quiet(monkeypatch, ind=ind(FILL.floor("1h") - H))
    m, t = manager(tmp_path, recent_candles=5), trade(sl=97.0)
    look(m, T1, t, 100.4, c1h)
    look(m, T1 + 20 * SEC, t, 101.6, c1h)
    look(m, T1 + 40 * SEC, t, 101.2, c1h)
    (g,) = records(tmp_path, "trigger")
    p = g["picture"]
    assert g["id"] == f"{TID}:T1" and g["reasons"][0]["type"] == "milestone" and g["reasons"][0]["evidence"] == "observed"
    assert p["position"] == dict(trade=TID, strategy_coin="1:BTC", side="long", qty="0.003", entry_price=100.0, fill_time=FILL.isoformat(),
                                 hours_held=pytest.approx(40 / 3600, abs=1e-3), stop=97.0, stop_confirmed=True, stop_recorded=97.0,
                                 stop_at_entry=97.0, take_profit=None)
    o = p["observed"]
    assert o["price"] == 101.6 and o["profit"] == pytest.approx(0.016) and o["best_price"] == 101.6 and o["distance_to_stop"] == pytest.approx(4.6 / 101.6, abs=1e-6)
    assert o["pullback_from_best"] == 0 and "DEMO" in o["source"] and p["indicators"]["ready"] and len(p["recent_candles"]["rows"]) == 5
    assert "production" in p["recent_candles"]["source"] and p["milestones"]["M1"]["evidence"] == "observed" and p["label"] is None
    st = m.store.trades[TID]
    assert st["best_observed"] == 101.6 and st["max_profit_observed"] == pytest.approx(0.016)       # the later, lower price changed neither


# ====================================================================== 1-minute candles: "possible", never a fill
def spike(d, profit, when=FILL.floor("1min") + MIN):
    hi = at(d, 100, profit)
    return minutes({when: (max(hi, 100.1), min(hi, 99.9))})


@SIDES
def test_a_milestone_seen_only_by_a_candle_is_possible_and_carries_no_price_or_profit(tmp_path, d):
    f = Minutes(spike(d, 0.011))
    m, t = manager(tmp_path, f), trade(d)
    look(m, T1, t, 100.0)
    st = look(m, FILL.floor("1min") + 2 * MIN + SEC, t, at(d, 100, 0.002))
    (r,) = records(tmp_path, "milestone")
    assert r["milestone"] == "M1" and r["evidence"] == "possible" and r["note"] == tg.CANDLE_NOTE
    assert r["candle"] == {"time": (FILL.floor("1min") + MIN).isoformat(), "high" if d > 0 else "low": pytest.approx(at(d, 100, 0.011))}
    assert "price" not in r and "profit" not in r
    assert st["max_profit_observed"] == pytest.approx(0.002) and st["best_observed"] == pytest.approx(at(d, 100, 0.002))      # observed numbers stay observed
    assert st["candle_extreme"] == pytest.approx(at(d, 100, 0.011))
    g = records(tmp_path, "trigger")[0]
    assert g["reasons"][0]["evidence"] == "possible" and g["picture"]["observed"]["max_profit"] == pytest.approx(0.002)
    assert g["picture"]["possible"]["extreme_price"] == pytest.approx(at(d, 100, 0.011)) and "Not a fill" in g["picture"]["possible"]["note"]


@SIDES
def test_just_under_the_level_a_candle_records_nothing(tmp_path, d):
    m, t = manager(tmp_path, Minutes(spike(d, 0.00999))), trade(d)
    look(m, T1, t, 100.0)
    look(m, T1 + 3 * MIN, t, 100.0)
    assert records(tmp_path) == []


@SIDES
def test_the_minute_of_the_fill_is_never_used(tmp_path, d):
    f = Minutes(spike(d, 0.05, FILL.floor("1min")))                             # a huge move in the minute the order filled: partly BEFORE the entry
    m, t = manager(tmp_path, f), trade(d)
    look(m, T1, t, 100.0)
    st = look(m, T1 + 5 * MIN, t, 100.0)
    assert records(tmp_path) == [] and st["candle_extreme"] is None and all(start > FILL.floor("1min") for _, start in f.calls)


def test_a_candle_that_has_not_closed_is_not_used(tmp_path):
    when = FILL.floor("1min") + 3 * MIN
    m, t = manager(tmp_path, Minutes(spike(1, 0.02, when))), trade()
    look(m, T1, t, 100.0)
    look(m, when + 59 * SEC, t, 100.0)
    assert records(tmp_path) == []
    look(m, when + 61 * SEC, t, 100.0)
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1", "M2"]


@SIDES
def test_candle_first_then_observed_is_one_record_that_stays_possible(tmp_path, d):
    m, t = manager(tmp_path, Minutes(spike(d, 0.011)), cooldown_minutes=0), trade(d)
    look(m, T1, t, 100.0)
    look(m, T1 + 2 * MIN, t, 100.0)
    st = look(m, T1 + 3 * MIN, t, at(d, 100, 0.012))                            # now the price itself is seen there
    look(m, T1 + 4 * MIN, t, at(d, 100, 0.013))
    (r,) = records(tmp_path, "milestone")
    assert r["evidence"] == "possible" and st["milestones"]["M1"]["evidence"] == "possible"          # not upgraded
    (n,) = records(tmp_path, "note")
    assert n["id"] == f"{TID}:M1:observed" and n["observed_later"]["price"] == pytest.approx(at(d, 100, 0.012)) and n["observed_later"]["at"] == (T1 + 3 * MIN).isoformat()
    assert reasons(tmp_path) == [["M1"]]                                        # one trigger: the sighting made no second one


@SIDES
def test_observed_first_then_the_candle_adds_nothing(tmp_path, d):
    m, t = manager(tmp_path, Minutes(spike(d, 0.012)), cooldown_minutes=0, pullback_without_atr=0.5), trade(d)
    look(m, T1, t, at(d, 100, 0.011))
    st = look(m, T1 + 3 * MIN, t, at(d, 100, 0.011))
    assert [r["evidence"] for r in records(tmp_path, "milestone")] == ["observed"] and len(records(tmp_path)) == 2
    assert "observed_later" not in st["milestones"]["M1"]


def test_every_minute_candle_is_processed_once(tmp_path):
    a, b = FILL.floor("1min") + MIN, FILL.floor("1min") + 2 * MIN
    f = Minutes(minutes({a: (100.2, 99.8), b: (100.3, 99.9)}))
    m, t = manager(tmp_path, f, cooldown_minutes=0), trade()
    look(m, T1, t, 100.0)
    st = look(m, b + MIN + SEC, t, 100.0)
    assert st["minute_done"] == b.isoformat() and st["candle_extreme"] == 100.3
    f.df = minutes({a: (150.0, 99.8), b: (150.0, 99.9)})                        # if they were read again they would now show +50%
    n = len(f.calls)
    look(m, b + MIN + 21 * SEC, t, 100.0)                                       # no new candle has closed: not even asked
    assert len(f.calls) == n
    look(m, b + 2 * MIN + SEC, t, 100.0)
    assert f.calls[-1][1] == b + MIN and records(tmp_path) == [] and st["candle_extreme"] == 100.3


def test_a_failed_or_slow_candle_request_skips_this_cycle_and_is_asked_again(tmp_path):
    f = Minutes(spike(1, 0.011))
    m, t = manager(tmp_path, f, cooldown_minutes=0), trade()
    look(m, T1, t, 100.0)
    f.fail = TimeoutError("timed out")
    st = look(m, T1 + 3 * MIN, t, 101.5)                                        # the 20-second price still does its work in the same cycle
    assert "TimeoutError" in m.minute_error and m.view()["minute_candles_error"] and st["minute_done"] == FILL.floor("1min").isoformat()
    assert [r["evidence"] for r in records(tmp_path, "milestone")] == ["observed"]
    f.fail = None
    look(m, T1 + 4 * MIN, t, 100.0)
    assert m.minute_error == "" and f.calls[-1][1] == FILL.floor("1min") + MIN and st["candle_extreme"] == pytest.approx(101.1)


def test_the_candle_check_stops_asking_when_its_time_is_used_up(tmp_path, monkeypatch):
    clock = iter([0.0, 0.0, 1.0, 7.0, 99.0])
    monkeypatch.setattr(tg.time, "monotonic", lambda: next(clock))
    f = Minutes()
    m = manager(tmp_path, f)
    ts = [trade(tid=f"E-{i}-{c}-L-26122210-V2", key=f"{i}:{c}", coin=c) for i, c in enumerate(("BTC", "ETH", "SOL"), 1)]
    m.step(T1, ts, px(100.0), True, None)
    m.step(T1 + 3 * MIN, ts, px(100.0), True, None)
    assert [c for c, _ in f.calls] == ["BTC"] and "out of time" in m.minute_error


def test_without_minute_candles_nothing_is_fetched(tmp_path):
    f = Minutes(spike(1, 0.02))
    m, t = manager(tmp_path, f, minute_candles=False), trade()
    look(m, T1, t, 100.0)
    look(m, T1 + 5 * MIN, t, 100.0)
    assert f.calls == [] and records(tmp_path) == []


# ====================================================================== sharp pullback
@SIDES
def test_pullback_from_the_best_price_just_under_and_just_over_the_limit(tmp_path, d):
    m, t = manager(tmp_path, cooldown_minutes=0, milestones=(0.2,)), trade(d)          # no indicators: the limit is pullback_without_atr = 1%
    best = at(d, 100, 0.005)
    look(m, T1, t, best)
    look(m, T1 + 20 * SEC, t, best * (1 - d * 0.0099))
    assert records(tmp_path) == []
    look(m, T1 + 40 * SEC, t, best * (1 - d * 0.0101))
    (g,) = records(tmp_path, "trigger")
    (r,) = g["reasons"]
    assert r["type"] == "sharp_pullback" and r["evidence"] == "observed" and r["best_price"] == pytest.approx(best) and r["pullback"] == pytest.approx(0.0101, abs=1e-6)
    look(m, T1 + 60 * SEC, t, best * (1 - d * 0.02))                             # deeper, same best price: the same event
    assert len(records(tmp_path)) == 1
    look(m, T1 + 80 * SEC, t, best * (1 + d * 0.004))                            # a NEW best price ...
    look(m, T1 + 100 * SEC, t, best * (1 + d * 0.004) * (1 - d * 0.011))         # ... and a new pullback from it
    assert [x[0].split(":")[0] for x in reasons(tmp_path)] == ["PULLBACK", "PULLBACK"] and len({r["id"] for g in records(tmp_path) for r in g["reasons"]}) == 2


@SIDES
def test_the_pullback_limit_follows_atr_and_never_goes_under_the_minimum(tmp_path, monkeypatch, d):
    box = quiet(monkeypatch, ind=ind(FILL.floor("1h") - H, atr_pct=0.02))       # 1 x ATR = 2%
    m, t = manager(tmp_path, cooldown_minutes=0, milestones=(0.2,)), trade(d, sl=100 * (1 - d * 0.2))
    c1h = {"BTC": None}
    look(m, T1, t, 100.0, c1h)
    look(m, T1 + 20 * SEC, t, 100 * (1 - d * 0.0199), c1h)
    assert records(tmp_path) == []
    look(m, T1 + 40 * SEC, t, 100 * (1 - d * 0.0201), c1h)
    assert reasons(tmp_path) == [["PULLBACK:1"]] and records(tmp_path)[0]["reasons"][0]["limit"] == pytest.approx(0.02)
    box["ind"] = ind(FILL.floor("1h") - H, atr_pct=0.001)                        # a very quiet market: the minimum (0.5%) decides, not 0.1%
    look(m, T1 + 60 * SEC, t, 105.0 if d > 0 else 95.0, c1h)
    best = m.store.trades[TID]["best_observed"]
    look(m, T1 + 80 * SEC, t, best * (1 - d * 0.0049), c1h)
    assert len(records(tmp_path)) == 1
    look(m, T1 + 100 * SEC, t, best * (1 - d * 0.0051), c1h)
    assert len(records(tmp_path)) == 2


@SIDES
def test_a_pullback_seen_only_by_a_candle_is_possible_and_not_repeated_by_the_price(tmp_path, d):
    a = FILL.floor("1min") + MIN
    worst = 100 * (1 - d * 0.012)
    f = Minutes(minutes({a: (max(100.05, worst), min(99.95, worst))}))
    m, t = manager(tmp_path, f, cooldown_minutes=0, milestones=(0.2,)), trade(d, sl=100 * (1 - d * 0.2))
    look(m, T1, t, 100.0)
    look(m, a + MIN + SEC, t, 100.0)
    (g,) = records(tmp_path, "trigger")
    (r,) = g["reasons"]
    assert r["type"] == "sharp_pullback" and r["evidence"] == "possible" and r["candle"]["time"] == a.isoformat() and "pullback" not in r and "price" not in r
    look(m, a + MIN + 21 * SEC, t, 100 * (1 - d * 0.013))                       # the price is then really seen down there: same best price, same event
    assert len(records(tmp_path)) == 1


def test_high_and_low_of_the_same_candle_are_not_put_in_an_order(tmp_path):
    a = FILL.floor("1min") + MIN
    m, t = manager(tmp_path, Minutes(minutes({a: (103.0, 100.0)})), milestones=(0.2,)), trade(sl=80.0)
    look(m, T1, t, 100.0)
    look(m, a + MIN + SEC, t, 101.5)
    assert records(tmp_path) == []          # 103 -> 100 would be a 2.9% pullback, but nobody knows the high came first


def test_a_best_price_seen_while_a_candle_was_running_is_not_compared_with_that_candles_low(tmp_path):
    a = FILL.floor("1min") + MIN
    m, t = manager(tmp_path, Minutes(minutes({a: (101.6, 100.0)})), milestones=(0.2,)), trade(sl=80.0)
    look(m, T1, t, 100.0)
    look(m, a + 30 * SEC, t, 101.5)                                             # a new best, half-way through that minute
    look(m, a + MIN + SEC, t, 101.5)
    assert records(tmp_path) == []          # the low of 100.0 may have come BEFORE 101.5 was reached: that is no pullback anybody saw
    look(m, a + MIN + 21 * SEC, t, 100.3)                                       # a fall that is really seen does count
    assert reasons(tmp_path) == [["PULLBACK:3"]] and records(tmp_path)[0]["reasons"][0]["evidence"] == "observed"


def test_an_exchange_that_also_returns_the_fill_minute_does_not_get_it_used(tmp_path):
    class Sloppy(Minutes):
        def __call__(self, coin, start, now):
            self.calls.append((coin, start))
            return self.df[self.df.index + MIN <= now]                          # ignores the start time it was asked for
    m, t = manager(tmp_path, Sloppy(spike(1, 0.05, FILL.floor("1min")))), trade()
    look(m, T1, t, 100.0)
    st = look(m, T1 + 5 * MIN, t, 100.0)
    assert records(tmp_path) == [] and st["candle_extreme"] is None


# ====================================================================== distance to the stop
@SIDES
def test_distance_to_the_stop_nearly_used_up(tmp_path, d):
    m, t = manager(tmp_path, cooldown_minutes=0, pullback_without_atr=0.5), trade(d, sl=100 * (1 - d * 0.04))      # 4.0 to the stop; 25% of it = 1.0
    look(m, T1, t, 100.0)
    look(m, T1 + 20 * SEC, t, 100 - d * 2.99)
    assert records(tmp_path) == []
    look(m, T1 + 40 * SEC, t, 100 - d * 3.01)
    (g,) = records(tmp_path, "trigger")
    (r,) = g["reasons"]
    assert r["type"] == "near_stop" and r["evidence"] == "observed" and r["stop"] == pytest.approx(100 - d * 4) and r["distance_left"] == pytest.approx(0.0099, abs=1e-6)
    assert g["picture"]["observed"]["distance_to_stop"] == pytest.approx(0.99 / (100 - d * 3.01), abs=1e-6)
    look(m, T1 + 60 * SEC, t, 100 - d * 3.5)
    look(m, T1 + 80 * SEC, t, 100.0)
    look(m, T1 + 100 * SEC, t, 100 - d * 3.2)
    assert len(records(tmp_path)) == 1                                           # once per stop price


def test_a_trade_without_a_stop_price_is_tracked_but_has_no_stop_distance(tmp_path):
    m, t = manager(tmp_path), dict(trade(), sl=None)
    st = look(m, T1, t, 100.2)
    assert st["sl0"] is None and st["best_observed"] == 100.2 and records(tmp_path) == []
    st = look(m, T1 + 20 * SEC, dict(t, sl=96.0), 100.2)
    assert st["sl0"] == 96.0


# ====================================================================== completed 1h candles
HOUR1 = FILL.floor("1h") + H             # the first candle that lies completely after the fill


def hourly(m, t, box, candle, **kw):
    box["ind"] = ind(candle, **kw)
    return look(m, pd.Timestamp(candle) + H + 10 * SEC, t, 100.0, {"BTC": None})


@SIDES
def test_momentum_needs_two_directional_conditions_on_one_candle(tmp_path, monkeypatch, d):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade(d)
    look(m, T1, t, 100.0)
    hourly(m, t, box, HOUR1, cross=dict(rsi=-d))
    assert records(tmp_path) == []                                              # one condition: not enough
    hourly(m, t, box, HOUR1 + H, cross=dict(rsi=d, macd=d, roc=d, ema=d))
    assert records(tmp_path) == []                                              # four conditions, but in the trade's FAVOUR
    hourly(m, t, box, HOUR1 + 2 * H, cross=dict(macd=-d, ema=-d), adx=12.0, adx_trend="falling")
    (g,) = records(tmp_path, "trigger")
    (r,) = g["reasons"]
    assert r["type"] == "momentum_weakening" and r["evidence"] == "indicator" and r["conditions"] == ["macd", "ema"] and r["candle"] == (HOUR1 + 2 * H).isoformat()
    assert r["adx_context"] == dict(adx=12.0, trend="falling")


@SIDES
def test_a_weak_adx_alone_is_never_a_trigger(tmp_path, monkeypatch, d):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade(d)
    look(m, T1, t, 100.0)
    hourly(m, t, box, HOUR1, adx=4.0, adx_change_3=-25.0, adx_trend="falling")
    hourly(m, t, box, HOUR1 + H, adx=4.0, adx_change_3=-25.0, adx_trend="falling", cross=dict(roc=-d))
    assert records(tmp_path) == []


def test_one_candle_is_judged_once(tmp_path, monkeypatch):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade()
    look(m, T1, t, 100.0)
    hourly(m, t, box, HOUR1, cross=dict(rsi=-1, macd=-1))
    for k in range(1, 6):
        look(m, HOUR1 + H + 10 * SEC + k * 20 * SEC, t, 100.0, {"BTC": None})
    assert reasons(tmp_path) == [[f"MOMENTUM:{HOUR1.isoformat()}"]]


def test_a_candle_that_closed_before_the_fill_is_not_judged(tmp_path, monkeypatch):
    box = quiet(monkeypatch, ind=ind(FILL.floor("1h") - H, cross=dict(rsi=-1, macd=-1, roc=-1, ema=-1), atr_vs_average=5.0, candle_move=-0.2))
    m, t = manager(tmp_path), trade()
    look(m, T1, t, 100.0, {"BTC": None})
    assert records(tmp_path) == [] and box


@SIDES
def test_sharp_adverse_candle_just_under_and_over_one_atr(tmp_path, monkeypatch, d):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade(d)
    look(m, T1, t, 100.0)
    hourly(m, t, box, HOUR1, candle_move=-d * 0.0099, atr_pct=0.01)
    hourly(m, t, box, HOUR1 + H, candle_move=d * 0.05, atr_pct=0.01)             # a big candle in the trade's favour
    assert records(tmp_path) == []
    hourly(m, t, box, HOUR1 + 2 * H, candle_move=-d * 0.0101, atr_pct=0.01)
    (g,) = records(tmp_path, "trigger")
    assert g["reasons"][0]["type"] == "sharp_adverse_move" and g["reasons"][0]["candle_move"] == pytest.approx(-d * 0.0101)


def test_the_candle_the_trade_was_opened_in_is_not_an_adverse_candle(tmp_path, monkeypatch):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade()
    look(m, T1, t, 100.0)
    hourly(m, t, box, FILL.floor("1h"), candle_move=-0.05, atr_pct=0.01)         # part of that fall happened before the entry
    assert records(tmp_path) == []


def test_unusual_volatility_fires_when_it_starts_not_every_hour(tmp_path, monkeypatch):
    box = quiet(monkeypatch)
    m, t = manager(tmp_path, cooldown_minutes=0), trade()
    look(m, T1, t, 100.0)
    hourly(m, t, box, HOUR1, atr_vs_average=1.79)
    assert records(tmp_path) == []
    hourly(m, t, box, HOUR1 + H, atr_vs_average=1.81)
    hourly(m, t, box, HOUR1 + 2 * H, atr_vs_average=2.5)                         # still high: the same event
    assert reasons(tmp_path) == [[f"VOLATILITY:{(HOUR1 + H).isoformat()}"]]
    hourly(m, t, box, HOUR1 + 3 * H, atr_vs_average=1.0)
    hourly(m, t, box, HOUR1 + 4 * H, atr_vs_average=1.9)                         # calm, then high again: a new event
    assert len(records(tmp_path)) == 2
    hourly(m, t, box, HOUR1 + 5 * H, atr_vs_average=None)                        # no average yet: no claim
    assert len(records(tmp_path)) == 2


def test_real_candles_a_hard_fall_after_a_steady_rise_triggers_momentum_for_a_long_only(tmp_path):
    import numpy as np
    c = 100 + 0.2 * np.arange(120)
    c[-1] -= 6.0
    c1h = {"BTC": candles(c, HOUR1 + H)}
    for d, want in ((1, True), (-1, False)):
        m, t = manager(tmp_path / str(d), cooldown_minutes=0, milestones=(0.5,), pullback_without_atr=0.4), trade(d, sl=100 * (1 - d * 0.3))
        m.step(T1, [t], px(100.0), True, None)
        m.step(HOUR1 + H + 10 * SEC, [t], px(100.0), True, c1h)
        kinds = [r["type"] for g in records(tmp_path / str(d), "trigger") for r in g["reasons"]]
        assert ("momentum_weakening" in kinds) is want and ("sharp_adverse_move" in kinds) is want


# ====================================================================== the fast triggers do not need the hourly indicators
@pytest.mark.parametrize("breakage", ["raises", "stale", "missing"])
def test_price_triggers_work_while_the_indicators_are_not_available(tmp_path, monkeypatch, breakage):
    if breakage == "raises":
        monkeypatch.setattr(mi, "snapshot", lambda *a: 1 / 0)
    m, t = manager(tmp_path, cooldown_minutes=0), trade()
    m.step(T1, [t], px(101.2), True, {"BTC": candles([100.0] * 100, FILL)} if breakage != "missing" else {}, candles_ok=breakage != "stale")
    (g,) = records(tmp_path, "trigger")
    assert g["reasons"][0]["milestone"] == "M1" and g["picture"]["indicators"]["ready"] is False and g["picture"]["recent_candles"]["rows"] == []
    assert g["picture"]["indicators"]["why"] and (breakage != "raises" or any("indicators failed" in w for w in m.warnings))


def test_without_a_current_demo_price_nothing_is_observed(tmp_path):
    m, t = manager(tmp_path), trade()
    st = look(m, T1, t, 105.0, ok=False)                                        # the demo price is stale: it is not used
    assert st["best_observed"] is None and records(tmp_path) == []
    m.step(T1 + 20 * SEC, [t], px(105.0, coin="ETH"), True, None)               # no price for this coin
    assert st["best_observed"] is None and records(tmp_path) == []


def test_production_prices_are_refused(tmp_path):
    m = manager(tmp_path)
    with pytest.raises(WrongVenue):
        m.step(T1, [trade()], VenuePrices(PRODUCTION, {"BTC": 105.0}), True, None)
    assert m.store.trades == {} and not (tmp_path / "state").exists()


# ====================================================================== cooldown and queue
def test_two_events_inside_the_cooldown_make_one_trigger_and_nothing_is_dropped(tmp_path):
    m, t = manager(tmp_path), trade(sl=90.0)                                    # cooldown 15 minutes
    look(m, T1, t, 101.1)
    assert reasons(tmp_path) == [["M1"]]
    look(m, T1 + 2 * MIN, t, 102.1)                                             # +2% two minutes later: recorded now, evaluated later
    look(m, T1 + 4 * MIN, t, 100.9)                                             # and a pullback
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1", "M2"] and len(records(tmp_path, "trigger")) == 1
    assert m.view()["trades"][0]["waiting"] == 2
    look(m, T1 + 15 * MIN - SEC, t, 100.9)
    assert len(records(tmp_path, "trigger")) == 1
    look(m, T1 + 15 * MIN, t, 100.9)
    g = records(tmp_path, "trigger")[1]
    assert [r["id"].split(":", 1)[1] for r in g["reasons"]] == ["M2", "PULLBACK:2"] and g["reasons"][0]["at"] == (T1 + 2 * MIN).isoformat()
    assert g["seq"] == 2 and g["time"] == (T1 + 15 * MIN).isoformat() and m.view()["trades"][0]["waiting"] == 0
    look(m, T1 + 40 * MIN, t, 100.9)
    assert len(records(tmp_path, "trigger")) == 2


def test_a_queued_milestone_survives_a_restart_during_the_cooldown(tmp_path):
    m, t = manager(tmp_path), trade(sl=90.0)
    look(m, T1, t, 101.1)
    look(m, T1 + 2 * MIN, t, 102.1)
    m2 = manager(tmp_path)
    look(m2, T1 + 16 * MIN, t, 101.5)
    assert reasons(tmp_path) == [["M1"], ["M2"]] and [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1", "M2"]


def test_two_trades_on_one_coin_are_tracked_apart(tmp_path):
    a, b = trade(), trade(-1, entry=101.0, tid="E-2-BTC-S-26122210-V2", key="2:BTC")
    f = Minutes()
    m = manager(tmp_path, f)
    m.step(T1, [a, b], px(100.0), True, None)
    m.step(T1 + 3 * MIN, [a, b], px(99.9), True, None)
    assert [c for c, _ in f.calls] == ["BTC"]                                    # one request per coin, not per trade
    assert reasons(tmp_path) == [["M1"]] and records(tmp_path, "trigger")[0]["trade"] == b["id"]
    assert m.store.trades[a["id"]]["best_observed"] == 100.0 and m.store.trades[b["id"]]["best_observed"] == 99.9


# ====================================================================== switch and settings
def test_switched_off_it_does_nothing_at_all(tmp_path):
    f = Minutes(spike(1, 0.05))
    m = manager(tmp_path, f, enabled=False)
    m.step(T1, [trade()], px(110.0), True, None)
    m.step(T1 + 5 * MIN, [trade()], px(110.0), True, None)
    assert f.calls == [] and m.store.trades == {} and not (tmp_path / "state").exists() and m.view()["enabled"] is False


def test_the_shipped_config_is_valid_and_equals_the_built_in_defaults():
    assert ManageConfig.from_config(load_config()["manage"]) == ManageConfig() == LiveSettings().manage
    assert ManageConfig.from_config(None) == ManageConfig()


@pytest.mark.parametrize("bad", [
    dict(milestones=[0.02, 0.01]), dict(milestones=[]), dict(milestones=[0.01, 0.01]), dict(milestones=[1, 2, 3]), dict(milestones="1%"),
    dict(cooldown_minutes=-1), dict(cooldown_minutes="15"), dict(pullback_atr=0), dict(pullback_min=0.9), dict(stop_distance_left=1.0),
    dict(atr_spike=1.0), dict(atr_average_candles=2.5), dict(momentum_needed=5), dict(momentum_needed=0), dict(enabled="yes"),
    dict(minute_candles=1), dict(minute_timeout_seconds=0), dict(recent_candles=0), dict(adverse_atr=True), dict(take_profit=0.05),
])
def test_a_wrong_setting_stops_the_start_with_a_clear_message(bad):
    with pytest.raises(ValueError, match=r"config \[manage\]"):
        ManageConfig.from_config(bad)


def test_trades_are_copied_out_of_the_executor_records_and_only_open_ones():
    leg = dict(key="1:BTC", coin="BTC", dir=-1, ids=dict(E=TID), state="OPEN", qty="0.004", remaining="0.003", entry_price=45010.0,
               fill_time=FILL.isoformat(), sl_price="45685.2", protect=dict(S="NEW"))
    legs = {"1:BTC": leg, "2:BTC": dict(leg, state="CLOSING"), "3:BTC": dict(leg, state="PLANNED", entry_price=0.0), "4:BTC": dict(leg, fill_time=None),
            "5:BTC": dict(leg, sl_price=None, ids=dict(E="E-5"))}
    before = repr(legs)
    out = tg.trades_from_legs(legs)
    base = dict(key="1:BTC", coin="BTC", dir=-1, qty="0.003", entry_price=45010.0, fill_time=FILL.isoformat(), tp=None,
                qty_filled="0.004", entry_fee=None, funding=0.0, stop_id=None, entry_time=None)            # Phase 5 fields: what the records do not hold stays None
    assert out == [dict(base, id=TID, sl=45685.2, stop_confirmed=True), dict(base, id="E-5", sl=None, stop_confirmed=False)]
    full = tg.trades_from_legs({"1:BTC": dict(leg, ids=dict(E=TID, S="S" + TID[1:]), entry_fee=0.09, funding=-0.02)})[0]
    assert (full["stop_id"], full["entry_fee"], full["funding"]) == ("S" + TID[1:], 0.09, -0.02)
    assert repr(legs) == before


def test_the_minute_request_is_a_public_demo_mark_price_request_and_drops_the_forming_candle():
    asked = []

    class Client:
        def public(self, venue, path, params=None):
            asked.append((venue, path, params))
            t0 = int((FILL.floor("1min")).timestamp() * 1000)
            return [[t0 + k * 60_000, "100", str(101 + k), "99", "100", "0"] for k in range(3)]
    df = tg.minute_fetcher(Client())("BTC", FILL.floor("1min"), FILL.floor("1min") + 2 * MIN + 30 * SEC)
    assert asked == [("futures", "/fapi/v1/markPriceKlines", dict(symbol="BTCUSDT", interval="1m", startTime=int(FILL.floor("1min").timestamp() * 1000), limit=1000))]
    assert list(df["high"]) == [101.0, 102.0] and list(df.columns) == ["open", "high", "low", "close"]
