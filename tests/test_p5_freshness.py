"""Phase 5: an accepted decision is marked "actionable" only when the stop was read from Binance DEMO right then and is exactly the
stop the question was about. The read is at most 5 seconds old, the mark lives at most 5 seconds from that read, and nothing acts on it.
"""
import ast
import json

import httpx
import pytest

from src.live import decisions as dc
from src.live import stop_check as sc
from src.live.demo import DemoClient, ReadOnlyViolation
from src.live.settings import AIConfig
from tests.p3_helpers import MIN, SEC, T1, TID, trade
from tests.p5_helpers import TRG, UPDATE, Clock, Hang, Rows, lines, look, setup5, stop_row
from tests.test_live_demo import settings
from tests.test_p3_isolation import SRC
from tests.test_p4_decisions import Scripted

SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])


def reading(rows, started=100.0, ok=True, error=""):
    return dict(ok=ok, rows=rows, error=error, started=started, started_wall=5000.0, took=0.1)


def judge(t, rows, stop=None, now=100.5, max_age=5.0, **read):
    return sc.judge(reading(rows, **read), trade=t, stop_at_request=t["sl"] if stop is None else stop, now=now, max_age=max_age)


# ====================================================================== the comparison itself
@SIDES
def test_the_stop_on_the_exchange_is_exactly_the_one_in_the_records(d):
    t = trade(d)
    j = judge(t, [stop_row(t)])
    assert j["ok"] is True and j["code"] == "" and j["age"] == 0.5
    assert j["seen"] == dict(id=t["stop_id"], price=str(t["sl"]), qty="0.003", status="NEW", side="SELL" if d > 0 else "BUY",
                             position_side="LONG" if d > 0 else "SHORT", symbol="BTCUSDT")


@SIDES
@pytest.mark.parametrize("change, code", [
    (dict(triggerPrice="95.5"), "stop_price_differs"), (dict(quantity="0.004"), "stop_qty_differs"), (dict(quantity="0.002"), "stop_qty_differs"),
    (dict(algoStatus="FINISHED"), "stop_not_live"), (dict(algoStatus="CANCELED"), "stop_not_live"), (dict(algoStatus=""), "stop_not_live"),
    (dict(algoStatus="TRIGGERING"), "stop_not_live"), (dict(actualOrderId="778899"), "stop_not_live"),
    (dict(symbol="ETHUSDT"), "stop_wrong_side"), (dict(positionSide="BOTH"), "stop_wrong_side"),
    (dict(triggerPrice=None), "stop_price_differs"), (dict(quantity=None), "stop_qty_differs"), (dict(triggerPrice="abc"), "stop_price_differs"),
])
def test_any_difference_between_exchange_and_records_is_not_actionable(d, change, code):
    t = trade(d)
    j = judge(t, [stop_row(t, **change)])
    assert j["ok"] is False and j["code"] == code and j["seen"] is not None and j["why"]


@SIDES
def test_a_stop_on_the_wrong_side_is_not_actionable(d):
    t = trade(d)
    assert judge(t, [stop_row(t, side="BUY" if d > 0 else "SELL")])["code"] == "stop_wrong_side"
    assert judge(t, [stop_row(t, positionSide="SHORT" if d > 0 else "LONG")])["code"] == "stop_wrong_side"


def test_the_stop_is_not_among_the_open_orders():
    t = trade()
    assert judge(t, [])["code"] == "stop_not_on_exchange"
    other = stop_row(trade(tid="E-2-BTC-L-26122210-V2"))                     # another strategy's stop on the same coin is not this trade's
    assert judge(t, [other])["code"] == "stop_not_on_exchange"
    assert judge(t, [other, stop_row(t)])["ok"] is True                      # ... and does not disturb it


@pytest.mark.parametrize("extra", ["S1-", "S2-", "S17-"])
def test_two_open_stops_for_one_trade_are_not_actionable(extra):
    t = trade()
    twin = stop_row(t, clientAlgoId=extra + TID[2:])                         # a replaced stop that was never cancelled, or one made twice
    j = judge(t, [stop_row(t), twin])
    assert j["ok"] is False and j["code"] == "stop_duplicate"
    assert judge(t, [stop_row(t), stop_row(t)])["code"] == "stop_duplicate"  # the same id listed twice
    assert judge(dict(t, stop_id=extra + TID[2:]), [twin])["ok"] is True     # a replaced stop alone is this trade's stop


def test_the_question_was_about_a_different_stop_than_the_trade_has_now():
    t = trade(sl=97.0)
    assert judge(t, [stop_row(t)], stop=96.0)["code"] == "stop_price_differs"            # asked about 96, the exchange shows 97
    assert judge(dict(t, sl=98.0), [stop_row(t)], stop=97.0)["code"] == "stop_price_differs"   # the records moved on to 98 meanwhile
    assert judge(t, [stop_row(t, triggerPrice="97.00")])["ok"] is True                   # the same price written differently is the same price


@pytest.mark.parametrize("change", [dict(stop_confirmed=False), dict(stop_id=None), dict(stop_id="")])
def test_without_a_confirmed_stop_in_the_records_nothing_is_actionable(change):
    t = dict(trade(), **change)
    assert judge(t, [stop_row(trade())])["code"] == "no_confirmed_stop"
    assert sc.judge(reading([stop_row(trade())]), trade=trade(), stop_at_request=None, now=100.5, max_age=5)["code"] == "no_confirmed_stop"


@pytest.mark.parametrize("now, ok", [(100.0, True), (104.9, True), (105.0, True), (105.01, False), (160.0, False), (99.0, False)])
def test_a_reading_older_than_five_seconds_does_not_count(now, ok):
    t = trade()
    j = judge(t, [stop_row(t)], now=now)
    assert j["ok"] is ok and (ok or j["code"] == "stop_read_old")           # 99.0: a reading "from the future" is not trusted either


def test_the_limit_can_be_shortened_but_never_lengthened():
    t = trade()
    assert judge(t, [stop_row(t)], now=102.5, max_age=2.0)["code"] == "stop_read_old"
    assert judge(t, [stop_row(t)], now=106.0, max_age=600.0)["code"] == "stop_read_old"       # 5 seconds is the most, whatever is asked for
    assert sc.MAX_SECONDS == 5.0
    for name in ("stop_fresh_seconds", "actionable_seconds"):
        assert getattr(AIConfig(), name) == 5.0
        for bad in (5.01, 10, 0.1, 0, -1, True, "5"):
            with pytest.raises(ValueError):
                AIConfig.from_config({"mode": "mock", name: bad})
        assert getattr(AIConfig.from_config({"mode": "mock", name: 2}), name) == 2.0


def test_no_reading_or_a_failed_one_is_not_actionable():
    t = trade()
    assert sc.judge(None, trade=t, stop_at_request=t["sl"], now=1, max_age=5)["code"] == "no_stop_read"
    j = judge(t, [], ok=False, error="DemoError: timeout")
    assert j["code"] == "stop_read_failed" and "timeout" in j["why"]


def test_the_comparison_never_raises():
    for junk in (dict(), dict(ok=True), dict(ok=True, rows=None, started=1), dict(ok=True, rows=[None, 5], started=1), dict(ok=True, rows=[{}], started="x")):
        j = sc.judge(junk, trade=trade(), stop_at_request=96.0, now=2.0, max_age=5)
        assert j["ok"] is False
    assert sc.judge(reading([stop_row(trade())]), trade={}, stop_at_request=96.0, now=100.5, max_age=5)["code"] == "check_error"


# ====================================================================== the read
def test_the_reader_makes_one_allow_listed_get_and_never_raises(monkeypatch):
    monkeypatch.setenv("V2_BINANCE_DEMO_API_SECRET", "abcdef0123456789abcdef0123456789")
    c = Clock()
    rows = Rows([dict(clientAlgoId="S-1")], c, takes=0.4)
    r = sc.StopReader(rows, clock=c, timer=c).read()
    assert r["ok"] and r["rows"] == [dict(clientAlgoId="S-1")] and r["started"] == 1000.0 and r["took"] == pytest.approx(0.4)
    assert rows.calls == [("futures", "/fapi/v1/openAlgoOrders", None)]
    rows.fail = RuntimeError("boom secret abcdef0123456789abcdef0123456789")
    r = sc.StopReader(rows, clock=c, timer=c).read()
    assert r["ok"] is False and r["rows"] == [] and "boom" in r["error"] and "abcdef0123456789" not in r["error"]
    for odd in ({"code": -1}, None, [1, 2], "text"):
        class Odd:
            def _signed(self, *a):
                return odd
        assert sc.StopReader(Odd()).read()["ok"] is False


def test_through_the_real_demo_client_it_is_a_get_on_the_demo_host_and_nothing_else():
    seen = []

    def handler(request):
        seen.append((request.method, request.url.host, request.url.path))
        return httpx.Response(200, json=[] if request.url.path.endswith("openAlgoOrders") else dict(serverTime=1))
    cl = DemoClient(settings(), transport=httpx.MockTransport(handler))
    assert sc.StopReader(cl).read()["ok"] is True
    assert seen and all(m == "GET" and host == "demo-fapi.binance.com" for m, host, _ in seen) and seen[-1][2] == "/fapi/v1/openAlgoOrders"
    assert not hasattr(cl, "request") and not hasattr(cl, "_write")                # the read-only client has no way to send an order
    with pytest.raises(ReadOnlyViolation):
        cl._signed("futures", "/fapi/v1/algoOrder")                                # the order path itself is not on its list


def test_stop_check_py_cannot_change_anything():
    text = (SRC / "stop_check.py").read_text(encoding="utf-8")
    tree = ast.parse(text)
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add(n.module or "")
    assert mods == {"__future__", "re", "time", "decimal", "settings"}
    code = "\n".join(ast.unparse(n) for n in tree.body if not (isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant)))      # without the notes
    for word in ("POST", "DELETE", "PUT", "replace_stop", "request(", "cancel", "httpx", "open(", "write"):
        assert word not in code, word
    assert code.count("client.") == 1 and "client._signed('futures', STOP_PATH)" in code


def test_what_blocks_everything():
    class Guard:
        def __init__(self, h=None):
            self.h = h

        def halted(self):
            return self.h

    class Rec:
        def __init__(self, ok):
            self.ok = ok
    assert sc.safety_block(Guard(), lambda: Rec(True)) == ""
    assert "halted" in sc.safety_block(Guard(dict(reason="x")), lambda: Rec(True))
    assert "not clean" in sc.safety_block(Guard(), lambda: Rec(False)) and "not clean" in sc.safety_block(Guard(), lambda: Rec(None))
    assert "no reconciliation" in sc.safety_block(Guard(), lambda: None)
    assert sc.safety_block(None, lambda: Rec(True)) and "cannot be read" in sc.safety_block(Guard(), lambda: 1 / 0)


# ====================================================================== in the decision layer
@SIDES
def test_an_accepted_stop_move_is_marked_actionable_for_at_most_five_seconds_and_nothing_else_happens(tmp_path, d):
    t = trade(d, sl=100 - 3 * d)
    e = setup5(tmp_path, t=t)
    look(e, T1, 100 + 1.2 * d)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["decision"] == "UPDATE_STOP_LOSS" and r["actionable"] is True and r["actionable_code"] == ""
    assert r["executed"] is False and "recorded only, not done" in r["would_do"] and r["stop_kept"] == 100 - 3 * d
    assert r["stop_seen"]["id"] == t["stop_id"] and r["stop_seen"]["price"] == str(t["sl"]) and r["stop_read_age"] == 0.0
    assert r["valid_until_wall"] == 1000.0 + 5.0 and len(e.rows.calls) == 1               # ONE read, and the mark ends 5 s after it STARTED
    assert sc.mark_alive(r, 1000.0) and sc.mark_alive(r, 1004.99) and not sc.mark_alive(r, 1005.0) and not sc.mark_alive(r, 2000.0)
    assert t["sl"] == 100 - 3 * d and e.m.view()["ai"]["last_decision"]["actionable"] is True and e.m.view()["ai"]["last_decision"]["executed"] is False


def test_the_mark_can_be_made_shorter_and_counts_from_the_start_of_a_slow_read(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE), actionable_seconds=2.0)
    e.rows.takes = 1.5                                                        # the read itself took 1.5 s
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["actionable"] is True and r["stop_read_age"] == 1.5 and r["valid_until_wall"] == 1000.0 + 2.0      # only half a second is left of it
    assert not sc.mark_alive(r, 1002.0)


@pytest.mark.parametrize("takes, fresh, alive, code", [(5.5, 5.0, 5.0, "stop_read_old"), (2.5, 2.0, 5.0, "stop_read_old"), (2.5, 5.0, 2.0, "mark_expired")])
def test_a_read_that_took_too_long_marks_nothing(tmp_path, takes, fresh, alive, code):
    e = setup5(tmp_path, Scripted(UPDATE), stop_fresh_seconds=fresh, actionable_seconds=alive)
    e.rows.takes = takes
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == code and r["valid_until_wall"] is None
    assert not sc.mark_alive(r, 0.0)


@pytest.mark.parametrize("answer", [dict(decision="HOLD"), dict(decision="UPDATE_STOP_LOSS", stop_price=96.0), dict(decision="EXIT"), "not json"],
                         ids=["hold", "unsafe stop", "exit before 4h", "bad json"])
def test_an_answer_that_changes_nothing_gets_no_mark_and_hold_or_garbage_not_even_a_read(tmp_path, answer):
    """Phase 6: the stop is read by the side worker as soon as an answer ASKS for a change, before Python has judged it (so the loop
    never waits for Binance). A read for an answer that is then refused is harmless: it is a GET, and no mark comes of it."""
    e = setup5(tmp_path, Scripted(answer))
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert (e.rows.calls == []) is (answer == "not json" or answer["decision"] == "HOLD")
    assert r["actionable"] is False and r["valid_until"] is None and r["stop_seen"] is None and not sc.mark_alive(r, 0.0)


def test_an_accepted_exit_is_checked_the_same_way(tmp_path):
    e = setup5(tmp_path, Scripted(dict(decision="EXIT")))
    e.trade["fill_time"] = (T1 - 5 * 60 * MIN).isoformat()                    # held 5 hours
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["decision"] == "EXIT" and r["outcome"] == "accepted" and r["actionable"] is True and r["executed"] is False and len(e.rows.calls) == 1
    assert "would close the trade (recorded only, not done)" == r["would_do"]


@pytest.mark.parametrize("rows, code", [
    ([], "stop_not_on_exchange"), (None, "no_stop_read"),
    ("price", "stop_price_differs"), ("qty", "stop_qty_differs"), ("fired", "stop_not_live"), ("twin", "stop_duplicate"),
])
def test_when_the_exchange_does_not_show_exactly_that_stop_the_decision_is_recorded_but_not_actionable(tmp_path, rows, code):
    t = trade(sl=97.0)
    made = {"price": [stop_row(t, triggerPrice="96.5")], "qty": [stop_row(t, quantity="0.005")], "fired": [stop_row(t, algoStatus="FINISHED")],
            "twin": [stop_row(t), stop_row(t, clientAlgoId="S1-" + TID[2:])]}
    made = made[rows] if isinstance(rows, str) else rows
    e = setup5(tmp_path, Scripted(UPDATE), rows=made, t=t)
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["decision"] == "UPDATE_STOP_LOSS" and r["actionable"] is False and r["actionable_code"] == code
    assert r["executed"] is False and r["stop_kept"] == 97.0 and r["valid_until"] is None and not sc.mark_alive(r, 0.0)
    look(e, T1 + 20 * MIN, 101.2)
    assert len(lines(tmp_path)) == 1                                          # not retried: the decision is settled, only never actionable


def test_a_failed_read_is_not_actionable_and_stops_nothing(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE))
    e.rows.fail = httpx.ConnectTimeout("slow")
    st = look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "stop_read_failed" and "ConnectTimeout" in r["actionable_why"]
    assert st["to_decide"] == [] and e.layer.error == "" and st["milestones"]["M1"]["state"] == "logged"


@pytest.mark.parametrize("block", ["the last reconciliation was not clean", "no reconciliation has run yet"])
def test_while_reconciliation_is_not_clean_nothing_is_actionable(tmp_path, block):
    e = setup5(tmp_path, Scripted(UPDATE))
    e.state["block"] = block
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "safety_block" and r["actionable_why"] == block
    assert r["stop_seen"] is None and r["valid_until"] is None                # (the side worker's read, if any, is not even looked at)


def test_a_halt_that_comes_during_the_stop_read_still_blocks_the_mark(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE))
    real = e.rows._signed

    def read_then_halt(*a):
        e.state.update(block="trading is halted")                             # (halted itself is looked at before the answer is checked)
        return real(*a)
    e.rows._signed = read_then_halt
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["actionable"] is False and r["actionable_code"] == "safety_block"      # Phase 6: the read is over before the safety state is looked at


def test_without_a_safety_view_or_with_a_broken_one_nothing_is_actionable(tmp_path):
    e = setup5(tmp_path / "a", Scripted(UPDATE), safety=None)
    look(e, T1, 101.2)
    (r,) = lines(tmp_path / "a")
    assert r["outcome"] == "accepted" and r["actionable"] is False and r["actionable_code"] == "safety_block" and r["stop_seen"] is None
    e = setup5(tmp_path / "b", Scripted(UPDATE), safety=lambda: 1 / 0)       # unreadable counts as halted: not even a question is sent
    look(e, T1, 101.2)
    assert lines(tmp_path / "b", None) == [] and "halted" in e.layer.deferred


def test_during_a_halt_no_question_is_sent_and_it_is_asked_once_the_halt_is_over(tmp_path):
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    e.state.update(halted=True, block="trading is halted")
    for i in range(3):
        st = look(e, T1 + i * 20 * SEC, 101.2)
    assert adv.asked == [] and lines(tmp_path, None) == [] and [q["trigger"] for q in st["to_decide"]] == [TRG]      # owed, not dropped
    assert "halted" in e.m.view()["ai"]["held_back"]
    e.state.update(halted=False, block="")
    look(e, T1 + 80 * SEC, 101.2)
    (r,) = lines(tmp_path)
    assert r["id"] == f"{TRG}:D1" and r["actionable"] is True and len(adv.asked) == 1


def test_an_answer_that_arrives_during_a_halt_is_thrown_away_and_not_asked_again(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    e.state.update(halted=True, block="trading is halted")                    # the emergency stop was pressed while the advisor was thinking
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    look(e, T1 + 20 * SEC, 101.2)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "halted" and r["actionable"] is False and r["decision"] is None and r["stop_kept"] == 97.0
    assert r["stop_seen"] is None and json.loads(r["raw"])["decision"] == "UPDATE_STOP_LOSS"     # what it said is kept for the record, nothing more
    e.state.update(halted=False, block="")
    look(e, T1 + 20 * MIN, 101.2)
    assert len(lines(tmp_path)) == 1 and len(hang.asked) == 1


def test_the_stop_changed_while_the_advisor_was_thinking(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    moved = dict(e.trade, sl=98.0)                                            # the records now hold a different confirmed stop
    look(e, T1 + 20 * SEC, 101.2, moved)
    (r,) = lines(tmp_path)
    assert r["outcome"] == "rejected" and r["actionable"] is False and r["stop_seen"] is None and r["stop_kept"] == 98.0


def test_no_mark_is_ever_alive_for_a_record_that_is_not_an_accepted_unexecuted_decision():
    good = dict(actionable=True, executed=False, outcome="accepted", valid_until_wall=10.0)
    assert sc.mark_alive(good, 9.9)
    for change in (dict(actionable=False), dict(actionable=1), dict(executed=True), dict(executed=None), dict(outcome="rejected"),
                   dict(valid_until_wall=None), dict(valid_until_wall="10"), dict(valid_until_wall=True)):
        assert not sc.mark_alive(dict(good, **change), 9.9), change
    assert not sc.mark_alive(good, 10.0) and not sc.mark_alive(good, "x") and not sc.mark_alive({}, 0) and dc.UPDATE == "UPDATE_STOP_LOSS"


def test_a_setting_that_slipped_past_the_config_check_still_cannot_lengthen_the_five_seconds(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE), actionable_seconds=600.0, stop_fresh_seconds=600.0)      # built directly, not through the config file
    e.rows.takes = 1.0
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert r["actionable"] is True and r["valid_until_wall"] == 1000.0 + 5.0 and not sc.mark_alive(r, 1005.0)
    e = setup5(tmp_path / "b", Scripted(UPDATE), actionable_seconds=600.0, stop_fresh_seconds=600.0)
    e.rows.takes = 5.5
    look(e, T1, 101.2)
    assert lines(tmp_path / "b")[0]["actionable_code"] == "stop_read_old"
