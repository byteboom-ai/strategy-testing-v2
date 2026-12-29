"""Phase 6: holding a trade past 24 hours (extension.py). The real executor, book and monitor loop on the stateful fake exchange.

The advisor is a scripted stand-in carrying the real advisor's name (tests/p6_helpers.Said): NOT Claude. These tests prove the rule
Python applies; they say nothing about how well the real advisor judges a trade.

The trade: one BTC long, filled at 45010 at T0, stop 44260. Breakeven with costs is 45073.1. +2% is 45910.2.
"""
import pandas as pd
import pytest

from src.live import advisor as ad
from src.live import extension as ext
from src.live import triggers as tg
from src.live.settings import HoldConfig
from tests.p6_helpers import HOLD_ON, Said, go, holds, records, stops, world6
from tests.test_live_orders import ALGO, ORDER, T0

H, M = 3600, 60
UP = dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1)
GOOD = 46400.0                                                       # +3.09%
SAFE_STOP = {"S1-1-BTC-L-26122210-V2": ("0.0123", "45073.1")}
TID = "E-1-BTC-L-26122210-V2"


def healthy(tmp_path, hold=HOLD_ON, **kw):
    """One hour in: +3% and the advisor has moved the stop to breakeven with costs. From here on it answers HOLD unless told otherwise."""
    w = world6(tmp_path, UP, hold=hold, **kw)
    w.said.default = dict(decision="HOLD")
    go(w, price=GOOD, seconds=1 * H)
    assert stops(w) == SAFE_STOP
    return w


def to(w, hours, price=GOOD):
    """Advance to `hours` after entry (one cycle there)."""
    left = (T0 + pd.Timedelta(hours=hours) - w.now).total_seconds()
    assert left > 0
    return go(w, price=price, seconds=left)


def is_open(w):
    return "1:BTC" in w.ex.book.positions and w.ex.legs["1:BTC"]["state"] == "OPEN"


def kinds(tmp_path):
    return [(h["id"].replace(TID + ":", ""), h.get("code")) for h in holds(tmp_path)]


# ====================================================================== the normal limit stays
def test_an_unprofitable_trade_is_closed_at_24_hours_and_the_advisor_is_not_even_asked(tmp_path):
    w = world6(tmp_path, hold=HOLD_ON)
    w.said.default = dict(decision="HOLD")
    to(w, 23.4, price=45100.0)                                       # +0.2%: inside the review window, but nowhere near eligible
    assert [r for r in records(tmp_path) if "HOLD" in str(r.get("reason_ids"))] == [] and w.said.asked == []      # no question, no cost
    assert "not asked" in w.hold.view()["waiting"][TID]
    n = len(w.writes())
    to(w, 24.05, price=45100.0)
    assert not is_open(w) and [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "time")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and stops(w) == {}
    (d,) = holds(tmp_path)
    assert kinds(tmp_path) == [("DENY", "not_granted")] and d["kind"] == "denied" and d["key"] == "1:BTC"
    assert "is closed (normal limit)" in d["text"] and "the advisor was not asked" in d["text"] and "below the 2%" in d["text"], d["text"]


def test_a_losing_trade_is_closed_at_24_hours(tmp_path):
    w = world6(tmp_path, hold=HOLD_ON)
    w.said.default = dict(decision="HOLD")
    to(w, 23.4, price=44800.0)
    to(w, 24.05, price=44800.0)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and kinds(tmp_path) == [("DENY", "not_granted")]


def test_with_extensions_switched_off_every_trade_is_closed_at_24_hours_however_good(tmp_path):
    w = healthy(tmp_path, hold=HoldConfig(extension_enabled=False))
    to(w, 23.4)
    assert len(w.said.asked) == 1                                    # only the first question an hour in: no review is asked for
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and kinds(tmp_path) == [("DENY", "extension_off")]


def test_without_any_hold_policy_the_book_closes_at_24_hours_exactly_as_before(tmp_path):
    w = world6(tmp_path, UP)
    go(w, price=GOOD, seconds=1 * H)
    assert w.ex.book.hold_policy is None
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and not (tmp_path / "state" / ext.HOLD_FILE).exists()


# ====================================================================== an extension
def test_a_healthy_profitable_trade_with_a_safe_stop_is_extended_when_the_advisor_says_keep(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.0)
    assert w.hold.grants(TID) == [] and len(w.said.asked) == 1       # before the window nothing is asked
    to(w, 23.4)
    (g,) = holds(tmp_path)
    q = w.said.asked[-1]
    assert g["kind"] == "grant" and g["n"] == 1 and g["mode"] == "real" and g["until"] == "2026-12-23T14:20:00+00:00"          # entry + 28 hours
    assert g["decision_id"] == records(tmp_path)[-1]["id"] and g["profit"] >= 0.02 and g["stop"] == 45073.1 and g["breakeven"] == 45073.1
    (why,) = q["reasons"]
    assert why["type"] == "hold_review" and why["would_extend_to"] == "2026-12-23T14:20:00+00:00" and why["period"] == 1
    assert q["hold"]["review"] is True and q["hold"]["absolute_limit_hours"] == 72.0 and q["hold"]["min_profit_to_stay"] == 0.02
    assert q["hold"]["extensions_so_far"] == 0 and q["hold"]["closes_at"] == "2026-12-23T10:20:00+00:00"
    to(w, 24.05)
    assert is_open(w) and w.ex.trades == [] and stops(w) == SAFE_STOP                    # past 24 hours, still open, still protected
    to(w, 27.0)
    assert is_open(w) and len(holds(tmp_path)) == 1


def test_each_period_needs_its_own_fresh_decision(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    asked = len(w.said.asked)
    to(w, 27.4)                                                      # the window before hour 28
    assert len(w.said.asked) == asked + 1 and kinds(tmp_path) == [("G1", None), ("G2", None)]
    assert [g["decision_id"] for g in holds(tmp_path)] == [r["id"] for r in records(tmp_path) if "HOLD:" in str(r["reason_ids"])]
    w.said.default = dict(decision="EXIT")                           # the third time the advisor does not want to keep it
    to(w, 31.4)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "ai"       # (EXIT after 4 hours is carried out at once)
    assert kinds(tmp_path) == [("G1", None), ("G2", None)]


def test_a_profitable_trade_is_not_extended_just_because_it_is_profitable(tmp_path):
    """Profit +3% and a safe stop, but the advisor does not say keep: closed at 24 hours."""
    for i, (answer, why) in enumerate([(dict(decision="EXIT"), None), ("the trend looks tired", "rejected"), (dict(decision="SELL"), "rejected"),
                                       (RuntimeError("the AI provider is down"), "failed"), (TimeoutError("slow"), "failed")]):
        folder = tmp_path / str(i)
        w = healthy(folder)
        w.said.default = answer
        to(w, 23.4)
        if i == 0:
            assert not is_open(w) and w.ex.trades[0]["reason"] == "ai" and holds(folder) == []         # the advisor's EXIT is simply done
            continue
        assert holds(folder) == [] and why in w.hold.view()["waiting"][TID]
        to(w, 24.05)
        assert not is_open(w) and w.ex.trades[0]["reason"] == "time", answer
        (d,) = holds(folder)
        assert d["kind"] == "denied" and d["code"] == "not_granted" and why in d["text"]


def test_the_review_is_retried_inside_the_window_after_a_technical_failure(tmp_path):
    w = healthy(tmp_path)
    w.said.answers.append(RuntimeError("one bad moment"))
    to(w, 23.3)
    assert holds(tmp_path) == []
    to(w, 23.3 + 16 / 60)                                            # the one retry, after the cooldown
    assert kinds(tmp_path) == [("G1", None)]
    to(w, 24.05)
    assert is_open(w)


@pytest.mark.parametrize("case", ["profit_too_small", "stop_below_breakeven", "halted", "reconciliation_old", "clock_off", "mock_mode", "costs_unknown"])
def test_the_advisor_saying_keep_is_not_enough_python_checks_the_rest(tmp_path, case):
    if case == "mock_mode":
        w = world6(tmp_path, UP, hold=HOLD_ON, mode="mock")
        w.said.default = dict(decision="HOLD")
        go(w, price=GOOD, seconds=1 * H)
    elif case == "stop_below_breakeven":
        w = world6(tmp_path, hold=HOLD_ON)                           # the stop was never moved: still 44260
        w.said.default = dict(decision="HOLD")
        go(w, price=GOOD, seconds=1 * H)
    else:
        w = healthy(tmp_path)
    price = 45700.0 if case == "profit_too_small" else GOOD          # +1.5%
    to(w, 23.2, price=price)                                         # (before the window)
    if case == "halted":
        w.guard.halt("emergency stop", "manual")
    elif case == "reconciliation_old":
        w.recon_age_extra = 500.0
    elif case == "clock_off":
        w.time.skew = 9.0
        w.watch.sample()
    elif case == "costs_unknown":
        w.layer.funding_state = lambda: dict(checked_until=None, error="funding read failed")
    to(w, 23.4, price=price)
    assert w.hold.grants(TID) == [], case
    if case in ("halted", "reconciliation_old"):
        return                                                       # (the halt / reconciliation path has its own closing rules, tested elsewhere)
    to(w, 24.05, price=price)
    assert not is_open(w), case
    assert w.ex.trades[0]["reason"] == "time", case
    assert kinds(tmp_path) == [("DENY", "not_acting" if case == "mock_mode" else "not_granted")], case
    if case == "mock_mode":                                          # the mock was not even asked for a holding review, and nothing was sent for it
        assert [r for r in records(tmp_path) if ":HOLD:" in str(r.get("trigger_event_id"))] == [] and w.actor is None


def test_a_decision_that_is_too_old_grants_nothing(tmp_path):
    w = healthy(tmp_path, hold=HoldConfig(extension_enabled=True, decision_max_age_minutes=10.0))
    w.m.hold = None                                                  # the grant step is held back ...
    to(w, 23.3)
    assert holds(tmp_path) == []
    w.m.hold = w.hold
    to(w, 23.6)                                                      # ... and 18 minutes later the decision is too old to use
    assert holds(tmp_path) == [] and "minutes old" in w.hold.view()["waiting"][TID]


def test_a_decision_about_something_else_is_not_an_extension_decision(tmp_path):
    """An ordinary HOLD (a milestone, an hour in) is not a holding-time review: it extends nothing."""
    w = world6(tmp_path, UP, dict(decision="HOLD"), hold=HoldConfig(extension_enabled=True, review_lead_minutes=5.0))
    w.said.default = RuntimeError("down")
    go(w, price=GOOD, seconds=1 * H)
    to(w, 23.5)
    assert holds(tmp_path) == []
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time"


# ====================================================================== while extended
def test_an_extended_trade_is_closed_when_its_period_ends_without_a_new_decision(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    w.said.default = RuntimeError("the AI provider is down")
    to(w, 27.4)
    to(w, 27.4 + 16 / 60)
    assert is_open(w)                                                # inside the period it paid for
    to(w, 28.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "hold_end" and stops(w) == {}
    assert kinds(tmp_path) == [("G1", None), ("END", "period_over")] and "failed" in holds(tmp_path)[-1]["text"]


@pytest.mark.parametrize("what, code", [("profit", "profit_lost"), ("halt", "halted"), ("costs", "stop_below_breakeven"), ("unknown", "breakeven_unknown")])
def test_an_extended_trade_is_closed_at_once_when_a_condition_fails(tmp_path, what, code):
    w = healthy(tmp_path)
    to(w, 23.4)
    to(w, 24.5)
    assert is_open(w)
    price = GOOD
    if what == "profit":
        price = 45700.0                                              # fell back to +1.5%: above the stop, below the +2% it must keep
    elif what == "halt":
        w.guard.halt("emergency stop", "manual")
    elif what == "costs":
        w.ex.legs["1:BTC"]["funding"] = -3.0                         # funding charged: the stop no longer covers the costs
    elif what == "unknown":
        w.layer.funding_state = lambda: dict(checked_until=None, error="funding read failed")
    go(w, price=price)
    # (a halt blocks new entries only; exits still run. So a halted bot does not keep a trade past its normal limit: it is closed at once)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "hold_end" and kinds(tmp_path)[-1] == ("END", code)


def test_the_stop_loss_still_works_on_an_extended_trade(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    to(w, 24.5)
    w.fx.trigger("S1-1-BTC-L-26122210-V2")                           # Binance fires the stop
    go(w, price=45000.0)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "sl" and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0


def test_exactly_one_stop_protects_the_trade_at_every_moment_of_an_extended_life(tmp_path):
    w = healthy(tmp_path)
    for h in (6, 12, 18, 23.4, 24.05, 26, 27.4, 28.05, 30):
        to(w, h)
        assert is_open(w) and stops(w) == SAFE_STOP, h
        assert float(w.fx.positions[("BTCUSDT", "LONG")]) == pytest.approx(0.0123)


def test_no_trade_is_extended_past_the_absolute_maximum(tmp_path):
    cfg = HoldConfig(extension_enabled=True, period_hours=4.0, absolute_max_hours=30.0)
    w = healthy(tmp_path, hold=cfg, daily_budget_usd=5.0)
    to(w, 23.4)
    to(w, 27.4)
    g = holds(tmp_path)
    assert [x["n"] for x in g] == [1, 2] and g[1]["until"] == "2026-12-23T16:20:00+00:00"        # the second period is cut at hour 30
    asked = len(w.said.asked)
    to(w, 29.5)
    assert len(w.said.asked) == asked                                # there is nothing left to grant: nobody is asked
    to(w, 30.02)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "hold_end" and kinds(tmp_path)[-1] == ("END", "absolute_max")
    for bad in (dict(absolute_max_hours=20.0), dict(absolute_max_hours=1000.0), dict(period_hours=0.2), dict(min_profit=-0.1),
                dict(review_lead_minutes=500.0), dict(extension_enabled="yes")):
        with pytest.raises(ValueError):
            HoldConfig.from_config(dict(dict(extension_enabled=True), **bad), normal_limit=24.0)
    with pytest.raises(ValueError):
        HoldConfig.from_config(dict(extension_enabled=True, absolute_max_hours=0), normal_limit=24.0)      # "no maximum" cannot be configured


# ====================================================================== restarts, and "never again"
def restart_hold(w, tmp_path, cfg=HOLD_ON):
    layer = ad.DecisionLayer(w.cfg, tmp_path / "state", Said(), w.layer.tick_of, 4.0, reader=w.layer.reader, exit_fee_rate=0.0005,
                             safety=lambda: w.safety(), funding_state=w.layer.funding_state)
    hold = ext.HoldPolicy(cfg, tmp_path / "state", normal_limit_hours=24.0, trades=lambda: tg.trades_from_legs(w.ex.legs), decider=layer,
                          safety=lambda: w.safety(), clock_ok=lambda: w.watch.view(2.0, 120.0))
    w.ex.book.hold_policy = w.m.hold = w.manager.hold = hold
    return hold


def test_a_granted_extension_survives_a_restart_and_is_not_granted_twice(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    hold = restart_hold(w, tmp_path)
    assert [g["n"] for g in hold.grants(TID)] == [1] and hold.review_due(tg.trades_from_legs(w.ex.legs)[0], w.now) is None
    to(w, 24.05)
    assert is_open(w) and len(holds(tmp_path)) == 1


def test_a_trade_that_failed_at_the_limit_can_never_be_extended_afterwards_even_after_a_restart(tmp_path):
    w = healthy(tmp_path)
    w.said.default = RuntimeError("down")
    to(w, 23.4)
    hold = w.hold
    pos = dict(key="1:BTC")
    assert hold.verdict(pos, w.now + pd.Timedelta(hours=1), GOOD) == (False, "time")          # the limit: denied, on the record
    assert kinds(tmp_path) == [("DENY", "not_granted")]
    w.said.default = dict(decision="HOLD")                           # the advisor comes back and says keep ...
    hold2 = restart_hold(w, tmp_path)
    assert hold2.denied(TID) and hold2.review_due(tg.trades_from_legs(w.ex.legs)[0], w.now) is None
    assert hold2.verdict(pos, w.now, GOOD) == (False, "time") and len(holds(tmp_path)) == 1                       # ... too late, for good


def test_an_ended_extension_stays_ended_after_a_restart(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    assert w.hold.verdict(dict(key="1:BTC"), w.now + pd.Timedelta(hours=5), GOOD) == (False, "hold_end")
    hold = restart_hold(w, tmp_path)
    assert hold.denied(TID) and hold.verdict(dict(key="1:BTC"), w.now, GOOD) == (False, "hold_end") and kinds(tmp_path) == [("G1", None), ("END", "period_over")]


# ====================================================================== what the owner sees
def test_every_extension_and_every_forced_closure_is_logged_with_its_reason(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    w.said.default = RuntimeError("down")
    to(w, 28.05)
    g, e = holds(tmp_path)
    assert "may stay until" in g["text"] and "the advisor said HOLD" in g["text"]
    assert g["advisor_reason"] == "test evidence" and g["advisor_decision"] == "HOLD" and g["limit_before"] == "2026-12-23T10:20:00+00:00"
    assert e["periods_granted"] == 1 and e["hours_since_entry"] == pytest.approx(28.05, abs=0.05) and "closed" in e["text"]
    v = w.m.snapshot()["manage"]["hold"]
    assert v["enabled"] is True and v["absolute_max_hours"] == 72.0 and v["last"]["kind"] == "ended" and v["extended"] == []
