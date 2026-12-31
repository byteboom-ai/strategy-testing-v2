"""Phase 6: situations the first round of tests did not reach. Short trades (incl. their extension), a strategy's "signal off" during
an extension, two extended trades on one shared Binance position, a coin other than BTC, and a daily budget that runs out before a
holding review.

The real executor, book and monitor loop on the stateful fake exchange; the advisor is the scripted stand-in named "real"
(tests/p6_helpers.Said). NOT Claude, no network, no real order. These tests prove what Python does, nothing about the real services.
"""
import pandas as pd
import pytest

from src.live import triggers as tg
from tests.p3_helpers import candles
from tests.p6_helpers import HOLD_ON, actions, go, holds, records, stops, world6
from tests.p6_helpers import prices_stay
from tests.test_live_orders import ALGO, ORDER, RULES, T0, arm, sig, step
from tests.test_p6_extension import GOOD, SAFE_STOP, TID, UP, healthy, is_open, kinds, to

H = 3600
HOLD = dict(decision="HOLD")

# ---------------------------------------------------------------------- a short: sold at 44990, stop 45740 (ABOVE the entry)
SHORT, S_TID = "3:BTC", "E-3-BTC-S-26122210-V2"
S_BREAKEVEN = 44927.0                                                # BELOW the entry: the price must fall this far to pay the costs
S_UP = dict(decision="UPDATE_STOP_LOSS", stop_price=S_BREAKEVEN)
S_GOOD = 43600.0                                                     # +3.09% for a short
S_OLD = {"S-3-BTC-S-26122210-V2": ("0.0061", "45740")}
S_SAFE = {"S1-3-BTC-S-26122210-V2": ("0.0061", "44927")}


def short_world(tmp_path, *answers, **kw):
    """The base world's long is stopped out by Binance at once; what is left is ONE short of another strategy, alone on the account."""
    w = world6(tmp_path, *answers, hold=HOLD_ON, **kw)
    w.said.default = HOLD
    step(w.ex, T0, sig(sid=3, w=-0.5))
    prices_stay(w)                                                    # these tests are about the extension: a HOLD moves no price here
    w.ex.legs[SHORT]["fill_time"] = T0.isoformat()
    w.fx.trigger("S-1-BTC-L-26122210-V2")
    go(w, price=44990.0)
    assert [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "sl")] and list(w.ex.book.positions) == [SHORT]
    leg = w.ex.legs[SHORT]
    assert (leg["dir"], leg["entry_price"], leg["sl_price"]) == (-1, 44990.0, "45740") and stops(w) == S_OLD and w.said.asked == []
    assert w.layer.breakeven_of(tg.trades_from_legs(w.ex.legs)[0], w.now)["price"] == S_BREAKEVEN
    return w


def short_open(w):
    return SHORT in w.ex.book.positions and w.ex.legs[SHORT]["state"] == "OPEN"


def short_kinds(tmp_path):
    return [(h["id"].replace(S_TID + ":", ""), h.get("code")) for h in holds(tmp_path)]


def short_trades(w):
    return [(t["key"], t["reason"]) for t in w.ex.trades if t["key"] == SHORT]


def test_for_a_short_the_stop_may_only_move_down_and_never_stays_above_breakeven(tmp_path):
    w = short_world(tmp_path, dict(decision="UPDATE_STOP_LOSS", stop_price=45000.0), dict(decision="UPDATE_STOP_LOSS", stop_price=45800.0), S_UP,
                    dict(decision="UPDATE_STOP_LOSS", stop_price=44950.0))
    go(w, price=44500.0, seconds=600)                                # +1.09%. 45000 is better than 45740 but still on the losing side of breakeven
    assert (records(tmp_path)[-1]["outcome"], records(tmp_path)[-1]["code"]) == ("rejected", "below_breakeven") and stops(w) == S_OLD
    go(w, price=44050.0, seconds=600)                                # +2.09%. 45800 would LOOSEN the stop
    assert (records(tmp_path)[-1]["outcome"], records(tmp_path)[-1]["code"]) == ("rejected", "stop_not_better") and stops(w) == S_OLD
    n = len(w.writes())
    go(w, price=S_GOOD, seconds=600)                                 # +3.09%. Exactly breakeven with costs
    r = records(tmp_path)[-1]
    assert (r["outcome"], r["decision"], r["stop_price"], r.get("act")) == ("accepted", "UPDATE_STOP_LOSS", S_BREAKEVEN, True)
    (a,) = actions(tmp_path)
    assert a["done"] is True and a["result"] == "replaced" and a["key"] == SHORT and (a["stop_from"], a["stop_to"]) == (45740.0, S_BREAKEVEN)
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ALGO)] and stops(w) == S_SAFE
    assert w.ex.legs[SHORT]["sl_price"] == "44927" and w.fx.positions[("BTCUSDT", "SHORT")] == pytest.approx(0.0061)
    assert len(w.said.asked) == 3                                    # (the three milestones)
    n = len(w.writes())
    go(w, price=44040.0, seconds=600)                                # the price rises 1% from its best: a pullback. The advisor wants the stop back UP
    r = records(tmp_path)[-1]
    assert len(w.said.asked) == 4 and r["stop_price"] == 44950.0 and (r["outcome"], r["code"]) == ("rejected", "stop_not_better")
    assert stops(w) == S_SAFE and w.writes()[n:] == [] and len(actions(tmp_path)) == 1


def test_a_profitable_short_with_its_stop_below_breakeven_is_extended_and_closed_when_the_profit_is_lost(tmp_path):
    w = short_world(tmp_path, S_UP)
    to(w, 1.0, price=S_GOOD)
    assert stops(w) == S_SAFE
    to(w, 23.0, price=S_GOOD)
    assert holds(tmp_path) == []
    to(w, 23.4, price=S_GOOD)
    (g,) = holds(tmp_path)
    assert g["kind"] == "grant" and g["trade"] == S_TID and g["key"] == SHORT and g["n"] == 1 and g["until"] == "2026-12-23T14:20:00+00:00"
    assert g["profit"] == pytest.approx((44990.0 - S_GOOD) / 44990.0, abs=1e-6) and g["stop"] == S_BREAKEVEN and g["breakeven"] == S_BREAKEVEN
    q = w.said.asked[-1]
    assert [x["type"] for x in q["reasons"]] == ["hold_review"] and q["hold"]["review"] is True and q["trade"] == S_TID
    to(w, 24.05, price=S_GOOD)
    assert short_open(w) and short_trades(w) == [] and stops(w) == S_SAFE                  # past 24 hours, still open, still protected
    n = len(w.writes())
    to(w, 24.5, price=44300.0)                                       # the price ROSE: the short's profit is +1.53%, under the 2% it must keep
    assert not short_open(w) and short_trades(w) == [(SHORT, "hold_end")] and short_kinds(tmp_path) == [("G1", None), ("END", "profit_lost")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and stops(w) == {} and w.fx.positions.get(("BTCUSDT", "SHORT"), 0) == 0


@pytest.mark.parametrize("case", ["small_profit", "stop_not_safe", "price_went_up"])
def test_a_short_that_does_not_qualify_is_closed_at_24_hours(tmp_path, case):
    w = short_world(tmp_path, *([S_UP] if case == "small_profit" else []))
    price = dict(small_profit=44300.0, stop_not_safe=S_GOOD, price_went_up=45400.0)[case]      # +1.53% / +3.09% / -0.91%
    if case == "small_profit":
        to(w, 1.0, price=S_GOOD)                                     # (the stop is moved to breakeven while the trade is +3%)
        assert stops(w) == S_SAFE
    to(w, 23.4, price=price)
    reviews = [q for q in w.said.asked if any(x["type"] == "hold_review" for x in q["reasons"])]
    assert len(reviews) == (1 if case == "stop_not_safe" else 0) and holds(tmp_path) == []
    to(w, 24.05, price=price)
    assert not short_open(w) and short_trades(w) == [(SHORT, "time")] and short_kinds(tmp_path) == [("DENY", "not_granted")]
    if case == "stop_not_safe":                                      # the advisor said keep, the profit was there: the stop above breakeven decided
        assert "breakeven" in holds(tmp_path)[0]["text"]


def test_the_stop_of_an_extended_short_still_closes_it(tmp_path):
    w = short_world(tmp_path, S_UP)
    to(w, 1.0, price=S_GOOD)
    to(w, 23.4, price=S_GOOD)
    to(w, 24.5, price=S_GOOD)
    assert short_open(w)
    w.fx.trigger("S1-3-BTC-S-26122210-V2")                           # Binance fires the stop
    go(w, price=44930.0)
    assert not short_open(w) and short_trades(w) == [(SHORT, "sl")] and w.fx.positions.get(("BTCUSDT", "SHORT"), 0) == 0


# ====================================================================== a strategy's "signal off" during an extension
def test_a_signal_off_closes_an_extended_trade_at_once(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    to(w, 24.5)
    assert is_open(w) and kinds(tmp_path) == [("G1", None)]
    w.m._signals = lambda now: [sig(w=0.0)]                          # the strategy that owns the trade no longer wants it
    n = len(w.writes())
    go(w, price=GOOD)
    assert not is_open(w) and [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "signal")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and stops(w) == {} and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0
    assert kinds(tmp_path) == [("G1", None)]                         # the extension did not end by its own rule; the strategy closed the trade
    asked = len(w.said.asked)
    to(w, 27.4)
    assert len(w.said.asked) == asked and kinds(tmp_path) == [("G1", None)]                # nothing is reviewed or extended for a closed trade


def test_a_signal_that_is_still_on_changes_nothing_for_an_extended_trade(tmp_path):
    w = healthy(tmp_path)
    w.m._signals = lambda now: [sig(w=1.0, fresh=False)]
    to(w, 23.4)
    to(w, 24.5)
    assert is_open(w) and w.ex.trades == [] and stops(w) == SAFE_STOP and float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0123)


# ====================================================================== two extended trades on ONE Binance position
def shared(tmp_path):
    """Two strategies' trades in the same BTC long position (0.0123 + 0.0061). Each gets its own stop moved to breakeven an hour in."""
    w = world6(tmp_path, hold=HOLD_ON, second_trade=True)
    w.plan, moved = {}, set()

    def answer(q):
        if q["trade"] not in moved:
            moved.add(q["trade"])
            return UP
        return w.plan.get(q["trade"], HOLD)
    w.said.default = answer
    w.ex.legs["2:BTC"]["fill_time"] = T0.isoformat()
    go(w, price=GOOD, seconds=1 * H)
    assert stops(w) == {"S1-1-BTC-L-26122210-V2": ("0.0123", "45073.1"), "S1-2-BTC-L-26122210-V2": ("0.0061", "45073.1")}
    return w


def test_two_trades_on_one_position_are_extended_separately_and_one_ending_leaves_the_other_alone(tmp_path):
    w = shared(tmp_path)
    one, two = TID, "E-2-BTC-L-26122210-V2"
    to(w, 23.4)
    assert sorted((h["trade"], h["n"], h["kind"]) for h in holds(tmp_path)) == [(one, 1, "grant"), (two, 1, "grant")]
    assert len({h["decision_id"] for h in holds(tmp_path)}) == 2     # each on its OWN decision
    to(w, 24.05)
    assert w.ex.trades == [] and float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0184) and len(stops(w)) == 2
    w.plan[one] = RuntimeError("the AI provider is down")            # the first trade's next review fails; the second's is answered
    to(w, 27.4)
    to(w, 27.4 + 16 / 60)
    n = len(w.writes())
    to(w, 28.05)
    assert [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "hold_end")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)]     # ONE stop cancelled, ONE closing order
    assert float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0061)             # exactly the other trade's quantity is left
    assert stops(w) == {"S1-2-BTC-L-26122210-V2": ("0.0061", "45073.1")}                   # under its own stop, untouched
    other = w.ex.legs["2:BTC"]
    assert other["state"] == "OPEN" and "2:BTC" in w.ex.book.positions and not w.guard.halted()
    ends = [(h["trade"], h["kind"], h.get("code")) for h in holds(tmp_path) if h["kind"] != "grant"]
    assert ends == [(one, "ended", "period_over")]
    assert [h["n"] for h in holds(tmp_path) if h["trade"] == two and h["kind"] == "grant"] == [1, 2]
    to(w, 30.0)
    assert "2:BTC" in w.ex.book.positions and len(w.ex.trades) == 1


def test_an_exit_decision_for_one_extended_trade_closes_only_that_trade(tmp_path):
    w = shared(tmp_path)
    to(w, 23.4)
    to(w, 24.05)
    w.plan["E-2-BTC-L-26122210-V2"] = dict(decision="EXIT")
    n = len(w.writes())
    to(w, 27.4)
    assert [(t["key"], t["reason"]) for t in w.ex.trades] == [("2:BTC", "ai")] and w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)]
    assert float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0123) and stops(w) == SAFE_STOP
    assert is_open(w) and [h["n"] for h in holds(tmp_path) if h["trade"] == TID] == [1, 2]


# ====================================================================== a coin other than BTC
E_KEY, E_TID = "5:ETH", "E-5-ETH-L-26122210-V2"
E_BREAKEVEN = 3014.22                                                # entry 3010, stop 2965, price step 0.01
E_OLD, E_NEW = ("0.185", "2965"), ("0.185", "3014.22")


def eth_world(tmp_path, *answers, **kw):
    """The base world's BTC long (it stays at its entry price all along) plus an ETH long of another strategy."""
    w = world6(tmp_path, **kw)
    arm(tmp_path, symbols=("BTCUSDT", "ETHUSDT"))
    w.eth, w.price_reads = 3000.0, []
    w.client.public = lambda venue, path, params=None: ([dict(symbol="BTCUSDT", markPrice=str(w.client.price)),
                                                         dict(symbol="ETHUSDT", markPrice=str(w.eth))] if path.endswith("premiumIndex") else [])
    w.market.coins = ["BTC", "ETH"]
    w.m.feed.data.candles["1h"]["ETH"] = candles([3000.0] * 100, T0.floor("1h"))
    step(w.ex, T0, sig(sid=5, coin="ETH", atr=30.0), price=3000.0, coin="ETH")
    prices_stay(w)
    leg = w.ex.legs[E_KEY]
    leg["fill_time"] = T0.isoformat()
    assert (leg["entry_price"], leg["sl_price"], leg["qty"]) == (3010.0, "2965", "0.185")
    w.layer.tick_of = lambda coin: RULES[f"{coin}USDT"].tick             # as the start script: each coin's own price step
    if w.actor is not None:
        def price_of(symbol):
            w.price_reads.append(symbol)
            return dict(BTCUSDT=w.client.price, ETHUSDT=w.eth)[symbol]
        w.actor.price_of = price_of
    script = list(answers)
    w.said.default = lambda q: (script.pop(0) if script else HOLD) if q["trade"] == E_TID else HOLD
    return w


def eth(w, price, seconds=600):
    w.eth = price
    return go(w, seconds=seconds)


def test_an_eth_trade_uses_eths_own_price_step_price_and_stop(tmp_path):
    w = eth_world(tmp_path, dict(decision="UPDATE_STOP_LOSS", stop_price=3014.225), dict(decision="UPDATE_STOP_LOSS", stop_price=3014.2),
                  dict(decision="UPDATE_STOP_LOSS", stop_price=E_BREAKEVEN))
    btc = dict(stops(w))["S-1-BTC-L-26122210-V2"]
    eth(w, 3045.0)                                                   # +1.16%
    q, r = w.said.asked[-1], records(tmp_path)[-1]
    assert q["trade"] == E_TID and q["rules"]["price_step"] == "0.01" and q["rules"]["breakeven_with_costs"] == E_BREAKEVEN
    assert (r["outcome"], r["code"]) == ("rejected", "off_grid")     # 3014.225 is not a price ETH can have; it is refused, never rounded
    eth(w, 3075.0)                                                   # +2.16%
    r = records(tmp_path)[-1]
    assert (r["outcome"], r["code"]) == ("rejected", "below_breakeven") and stops(w)["S-5-ETH-L-26122210-V2"] == E_OLD       # 2 cents short
    n = len(w.writes())
    eth(w, 3105.0)                                                   # +3.16%
    r, (a,) = records(tmp_path)[-1], actions(tmp_path)
    assert (r["outcome"], r["stop_price"], r["trade"]) == ("accepted", E_BREAKEVEN, E_TID)
    assert a["done"] is True and a["result"] == "replaced" and a["key"] == E_KEY and (a["stop_from"], a["stop_to"]) == (2965.0, E_BREAKEVEN)
    assert w.price_reads == ["ETHUSDT"] and a["checks"]["price"] == 3105.0                 # ETH's own demo price, read right before acting
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ALGO)]
    assert stops(w) == {"S-1-BTC-L-26122210-V2": btc, "S1-5-ETH-L-26122210-V2": E_NEW}      # BTC's stop is exactly as it was
    assert w.ex.legs[E_KEY]["sl_price"] == "3014.22" and w.ex.legs["1:BTC"]["sl_price"] == "44260"
    assert float(w.fx.positions[("ETHUSDT", "LONG")]) == pytest.approx(0.185) and float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0123)
    assert all(q["trade"] == E_TID for q in w.said.asked)            # BTC sat at its entry: nothing was asked about it


def test_an_eth_trade_is_extended_on_its_own_while_the_btc_trade_closes_at_24_hours(tmp_path):
    w = eth_world(tmp_path, dict(decision="UPDATE_STOP_LOSS", stop_price=E_BREAKEVEN), hold=HOLD_ON)
    eth(w, 3105.0, seconds=1 * H)
    assert stops(w)["S1-5-ETH-L-26122210-V2"] == E_NEW
    left = (T0 + pd.Timedelta(hours=23.4) - w.now).total_seconds()
    eth(w, 3105.0, seconds=left)
    (g,) = holds(tmp_path)
    assert g["kind"] == "grant" and g["trade"] == E_TID and g["key"] == E_KEY and g["stop"] == E_BREAKEVEN and g["price"] == 3105.0
    eth(w, 3105.0, seconds=0.65 * H)                                 # 24.05 hours
    assert [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "time")]           # BTC: no profit, no extension
    assert E_KEY in w.ex.book.positions and w.ex.legs[E_KEY]["state"] == "OPEN" and stops(w) == {"S1-5-ETH-L-26122210-V2": E_NEW}
    assert float(w.fx.positions[("ETHUSDT", "LONG")]) == pytest.approx(0.185) and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0


# ====================================================================== the daily budget runs out before the holding review
def test_a_budget_used_up_before_the_review_means_no_extension_and_the_trade_closes_at_24_hours(tmp_path):
    """Each question costs 0.008 and is reserved at 0.01 before it is sent. With 0.015 a day, a second question on the same day
    cannot be afforded. The second day's first question goes to a pullback; the holding review that follows cannot be asked."""
    w = healthy(tmp_path, daily_budget_usd=0.015)
    assert w.layer.spent("2026-12-22") == pytest.approx(0.008)
    to(w, 20.0, price=45920.0)                                       # day two, 06:20: a 1% pullback from the best price; still +2.02%
    r = records(tmp_path)[-1]
    assert r["outcome"] == "accepted" and r["time"].startswith("2026-12-23") and w.layer.spent("2026-12-23") == pytest.approx(0.008)
    asked = len(w.said.asked)
    to(w, 23.4, price=45920.0)                                       # the review window
    r = records(tmp_path)[-1]
    assert (r["outcome"], r["code"]) == ("skipped", "budget") and any(":HOLD:1" in x for x in r["reason_ids"]) and r["stop_kept"] == 45073.1
    assert len(w.said.asked) == asked and holds(tmp_path) == []      # nothing was sent, nothing was granted
    assert "budget" in w.hold.view()["waiting"][TID]
    to(w, 23.8, price=45920.0)
    assert len(w.said.asked) == asked and holds(tmp_path) == []
    n = len(w.writes())
    to(w, 24.05, price=45920.0)
    assert not is_open(w) and [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "time")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and stops(w) == {}
    (d,) = holds(tmp_path)
    assert d["kind"] == "denied" and d["code"] == "not_granted" and "budget" in d["text"]
    assert w.layer.spent("2026-12-23") == pytest.approx(0.008)       # the budget was never passed


def test_with_budget_left_the_same_day_ends_with_an_extension(tmp_path):
    """The control for the test above: the same two days with a budget that covers both questions."""
    w = healthy(tmp_path, daily_budget_usd=0.03)
    to(w, 20.0, price=45920.0)
    to(w, 23.4, price=45920.0)
    assert kinds(tmp_path) == [("G1", None)]
    to(w, 24.05, price=45920.0)
    assert is_open(w) and stops(w) == SAFE_STOP
