"""Stop-loss 1.5 x ATR and take-profit 3 x ATR, fixed; Claude gives a SIGNAL only (owner's rule of 31 Dec 2026).

Every trade is opened with both, counted from the real fill. The take-profit is a price the BOT watches on the live price, never an order on
the exchange (the stop-loss stays the only protective order). Claude answers HOLD or EXIT and names no price. After a HOLD the bot sets both
prices anew at the same distances from the current price, each only if that is better for the trade; the stop is never loosened. When the price
has covered three quarters of the way to the take-profit Claude is asked ("near_target"); without an answer the profit is taken there.

The first parts test the pieces alone. The last part runs the real executor, monitor, decision layer and actor on the fake exchange
(tests/p6_helpers); the "advisor" there is a scripted stand-in, NOT Claude. No network anywhere.
"""
import pandas as pd
import pytest

from src.config import ExecConfig
from src.live import activity as av
from src.live import claude_advisor as ca
from src.live import claude_code_advisor as cca
from src.live import explain
from src.live import results as rs
from src.live import triggers as tg
from src.live.settings import ManageConfig
from tests.p3_helpers import SEC, T1, at, manager, reasons, trade
from tests.p3_helpers import records as trigger_records
from tests.p6_helpers import HOLD_ON, actions, go, holds, records, stops, wait, world6
from tests.test_dashboard_ai_status import PAGE as PAGE_FILE
from tests.test_live_book import book
from tests.test_live_book import go as book_go
from tests.test_live_orders import ALGO, sig, step
from tests.test_p3_triggers import look
from tests.test_s15_activity_log import NAMES, T, action, by_id, closed_row, decision, iso, open_row, trigger

PAGE = PAGE_FILE.read_text(encoding="utf-8")
SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
H = pd.Timedelta(hours=1)
HOUR = pd.Timestamp("2026-01-05 10:00", tz="UTC")
OLD = {"S-1-BTC-L-26122210-V2": ("0.0123", "44260")}           # world6: BTC long filled at 45010, ATR 500 -> stop 44260, take-profit 46510
TP0 = 46510.0



# ====================================================================== the rule on the book
def test_the_configured_distances_are_one_and_a_half_and_three_atr():
    c = ExecConfig()
    assert (c.sl_atr, c.tp_atr) == (1.5, 3.0)


@SIDES
def test_every_trade_is_opened_with_both_and_the_live_price_takes_the_profit(d):
    b = book()
    book_go(b, HOUR, w=float(d))
    p = b.positions["1:BTC"]
    assert p["sl"] == pytest.approx(1000 - d * 150) and p["tp"] == pytest.approx(1000 + d * 300)
    book_go(b, HOUR + 10 * pd.Timedelta(minutes=1), w=float(d), price=1000 + d * 299.0)
    assert "1:BTC" in b.positions                                              # one short of it: nothing
    book_go(b, HOUR + 11 * pd.Timedelta(minutes=1), w=float(d), price=1000 + d * 300.0)
    t = b.closed[-1]
    assert not b.positions and t["reason"] == "tp" and t["exit_price"] == 1000 + d * 300.0 and t["gross_pnl"] > 0


def test_after_a_take_profit_the_same_trade_may_open_again_from_the_next_hour_only():
    b = book()
    book_go(b, HOUR)
    book_go(b, HOUR + 10 * pd.Timedelta(minutes=1), price=1300.0)
    assert b.closed[-1]["reason"] == "tp"
    book_go(b, HOUR + 20 * pd.Timedelta(minutes=1), price=1300.0)
    assert not b.positions                                                     # same hour: no new entry
    book_go(b, HOUR + H + pd.Timedelta(minutes=1), price=1300.0)
    assert "1:BTC" in b.positions and b.positions["1:BTC"]["tp"] == pytest.approx(1600)        # a new trade, with its own stop and take-profit


def test_a_trade_without_a_take_profit_is_never_closed_by_one():
    b = book()
    book_go(b, HOUR)
    b.positions["1:BTC"]["tp"] = None                                          # as a trade from before the rule, until it is given one
    book_go(b, HOUR + 10 * pd.Timedelta(minutes=1), price=5000.0)
    assert "1:BTC" in b.positions


def test_the_texts_know_the_new_exit_reason():
    assert explain.exit_text("tp", 5.0) == "Price reached the take-profit, so the bot took the profit."
    assert "tp" in rs.EXIT_KEYS and rs.EXIT_LABEL["tp"] == "take-profit" and "exits_take_profit" in rs.CSV_COLUMNS
    assert 'tp:"Take-profit"' in PAGE and '["Stop / target", "num"]' in PAGE and '["Take-profit", t.tp == null' in PAGE
    assert "does not have" not in PAGE                                         # the page no longer says Version 2 has no take-profit


# ====================================================================== Claude gives a signal, never a price
def test_claude_has_two_words_and_no_field_for_a_price():
    assert ca.SCHEMA["properties"]["decision"]["enum"] == ["HOLD", "EXIT"] and set(ca.SCHEMA["properties"]) == {"trigger", "decision", "reason"}
    assert ca.RealAdvisor.signal_only is True and cca.ClaudeCodeAdvisor.signal_only is True
    for must in ("the program calculates the prices", "Do not name a price", "stop-loss 1.5 x ATR behind it, take-profit\n  3 x ATR in front of it"):
        assert must in ca.SYSTEM, must


def test_an_answer_that_names_a_stop_price_is_thrown_away_and_changes_nothing(tmp_path):
    w = world6(tmp_path, dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1), prices_follow=True)
    w.said.signal_only = True                                                  # as the two real advisors
    n = len(w.writes())
    go(w, price=45500.0)
    (r,) = records(tmp_path)
    assert (r["outcome"], r["code"]) == ("rejected", "names_a_price") and w.writes()[n:] == [] and stops(w) == OLD and actions(tmp_path) == []


# ====================================================================== the trigger "near_target"
def quiet(tmp_path, **cfg):
    return manager(tmp_path, cooldown_minutes=0, milestones=(0.9,), pullback_without_atr=0.5, **cfg)


@SIDES
def test_the_advisor_is_asked_once_when_three_quarters_of_the_way_are_covered(tmp_path, d):
    m, t = quiet(tmp_path), dict(trade(d), tp=at(d, 100, 0.08))                # entry 100, take-profit 8 away: "near" from 6 on
    look(m, T1, t, at(d, 100, 0.0599))
    assert reasons(tmp_path) == []
    look(m, T1 + 20 * SEC, t, at(d, 100, 0.0601))
    look(m, T1 + 40 * SEC, t, at(d, 100, 0.07))                                # still near the same take-profit: not asked again
    look(m, T1 + 60 * SEC, t, at(d, 100, 0.03))
    look(m, T1 + 80 * SEC, t, at(d, 100, 0.0601))
    assert reasons(tmp_path) == [[f"NEARTP:{at(d, 100, 0.08):g}"]]
    (g,) = trigger_records(tmp_path, "trigger")
    r = g["reasons"][0]
    assert r["type"] == "near_target" and r["evidence"] == "observed" and r["take_profit"] == at(d, 100, 0.08)
    assert r["distance_left"] == pytest.approx(0.0199, abs=1e-4) and r["distance_when_set"] == pytest.approx(0.08)
    assert g["picture"]["position"]["take_profit"] == at(d, 100, 0.08)
    assert g["picture"]["observed"]["distance_to_take_profit"] == pytest.approx(d * (at(d, 100, 0.08) - at(d, 100, 0.0601)) / at(d, 100, 0.0601), abs=1e-5)


@SIDES
def test_a_new_take_profit_is_measured_from_where_the_price_was_when_it_was_set(tmp_path, d):
    m, t = quiet(tmp_path), dict(trade(d), tp=at(d, 100, 0.08))
    look(m, T1, t, at(d, 100, 0.065))                                          # near the first one
    t2 = dict(t, tp=at(d, 100, 0.12))                                          # a HOLD moved it on while the price was at +6.5%
    look(m, T1 + 20 * SEC, t2, at(d, 100, 0.065))
    look(m, T1 + 40 * SEC, t2, at(d, 100, 0.10))                               # 5.5 to go from there; "near" at 1.375 left = +10.625%
    assert len(reasons(tmp_path)) == 1
    look(m, T1 + 60 * SEC, t2, at(d, 100, 0.107))
    assert reasons(tmp_path) == [[f"NEARTP:{at(d, 100, 0.08):g}"], [f"NEARTP:{at(d, 100, 0.12):g}"]]


def test_no_take_profit_no_such_trigger_and_the_share_is_a_checked_setting(tmp_path):
    m, t = quiet(tmp_path), trade(1)
    look(m, T1, t, 150.0)
    assert reasons(tmp_path) == []
    assert ManageConfig().target_distance_left == 0.25 and ManageConfig.from_config(dict(target_distance_left=0.4)).target_distance_left == 0.4
    for bad in (0, 1, "0.25", True):
        with pytest.raises(ValueError, match="target_distance_left"):
            ManageConfig.from_config(dict(target_distance_left=bad))


# ====================================================================== the whole bot on the fake exchange
def test_the_take_profit_comes_from_the_real_fill_and_no_order_is_placed_for_it(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    leg = w.ex.legs["1:BTC"]
    assert leg["entry_price"] == 45010.0 and leg["sl_price"] == "44260" and leg["tp_price"] == "46510"
    assert w.ex.book.positions["1:BTC"]["tp"] == TP0 and stops(w) == OLD
    assert len(w.fx.algos) == 1                                                # the stop-loss is the only protective order
    row = next(r for r in w.m.snapshot()["desk"]["open"] if r["coin"] == "BTC")
    assert row["tp"] == TP0 and row["sl"] == 44260.0 and row["reward"] == pytest.approx(1500 * 0.0123, abs=0.01)


def test_after_a_hold_the_bot_moves_both_prices_to_the_fixed_distances_from_the_current_price(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"), prices_follow=True)
    n = len(w.writes())
    go(w, price=45500.0)                                                       # +1%: Claude is asked and says HOLD, nothing more
    (r,), (a,) = records(tmp_path), actions(tmp_path)
    assert r["decision"] == "HOLD" and r["stop_price"] is None and r["act"] is True
    assert a["done"] and a["result"] == "moved" and (a["stop_from"], a["stop_to"], a["target_from"], a["target_to"]) == (44260.0, 44750.0, TP0, 47000.0)
    assert a["atr"] == 500.0                                                   # 45500 - 1.5 x 500 and 45500 + 3 x 500
    leg, p = w.ex.legs["1:BTC"], w.ex.book.positions["1:BTC"]
    assert (leg["sl_price"], leg["tp_price"]) == ("44750", "47000") and (p["sl"], p["tp"]) == (44750.0, 47000.0) and leg["book_pos"]["tp"] == 47000.0
    assert list(stops(w).values()) == [("0.0123", "44750")] and [m for m, _ in w.writes()[n:]] == ["DELETE", "POST"]       # one stop replacement, no other order
    assert w.said.asked[0]["rules"]["current_take_profit"] == TP0 and w.layer.history_of(r["trade"])[0]["done"] == "done: moved"


def test_the_trade_is_carried_on_by_holds_and_ends_at_the_last_take_profit(tmp_path):
    w = world6(tmp_path, prices_follow=True)                                   # HOLD, every time it is asked
    for price in (45500.0, 46200.0, 46900.0):
        go(w, price=price, seconds=20 * 60)
    p = w.ex.book.positions["1:BTC"]
    assert p["tp"] == 48400.0 and p["sl"] == 46150.0 and not w.ex.trades       # 46900 + 1500 and 46900 - 750: far past the first take-profit (46510)
    w.said.default = RuntimeError("no answer")                                 # from here Claude does not answer
    go(w, price=48390.0, seconds=20 * 60)
    assert w.ex.legs["1:BTC"]["state"] == "OPEN"
    go(w, price=48410.0, seconds=20 * 60)
    t = w.ex.trades[-1]
    assert t["reason"] == "tp" and t["tp"] == "48400" and "1:BTC" not in w.ex.book.positions and not w.guard.halted()


def test_claude_is_asked_near_the_take_profit_and_exit_takes_the_profit_there_and_then(tmp_path):
    w = world6(tmp_path, dict(decision="EXIT"), prices_follow=True)
    go(w, price=46200.0, seconds=5 * 3600)                                     # entry 45010, take-profit 46510: more than three quarters of the way
    assert "near_target" in [x["type"] for x in w.said.asked[0]["reasons"]] and w.said.asked[0]["picture"]["position"]["take_profit"] == TP0
    assert w.ex.trades[-1]["reason"] == "ai" and "1:BTC" not in w.ex.book.positions


def test_without_an_answer_the_profit_is_taken_at_the_take_profit(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    w.said.default = RuntimeError("the service is down")
    n = len(w.writes())
    go(w, price=46200.0)
    assert w.ex.legs["1:BTC"]["state"] == "OPEN" and w.writes()[n:] == []
    go(w, price=46520.0)
    assert w.ex.trades[-1]["reason"] == "tp" and [m for m, _ in w.writes()[n:]] == ["DELETE", "POST"]       # its stop is removed, then it is sold
    assert not w.guard.halted()


def test_a_hold_after_a_fall_changes_neither_price(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    go(w, price=45500.0)                                                       # stop 44750, take-profit 47000
    n = len(w.writes())
    go(w, price=44900.0, seconds=20 * 60)                                      # fell back, close to the stop: asked again, HOLD again
    assert len(w.said.asked) == 2 and w.writes()[n:] == []
    a = actions(tmp_path)[-1]
    assert a["done"] and a["result"] == "kept" and a["stop_to"] is None and a["target_to"] is None
    p = w.ex.book.positions["1:BTC"]
    assert (p["sl"], p["tp"]) == (44750.0, 47000.0)                            # 44900 - 750 would be a looser stop: never


@SIDES
def test_the_calculation_uses_the_newest_atr_of_the_strategys_own_candles(tmp_path, d):
    w = world6(tmp_path, prices_follow=True)
    leg = w.ex.legs["1:BTC"]
    leg["dir"] = d
    w.ex.atr_now.clear()
    lv = w.ex.levels("1:BTC", 45500.0)
    assert (lv["atr"], lv["atr_from"]) == (500.0, "entry") and (lv["stop"], lv["target"]) == (45500.0 - d * 750, 45500.0 + d * 1500)
    step(w.ex, w.now, sig(atr=400.0), price=45010.0)                           # a new candle: the ATR is 400 now
    lv = w.ex.levels("1:BTC", 45500.0)
    assert (lv["atr"], lv["atr_from"]) == (400.0, "newest candle") and (lv["stop"], lv["target"]) == (45500.0 - d * 600, 45500.0 + d * 1200)
    for bad in (None, float("nan"), -1.0, "x"):
        assert w.ex.levels("1:BTC", bad) is None
    assert w.ex.levels("9:BTC", 45500.0) is None


def test_a_wider_atr_never_loosens_the_stop(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    w.ex.atr_now["1:BTC"] = 1200.0                                             # 45500 - 1800 = 43700 is looser than 44260
    n = len(w.writes())
    go(w, price=45500.0)
    p = w.ex.book.positions["1:BTC"]
    assert p["sl"] == 44260.0 and w.writes()[n:] == [] and p["tp"] == 49100.0 and actions(tmp_path)[-1]["result"] == "moved"      # the take-profit alone


@pytest.mark.parametrize("how, code", [("halt", "halted"), ("not_armed", "not_armed"), ("no_price", "no_price"), ("no_levels", "no_levels"),
                                       ("expired", "mark_expired"), ("quantity", "qty_changed")])
def test_after_a_hold_nothing_moves_when_a_check_fails(tmp_path, how, code):
    w = world6(tmp_path, prices_follow=True)
    w.m.actor = None                                                           # the answer is recorded; the actor runs a moment later
    w.cycle(price=45500.0)
    wait(w.layer)
    w.manager.answers(w.now, tg.trades_from_legs(w.ex.legs), w.m._demo_prices().copy(), True)
    n = len(w.writes())
    if how == "halt":
        w.guard.halt("emergency stop pressed", "manual")
    elif how == "not_armed":
        w.actor.armed = lambda: False
    elif how == "no_price":
        w.actor.price_of = lambda symbol: None
    elif how == "no_levels":
        w.ex.levels = lambda key, price: None
    elif how == "expired":
        real = w.layer.timer
        w.layer.timer = lambda: real() + 6.0
    elif how == "quantity":
        w.ex.legs["1:BTC"]["remaining"] = "0.0100"
    w.actor.step(w.now)
    (a,) = actions(tmp_path)
    p = w.ex.book.positions["1:BTC"]
    assert a["done"] is False and a["code"] == code and w.writes()[n:] == [] and (p["sl"], p["tp"]) == (44260.0, TP0)


def test_when_the_stop_cannot_be_moved_the_take_profit_stays_too(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    w.fx.script += [("DELETE", ALGO, ("http", 400, -1111))] * 3                # Binance refuses the cancel: the old stop stays active
    go(w, price=45500.0)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"].startswith("replace_") and stops(w) == OLD and w.ex.book.positions["1:BTC"]["tp"] == TP0


def test_with_execute_off_a_hold_moves_nothing(tmp_path):
    w = world6(tmp_path, execute=False, prices_follow=True)
    n = len(w.writes())
    go(w, price=45500.0)
    (r,) = records(tmp_path)
    p = w.ex.book.positions["1:BTC"]
    assert not r.get("act") and w.writes()[n:] == [] and w.layer.outbox == [] and (p["sl"], p["tp"]) == (44260.0, TP0)


def test_with_a_time_limit_a_hold_both_moves_the_prices_and_keeps_the_trade(tmp_path):
    w = world6(tmp_path, prices_follow=True, hold=HOLD_ON)
    go(w, price=46400.0, seconds=3600)                                         # stop 45650: past breakeven with costs (45073.1)
    assert w.ex.book.positions["1:BTC"]["sl"] == 45650.0
    go(w, price=46400.0, seconds=int(22.4 * 3600))
    go(w, price=46400.0, seconds=int(0.7 * 3600))
    assert "1:BTC" in w.ex.book.positions and [h["kind"] for h in holds(tmp_path)] == ["grant"]


def test_set_target_refuses_what_is_not_this_open_trade(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    ex, tid = w.ex, w.ex.legs["1:BTC"]["ids"]["E"]
    assert not ex.set_target("1:BTC", "E-other", 47000.0, w.now) and not ex.set_target("9:BTC", tid, 47000.0, w.now)
    assert not ex.set_target("1:BTC", tid, float("nan"), w.now) and not ex.set_target("1:BTC", tid, -1.0, w.now)
    assert ex.book.positions["1:BTC"]["tp"] == TP0
    assert ex.set_target("1:BTC", tid, 47000.04, w.now)                        # rounded onto the price grid (0.1)
    assert ex.legs["1:BTC"]["tp_price"] == "47000" and ex.legs["1:BTC"]["target_moves"][-1]["old"] == "46510"


def test_a_trade_from_before_the_rule_is_given_one_from_its_own_first_stop(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    leg, p = w.ex.legs["1:BTC"], w.ex.book.positions["1:BTC"]
    for box in (leg, leg["book_pos"], p):                                      # as the records of a trade opened before 31 Dec 2026
        for k in ("tp", "tp_price", "tp_dist"):
            box.pop(k, None)
    leg["stop_moves"] = [dict(old="44260", new="45100")]                       # its stop was moved since; the FIRST stop gives the distance
    leg["sl_price"], p["sl"] = "45100", 45100.0
    w.ex._give_targets()
    assert leg["tp_price"] == "46510" and p["tp"] == TP0 and leg["book_pos"]["tp"] == TP0          # 45010 + 2 x (45010 - 44260)
    w.ex._give_targets()
    assert leg["tp_price"] == "46510"                                          # only once


def test_the_prices_survive_a_restart(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    go(w, price=45500.0)
    again = type(w.ex)(w.ex.folder, w.ex.book.cfg, w.ex.rules, lambda gate: w.ex.client, w.ex.state_dir, None)
    leg, p = again.legs["1:BTC"], again.book.positions["1:BTC"]
    assert (leg["sl_price"], leg["tp_price"]) == ("44750", "47000") and (p["sl"], p["tp"]) == (44750.0, 47000.0)


# ====================================================================== the activity log
def build(**kw):
    return av.build(names=NAMES, **kw)


def after_hold(act=None, **kw):
    trig = trigger(reasons=(dict(type="near_target"),))
    dec = decision(trig, act=True, **kw)
    acts = {} if act is None else by_id(action(dec, **act))
    out = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(dec), actions=acts)
    return next(r for r in out["rows"] if r["kind"] == "claude"), out["claude"]["total"]


def test_the_log_says_what_the_bot_did_with_the_prices_after_a_hold():
    row, n = after_hold(dict(result="moved", stop_from=1595.5, stop_to=1610.0, target_from=1728.9, target_to=1790.0))
    assert row["title"] == "Claude: hold, prices moved" and row["tone"] == "up" and "because the price came close to its take-profit" in row["text"]
    assert row["text"].endswith("The bot then moved the stop-loss from 1,595.50 to 1,610.00 and take-profit from 1,728.90 to 1,790.00 (1.5 x and 3 x ATR from the price).")
    assert (n["hold"], n["moved"], n["done"]) == (1, 1, 1)
    row, n = after_hold(dict(result="moved", stop_from=1595.5, stop_to=None, target_from=1728.9, target_to=1790.0))
    assert "The bot then moved the take-profit from 1,728.90 to 1,790.00" in row["text"] and "stop-loss from" not in row["text"] and n["moved"] == 0
    row, n = after_hold(dict(result="kept", stop_to=None, target_to=None))
    assert row["title"] == "Claude: hold" and "The bot kept the stop-loss and take-profit" in row["text"] and n["done"] == 0
    row, _ = after_hold(dict(done=False, code="halted", why="trading is halted", stop_to=None))
    assert "The bot did not update the stop-loss and take-profit: " in row["text"] and "trading is halted" in row["text"].lower()
    row, _ = after_hold()
    assert "were not updated yet" in row["text"]


def test_a_trade_closed_at_its_take_profit_reads_as_that():
    row = closed_row(net=3.21, reason="tp", closed_by="bot", exit_text=explain.exit_text("tp", 9.0), at=T)
    close = build(history=[row])["rows"][0]
    assert close["title"] == "Closed" and close["tone"] == "up" and "Price reached the take-profit, so the bot took the profit." in close["text"]
    assert iso(T)                                                              # (helpers of the activity tests are used as they are)
