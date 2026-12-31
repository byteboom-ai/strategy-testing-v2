"""A stop-loss that was MOVED is judged only by prices from AFTER the move.

Seen on the demo account (30 and 31 Dec 2026): the advisor moved a winning long trade's stop up, above prices the trade had already been through
since its entry. The book's candle check then found an older 1h candle whose low was under the NEW stop and closed the trade at market as
"stop-loss", seconds after the move, although the price never came near the new stop. A candle from before the move saw the old stop only. So, as
for the entry fill (test_p1_entry_candle.py), only candles that opened at or after the move count; the live price and the stop order on the
exchange watch the rest of that hour."""
import pandas as pd
import pytest

from tests.test_live_book import book, go
from tests.test_live_orders import T0, FakeExchange, rig, sig

H, M, SEC = (pd.Timedelta(**{u: 1}) for u in ("hours", "minutes", "seconds"))
HOUR = pd.Timestamp("2026-01-05 10:00", tz="UTC")
SIDES = pytest.mark.parametrize("side", [1, -1], ids=["long", "short"])
A, PRICE = "1:BTC", 45000.0


def bars(start, lows_highs):
    idx = pd.date_range(start, periods=len(lows_highs), freq="h")
    return {"BTC": pd.DataFrame(dict(open=1000.0, high=[x[1] for x in lows_highs], low=[x[0] for x in lows_highs], close=1000.0), index=idx)}


# ====================================================================== the rule, on the book alone
@SIDES
def test_a_candle_from_before_the_move_never_counts_against_the_new_stop(side):
    b = book()
    go(b, HOUR, w=side)                                                            # entry 1000, stop 150 away
    p = b.positions[A]
    new = 1000 + side * 40                                                         # the trade is winning: its stop is moved past the entry
    p["sl"], p["sl_since"] = new, (HOUR + 3 * H + 20 * M).isoformat()
    calm, old = (1000 + side * 60 - 1, 1000 + side * 60 + 1), (1000 - 10, 1000 + 10)      # `old` went through the NEW stop, long before the move
    c = bars(HOUR, [old, old, old, old, calm])                                     # 10:00 .. 13:00 opened before the move at 13:20, 14:00 after it
    go(b, HOUR + 4 * H + 5 * SEC, w=side, c=c, price=1000 + side * 60)
    assert A in b.positions and not b.closed


@SIDES
def test_a_candle_that_opened_after_the_move_counts_in_full(side):
    b = book()
    go(b, HOUR, w=side)
    p = b.positions[A]
    new = 1000 + side * 40
    p["sl"], p["sl_since"] = new, (HOUR + 3 * H + 20 * M).isoformat()
    calm, hit = (1000 + side * 60 - 1, 1000 + side * 60 + 1), (1000 - 10, 1000 + 10)
    go(b, HOUR + 5 * H + 5 * SEC, w=side, c=bars(HOUR, [calm, calm, calm, calm, hit]), price=1000 + side * 60)
    t = b.closed[-1]
    assert t["reason"] == "sl" and t["exit_price"] == pytest.approx(new)


@SIDES
def test_the_live_price_still_closes_at_the_new_stop_at_once(side):
    b = book()
    go(b, HOUR, w=side)
    p = b.positions[A]
    p["sl"], p["sl_since"] = 1000 + side * 40, (HOUR + 20 * M).isoformat()
    go(b, HOUR + 21 * M, w=side, price=1000 + side * 39)
    assert b.closed[-1]["reason"] == "sl"


def test_a_stop_that_was_never_moved_is_judged_as_before():
    b = book()
    go(b, HOUR, w=1)
    assert "sl_since" not in b.positions[A]
    go(b, HOUR + 2 * H + 5 * SEC, w=1, c=bars(HOUR, [(999.0, 1001.0), (700.0, 1001.0)]))
    assert b.closed[-1]["reason"] == "sl"


# ====================================================================== the real path: the executor moves the stop, then the next cycles run
def test_moving_a_stop_up_past_older_lows_does_not_close_the_trade(tmp_path):
    ex, fx, g = rig(tmp_path, fx=FakeExchange())
    fx.now_ms = round(T0.timestamp() * 1000)                                       # Binance's own fill time: 10:20
    ex.step(T0, [sig()], {"BTC": PRICE}, {}, prices_ok=True)
    assert pd.Timestamp(ex.book.positions[A]["fill_time"]) < T0 + M
    old = float(ex.legs[A]["sl_price"])
    new, now = PRICE + 300.0, T0 + 3 * H + 20 * M                                  # the price has risen to 46,000; the stop goes above the entry
    start = T0.floor("h") + H
    c = {"BTC": pd.DataFrame(dict(open=PRICE, high=46100.0, low=[PRICE - 50.0, PRICE + 100.0, 45800.0, 45900.0], close=46000.0),
                             index=pd.date_range(start, periods=4, freq="h"))}     # every low is above the OLD stop; two are under the NEW one
    assert old < PRICE - 50.0 < new
    assert ex.replace_stop(A, new, now, 46000.0) == "replaced"
    assert ex.book.positions[A]["sl"] == new and ex.book.positions[A]["sl_since"] == now.isoformat()
    sent = len(fx.writes())
    for k in range(1, 4):
        ex.step(now + k * 20 * SEC, [sig()], {"BTC": 46000.0}, c, prices_ok=True)
    assert A in ex.legs and ex.legs[A]["state"] == "OPEN" and not ex.trades and len(fx.writes()) == sent and not g.halted()
    ex2, _, _ = rig(tmp_path, fx=fx)                                               # and the time of the move is on disk
    assert ex2.book.positions[A]["sl_since"] == now.isoformat()
