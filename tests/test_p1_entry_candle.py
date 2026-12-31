"""The stop-loss may only be judged by prices from AFTER the entry fill.

A 1h candle shows one high and one low for the whole hour. For the hour in which a trade was filled nobody can tell from it whether they came before
or after the fill, so that candle does not count. Every candle that opened at or after the fill counts in full, as before. In the rest of the entry
hour the live price (every cycle) and the stop-loss order on the exchange protect the trade."""
import json

import numpy as np
import pandas as pd
import pytest

from src.live import orders as od
from src.live.venue import DemoMarket
from tests.test_live_book import book, go
from tests.test_live_exit_recovery import live_algos
from tests.test_live_orders import ORDER, FakeExchange, rig, sig

H, M, SEC, MS = (pd.Timedelta(**{u: 1}) for u in ("hours", "minutes", "seconds", "milliseconds"))
HOUR = pd.Timestamp("2026-01-05 10:00", tz="UTC")
SIDES = pytest.mark.parametrize("side", [1, -1], ids=["long", "short"])
ms = lambda t: round(t.timestamp() * 1000)      # noqa: E731


def candles(side, hits, start, hours=1, base=1000.0, reach=300.0, small=1.0):
    """`hours` candles from `start`; in the hours of `hits` the price went `reach` AGAINST the trade (far through its stop), else almost nowhere."""
    idx = pd.date_range(start, periods=hours, freq="h")
    bad = [t in hits for t in idx]
    low = [base - (reach if b and side > 0 else small) for b in bad]
    high = [base + (reach if b and side < 0 else small) for b in bad]
    return {"BTC": pd.DataFrame(dict(open=base, high=high, low=low, close=base), index=idx)}


# ====================================================================== the rule (paper book: the fill is the moment of the entry)
@SIDES
@pytest.mark.parametrize("into", [MS, 15 * SEC, 5 * M, 30 * M, 59 * M + 59 * SEC, H - MS], ids=str)
def test_the_candle_in_which_the_trade_was_filled_never_triggers_its_stop(tmp_path, side, into):
    b = book(tmp_path)
    go(b, HOUR + into, w=side)
    sl = b.positions["1:BTC"]["sl"]
    assert sl == pytest.approx(1000 - side * 150)
    c = candles(side, {HOUR}, HOUR - 3 * H, 4)                                     # the entry hour went 300 against the trade: before or after the fill?
    go(b, HOUR + H + 5 * SEC, w=side, c=c)
    go(book(tmp_path), HOUR + H + 25 * SEC, w=side, c=c)                           # the same after a restart
    b = book(tmp_path)
    assert b.positions["1:BTC"]["sl"] == pytest.approx(sl) and not b.closed


@SIDES
def test_older_candles_never_count_and_every_later_one_does(side):
    for hit in range(-3, 6):
        b = book()
        go(b, HOUR + 20 * M, w=side)
        go(b, HOUR + 6 * H + 5 * SEC, w=side, c=candles(side, {HOUR + hit * H}, HOUR - 3 * H, 9))          # the program was off in between
        if hit <= 0:
            assert "1:BTC" in b.positions and not b.closed, hit
        else:
            t = b.closed[-1]
            assert t["reason"] == "sl" and t["exit_price"] == pytest.approx(1000 - side * 150) and t["gross_pnl"] < 0, hit


@SIDES
def test_the_first_full_candle_after_the_entry_counts_from_its_very_first_price(side):
    b = book()
    go(b, HOUR + H - SEC, w=side)                                                  # filled one second before the next candle opens
    go(b, HOUR + 2 * H + 5 * SEC, w=side, c=candles(side, {HOUR + H}, HOUR, 2))
    assert b.closed[-1]["reason"] == "sl"


@SIDES
def test_a_trade_filled_exactly_when_a_candle_opens_owns_that_whole_candle(side):
    b = book()
    go(b, HOUR, w=side)
    go(b, HOUR + H + 5 * SEC, w=side, c=candles(side, {HOUR}, HOUR - 2 * H, 3))
    assert b.closed[-1]["reason"] == "sl"


@SIDES
def test_later_candles_close_at_the_stop_and_not_a_tick_before(side):
    for reach, closed in ((149.9, False), (150.0, True), (150.1, True)):
        b = book()
        go(b, HOUR + 5 * M, w=side)
        go(b, HOUR + 2 * H + 5 * SEC, w=side, c=candles(side, {HOUR + H}, HOUR, 2, reach=reach))
        assert bool(b.closed) is closed, reach
    b = book()
    go(b, HOUR + 5 * M, w=side)
    go(b, HOUR + 2 * H + 5 * SEC, w=side, c=candles(-side, {HOUR + H}, HOUR, 2))   # the same distance in FAVOUR of the trade
    assert not b.closed


@SIDES
def test_in_the_rest_of_the_entry_hour_the_live_price_still_closes_at_once(side):
    b = book()
    go(b, HOUR + 5 * M, w=side)
    go(b, HOUR + 5 * M + 20 * SEC, w=side, price=1000 - side * 149.0, c=candles(side, {HOUR - H}, HOUR - 2 * H, 2))
    assert not b.closed
    go(b, HOUR + 5 * M + 40 * SEC, w=side, price=1000 - side * 151.0)
    assert b.closed[-1]["reason"] == "sl" and b.closed[-1]["exit_price"] == pytest.approx(1000 - side * 151)


@SIDES
def test_the_same_rule_when_the_strategy_sends_no_signal_at_all(side):
    for hit, closed in ((HOUR, False), (HOUR + H, True)):
        b = book()
        go(b, HOUR + 5 * M, w=side)
        b.step(HOUR + 2 * H + 5 * SEC, [], {"BTC": 1000.0}, candles(side, {hit}, HOUR - H, 3))
        assert bool(b.closed) is closed


@SIDES
def test_a_new_trade_in_the_hour_after_a_stop_is_not_closed_by_the_move_that_closed_the_old_one(side):
    b = book()
    go(b, HOUR + 5 * M, w=side)
    go(b, HOUR + H + 10 * M, w=side, price=1000 - side * 160)                      # stopped at 11:10
    go(b, HOUR + 2 * H + 5 * SEC, w=side, c=candles(side, {HOUR + H}, HOUR, 2))    # 12:00: the signal is still on, a new trade
    assert len(b.closed) == 1 and b.positions
    go(b, HOUR + 3 * H + 5 * SEC, w=side, c=candles(side, {HOUR + H, HOUR + 2 * H}, HOUR, 3))
    assert len(b.closed) == 1 and b.positions


@SIDES
def test_random_price_paths_a_stop_never_comes_from_before_the_entry_and_none_after_it_is_missed(side):
    """Minute prices are known here, so what really happened after the entry is known too. The bot sees only 1h candles and one price per hour."""
    rng, seen = np.random.default_rng(7), dict(before_the_entry=0, stopped=0, never=0)
    for _ in range(150):
        path = pd.Series(1000 + rng.normal(0, 25, 12 * 60).cumsum(), index=pd.date_range(HOUR, periods=12 * 60, freq="min"))
        at = path.index[int(rng.integers(1, 6 * 60))]
        path += 1000 - path[at]                                                    # the trade is filled at 1000, its stop is 150 away
        hour = path.resample("1h")
        c1h = pd.DataFrame(dict(open=hour.first(), high=hour.max(), low=hour.min(), close=hour.last()))
        hit = path[(path - 1000) * side <= -150]
        full = hit[hit.index >= at.ceil("1h")]                                     # touched in a candle that opened at or after the fill
        b = book()
        go(b, at, w=side)
        for t in pd.date_range(at.ceil("1h"), periods=6, freq="h"):
            if t == at or t > path.index[-1]:
                continue
            go(b, t, w=side, price=float(path[t]), c={"BTC": c1h[c1h.index < t]})
            real = hit[(hit.index > at) & (hit.index <= t)]
            if b.closed and b.closed[0]["reason"] == "tp":                         # the take-profit, 300 away: only on the price of this moment,
                assert (float(path[t]) - 1000) * side >= 300 and not len(full[full.index < t])      # and never in place of a stop that was touched
                break
            if b.closed:
                assert b.closed[0]["reason"] == "sl" and len(real)                 # never without a real touch after the entry
                break
            assert not len(full[full.index < t])                                  # a touch in a full candle is found at its close
        if not b.closed or b.closed[0]["reason"] == "sl":
            seen["stopped" if b.closed else "never"] += 1
        seen["before_the_entry"] += len(hit[(hit.index < at) & (hit.index >= at.floor("1h"))]) > 0
    assert min(seen.values()) >= 20, seen                                         # all three situations really occurred


# ====================================================================== demo trades: Binance's own fill time and price decide
D = pd.Timestamp("2026-12-22 10:59:58", tz="UTC")                                 # the bot decides two seconds before the hour ...
FILL = pd.Timestamp("2026-12-22 11:00:03.250", tz="UTC")                          # ... and Binance fills it after the hour
H11, H12 = pd.Timestamp("2026-12-22 11:00", tz="UTC"), pd.Timestamp("2026-12-22 12:00", tz="UTC")


def exits(fx):
    return [q for m, p, q in fx.requests if (m, p) == ("POST", ORDER) and q["newClientOrderId"].startswith("X")]


def cycle(ex, fx, now, side, c=None, price=45000.0):
    fx.now_ms = None if fx.now_ms is None else ms(now)
    ex.step(now, [sig(w=side)], {"BTC": price}, c or {}, prices_ok=True)


def enter(tmp_path, side, filled=FILL, **attrs):
    ex, fx, g = rig(tmp_path, fx=FakeExchange())
    for k, v in attrs.items():
        setattr(fx, k, v)
    fx.now_ms = None if filled is None else ms(filled)
    ex.step(D, [sig(w=side)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert ex.legs["1:BTC"]["state"] == "OPEN" and len(live_algos(fx)) == 1
    return ex, fx


def demo_candles(side, *hits):
    return candles(side, set(hits), H11 - 3 * H, 5, base=45000.0, reach=3000.0, small=5.0)


def check_from_here(ex, fx, side):
    """Filled at 11:00:03: the 11:00 candle does not count, the 12:00 candle does."""
    sent = len(fx.writes())
    cycle(ex, fx, H12 + 5 * SEC, side, demo_candles(side, H11 - H, H11))
    assert "1:BTC" in ex.legs and "1:BTC" in ex.book.positions and len(fx.writes()) == sent and not ex.trades
    cycle(ex, fx, H12 + H + 5 * SEC, side, demo_candles(side, H12))
    assert ex.trades[-1]["reason"] == "sl" and not fx.positions and len(exits(fx)) == 1


@SIDES
def test_the_fill_time_and_price_of_binance_are_used_not_the_moment_of_the_decision(tmp_path, side):
    ex, fx = enter(tmp_path, side)
    pos, fill = ex.book.positions["1:BTC"], 45000.0 + side * 10
    assert pd.Timestamp(pos["fill_time"]) == FILL and pd.Timestamp(pos["entry_time"]) == D
    assert pos["entry_price"] == pytest.approx(fill) and pos["sl"] == pytest.approx(fill - side * 750)      # 1.5 x ATR from the real fill
    check_from_here(ex, fx, side)


@SIDES
def test_the_fill_time_survives_a_restart_and_a_lost_book(tmp_path, side):
    ex, fx = enter(tmp_path, side)
    again = rig(tmp_path, fx=fx)[0]
    assert pd.Timestamp(again.book.positions["1:BTC"]["fill_time"]) == FILL
    again.book.positions.clear()                                                  # the book is repaired from the order records
    again.reconcile_and_repair(fx.state(), H11 + M)
    assert pd.Timestamp(again.book.positions["1:BTC"]["fill_time"]) == FILL
    check_from_here(again, fx, side)


@SIDES
def test_a_trade_found_again_after_a_crash_right_behind_the_entry_keeps_its_fill_time(tmp_path, side):
    ex, fx = enter(tmp_path, side)
    (tmp_path / "state" / "exec" / "exec_book.json").unlink()                                # the program ended before the book was written
    again = rig(tmp_path, fx=fx)[0]
    again.book.started_at = D.isoformat()
    again.step(D + SEC, [sig(w=side)], {"BTC": 45000.0}, {}, prices_ok=True)      # the same signal in the same hour: the trade is taken over, not doubled
    pos = again.book.positions["1:BTC"]
    assert len([1 for m, p, q in fx.requests if (m, p) == ("POST", ORDER)]) == 1 and pd.Timestamp(pos["fill_time"]) == FILL
    assert pos["entry_price"] == pytest.approx(45000.0 + side * 10) and pos["sl"] == pytest.approx(45000.0 + side * 10 - side * 750)
    check_from_here(again, fx, side)


@SIDES
def test_without_a_time_from_binance_the_moment_we_learned_of_the_fill_counts(tmp_path, side, monkeypatch):
    monkeypatch.setattr("src.live.executor.DemoExecutor._now", lambda self: FILL + 2 * SEC)
    ex, fx = enter(tmp_path, side, filled=None)
    assert pd.Timestamp(ex.book.positions["1:BTC"]["fill_time"]) == FILL + 2 * SEC          # never the decision: that is before the fill
    check_from_here(ex, fx, side)


@SIDES
@pytest.mark.parametrize("all_shown", [True, False])
def test_an_order_filled_in_several_pieces_counts_from_its_last_piece(tmp_path, side, all_shown):
    ex, fx, g = rig(tmp_path, fx=FakeExchange())
    fx.now_ms, normal = ms(FILL), fx._trade

    def in_pieces(oid, px, qty, pnl):
        normal(oid, px, qty, pnl)
        row = fx.trades[oid][0]
        half = dict(row, qty=str(round(qty / 2, 8)), commission=str(float(row["commission"]) / 2))
        fx.trades[oid] = [dict(half, time=ms(H11 - SEC))] + ([half] if all_shown else [])      # one piece before the hour, one after it
    fx._trade = in_pieces
    ex.step(D, [sig(w=side)], {"BTC": 45000.0}, {}, prices_ok=True)
    fx._trade = normal
    assert pd.Timestamp(ex.book.positions["1:BTC"]["fill_time"]) == FILL
    check_from_here(ex, fx, side)


@SIDES
def test_an_entry_whose_answer_was_lost_gets_its_real_fill_time_later_and_keeps_it(tmp_path, side):
    ex, fx, g = rig(tmp_path, fx=FakeExchange())
    fx.now_ms = ms(FILL)
    fx.script += [("POST", ORDER, "timeout_processed")] + [("GET", ORDER, "timeout_unprocessed")] * 3
    ex.step(D, [sig(w=side)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert ex.legs["1:BTC"]["state"] == "UNKNOWN"
    ex.finish_interrupted_entries(H11 + M)
    saved = json.loads((tmp_path / "state" / "exec" / "exec_book.json").read_text(encoding="utf-8"))["positions"]["1:BTC"]
    for pos in (ex.book.positions["1:BTC"], saved):                                # also on disk at once: a restart may come at any moment
        assert pd.Timestamp(pos["fill_time"]) == FILL and pos["entry_price"] == pytest.approx(45000.0 + side * 10)
    check_from_here(rig(tmp_path, fx=fx)[0], fx, side)


@SIDES
def test_the_stop_order_on_the_exchange_covers_the_rest_of_the_entry_hour(tmp_path, side):
    ex, fx = enter(tmp_path, side)
    fx.now_ms = ms(H11 + 20 * M)
    fx.trigger(next(iter(live_algos(fx))))                                        # the price spiked for a moment; no price reading of ours saw it
    ex.reconcile_and_repair(fx.state(), H11 + 21 * M)
    t = ex.trades[-1]
    assert t["reason"] == "sl" and t["exit_ms"] == ms(H11 + 20 * M) and not exits(fx) and not ex.book.positions


@SIDES
def test_with_candles_exactly_as_the_demo_price_source_delivers_them(tmp_path, side):
    class Client:                                                                 # no network: fixed answers
        def public(self, product, path, params=None):
            if path == "/fapi/v1/premiumIndex":
                return [dict(symbol="BTCUSDT", markPrice="45000")]
            df = demo_candles(side, *hits)["BTC"]
            return [[ms(t), str(r.open), str(r.high), str(r.low), str(r.close), "0"] for t, r in df.iterrows()]
    ex, fx = enter(tmp_path, side)
    for now, hits, still_open in ((H12 + 5 * SEC, [H11, H12], True), (H12 + H + 5 * SEC, [H12], False)):          # at 12:00:05 the 12:00 candle is still forming
        mk = DemoMarket(Client(), ["BTC"], clock=lambda: now)
        mk.refresh(["BTC"])
        fx.now_ms = ms(now)
        ex.step(now, [sig(w=side)], mk.prices, mk.candles, prices_ok=mk.prices_fresh())
        assert ("1:BTC" in ex.legs) is still_open
    assert ex.trades[-1]["reason"] == "sl"
