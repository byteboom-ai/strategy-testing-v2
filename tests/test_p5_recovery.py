"""Phase 5: interrupted questions and recovery.

The question marker and its cost reservation are on disk before the advisor is asked; the result is on disk before anything derived
from it changes; a restart rebuilds what is owed from those records alone. Checked: no third attempt, no second "actionable" record,
no late answer accepted, and no question that is free because its answer went missing.
"""
import json
import shutil

import pandas as pd
import pytest

from src.live import advisor as ad
from src.live import tracking as tk
from tests.p3_helpers import H, MIN, SEC, T1, TID, trade
from tests.p5_helpers import TRG, UPDATE, Hang, lines, look, setup5
from tests.test_p4_decisions import Scripted

DAY = T1.isoformat()[:10]


class Crash(BaseException):
    pass


def ids(tmp_path):
    out = [r["id"] for r in lines(tmp_path, None)]
    assert len(out) == len(set(out)), out                                     # an id is in the file once, whatever happened
    return out


def ask(e, trigger="x:T1", attempt=1, now=T1, **over):
    kw = dict(trade=e.trade, reasons=[], picture={}, now=now, stop=97.0, price=102.0, hours_held=1.0)
    return e.layer.evaluate(trigger=trigger, attempt=attempt, **dict(kw, **over))


def abandoned(tmp_path, **ai):
    """A program that sent attempt 1 of the first trigger and was never heard of again."""
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, **ai)
    look(e, T1, 101.2)
    assert hang.started.wait(5) and ids(tmp_path) == [f"{TRG}:A1"]
    return hang


# ====================================================================== what is on disk, and when
def test_the_marker_and_the_reservation_are_on_disk_before_the_advisor_hears_the_question(tmp_path):
    seen = {}

    class Peek(Scripted):
        def ask(self, request):
            seen["file"] = lines(tmp_path, None)
            return super().ask(request)
    e = setup5(tmp_path, Peek(UPDATE), reserve_per_call_usd=0.25)
    look(e, T1, 101.2)
    (a,) = seen["file"]                                                       # at that moment: the marker, and nothing else
    assert a["id"] == f"{TRG}:A1" and a["kind"] == "ask" and a["reserved"] == 0.25 and a["attempt"] == 1 and a["stop"] == 97.0 and a["trade"] == TID
    assert ids(tmp_path) == [f"{TRG}:A1", f"{TRG}:D1"]


def test_the_result_is_written_before_the_list_of_owed_questions_is_touched(tmp_path, monkeypatch):
    e = setup5(tmp_path, Scripted(UPDATE))
    order, real_append, real_save = [], e.layer.log.append, e.m.store.save

    def append(rec):
        order.append(("log", rec["id"], [q["trigger"] for q in e.m.store.trades.get(TID, {}).get("to_decide", [])]))
        return real_append(rec)

    def save():
        order.append(("state", None, [q["trigger"] for q in e.m.store.trades[TID]["to_decide"]]))
        return real_save()
    monkeypatch.setattr(e.layer.log, "append", append)
    monkeypatch.setattr(e.m.store, "save", save)
    look(e, T1, 101.2)
    d = next(i for i, x in enumerate(order) if x[1] == f"{TRG}:D1")
    assert order[d][2] == [TRG]                                               # the result went to disk while the question was still listed as owed
    assert order[-1] == ("state", None, []) and not any(x[0] == "state" and x[2] == [] for x in order[d - 1:-1])     # ... and only then was it struck off


@pytest.mark.parametrize("lose", ["nothing", "state", "state and backup"])
def test_a_crash_after_the_result_and_before_the_state_was_saved_repeats_nothing(tmp_path, monkeypatch, lose):
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    saves = {"n": 0}
    real = e.m.store.save

    def save():
        saves["n"] += 1
        if any(r["kind"] == "decision" for r in lines(tmp_path)):
            raise Crash()                                                     # the result is in the log; the state on disk does not know yet
        return real()
    monkeypatch.setattr(e.m.store, "save", save)
    with pytest.raises(Crash):
        look(e, T1, 101.2)
    before = (tmp_path / "state" / tk.DECISION_FILE).read_bytes()
    for name in dict(nothing=(), state=(tk.STATE_FILE,))[lose] if lose != "state and backup" else (tk.STATE_FILE, tk.BACKUP_FILE):
        (tmp_path / "state" / name).unlink(missing_ok=True)
    for k in range(1, 4):
        e2 = setup5(tmp_path, adv)
        st = look(e2, T1 + k * 16 * MIN, 101.2)
        assert st["to_decide"] == []
    assert (tmp_path / "state" / tk.DECISION_FILE).read_bytes() == before and len(adv.asked) == 1
    assert sum(1 for r in lines(tmp_path) if r["actionable"]) == 1


# ====================================================================== interrupted questions
def test_a_question_interrupted_by_the_program_ending_is_closed_charged_and_retried_once(tmp_path):
    hang = abandoned(tmp_path, reserve_per_call_usd=0.25)
    adv = Scripted(UPDATE, cost=0.03)
    e = setup5(tmp_path, adv, reserve_per_call_usd=0.25)                      # the new program
    (r1,) = lines(tmp_path)
    assert r1["id"] == f"{TRG}:D1" and r1["outcome"] == "failed" and r1["code"] == "interrupted" and r1["executed"] is False and r1["actionable"] is False
    assert r1["reserved"] == 0.25 and r1["charged"] == 0.25 and r1["stop_kept"] == 97.0 and e.layer.spent(DAY) == pytest.approx(0.25)
    st = look(e, T1 + 20 * SEC, 101.2)
    assert adv.asked == [] and st["to_decide"][0]["attempt"] == 2             # attempt 1 is never asked again; attempt 2 waits for the cooldown
    look(e, T1 + 14 * MIN, 101.2)
    assert adv.asked == []
    look(e, T1 + 16 * MIN, 101.2)
    r2 = lines(tmp_path)[1]
    assert r2["id"] == f"{TRG}:D2" and r2["trigger"] == TRG and r2["attempt"] == 2 and r2["outcome"] == "accepted" and r2["actionable"] is True
    assert adv.asked[0]["attempt"] == 2 and adv.asked[0]["sent_at"] != hang.asked[0]["sent_at"]        # asked afresh, with the picture of that moment
    assert r2["charged"] == 0.03 and e.layer.spent(DAY) == pytest.approx(0.28)                         # the lost question stays charged
    assert ids(tmp_path) == [f"{TRG}:A1", f"{TRG}:D1", f"{TRG}:A2", f"{TRG}:D2"]


def test_the_answer_to_an_interrupted_question_is_never_used_however_late_it_comes(tmp_path):
    hang = abandoned(tmp_path)
    e = setup5(tmp_path, Scripted(dict(decision="HOLD")))
    before = (tmp_path / "state" / tk.DECISION_FILE).read_bytes()
    hang.go.set()                                                             # the old worker answers "UPDATE_STOP_LOSS" at last
    for t in hang_threads():
        t.join(5)
    assert (tmp_path / "state" / tk.DECISION_FILE).read_bytes() == before and e.layer.flights == {}
    look(e, T1 + 16 * MIN, 101.2)
    rs = lines(tmp_path)
    assert [(r["outcome"], r["decision"]) for r in rs] == [("failed", None), ("accepted", "HOLD")] and not any(r["actionable"] for r in rs)


def hang_threads():
    import threading
    return [t for t in threading.enumerate() if t.name.startswith("advisor-")]


def test_an_interrupted_second_attempt_ends_the_trigger_there_is_no_third(tmp_path):
    e = setup5(tmp_path, Scripted(RuntimeError("down")))
    look(e, T1, 101.2)                                                        # attempt 1: a technical failure
    hang = Hang()
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0)
    look(e, T1 + 16 * MIN, 101.2)                                             # attempt 2 goes out, and the program ends
    assert hang.started.wait(5) and ids(tmp_path) == [f"{TRG}:A1", f"{TRG}:D1", f"{TRG}:A2"]
    adv = Scripted(UPDATE)
    for k in range(1, 5):                                                     # four more programs, hours apart
        e = setup5(tmp_path, adv)
        st = look(e, T1 + k * H, 101.2)
        assert st["to_decide"] == [] and e.layer.next_attempt(TRG) is None
    rs = lines(tmp_path)
    assert [(r["id"], r["outcome"], r["code"]) for r in rs] == [(f"{TRG}:D1", "failed", "advisor_error"), (f"{TRG}:D2", "failed", "interrupted")]
    assert adv.asked == [] and ids(tmp_path) == [f"{TRG}:A1", f"{TRG}:D1", f"{TRG}:A2", f"{TRG}:D2"] and not any(r["actionable"] for r in rs)
    hang.go.set()


@pytest.mark.parametrize("attempt", [3, 0, -1, 2, True, None, "1", 1.5])
def test_an_attempt_that_is_not_owed_is_refused_and_nothing_is_written(tmp_path, attempt):
    e = setup5(tmp_path, Scripted(UPDATE))
    with pytest.raises((ValueError, TypeError)):
        ask(e, attempt=attempt)                                               # 2 is refused too: attempt 1 has not failed
    assert lines(tmp_path, None) == [] and e.layer.flights == {} and e.layer.advisor.asked == []


def test_after_two_failed_attempts_a_third_is_refused_whoever_asks(tmp_path):
    adv = Scripted(RuntimeError("a"), RuntimeError("b"), UPDATE)
    e = setup5(tmp_path, adv)
    assert ask(e)["code"] == "advisor_error" and ask(e, attempt=2)["code"] == "advisor_error"
    with pytest.raises(ValueError):
        ask(e, attempt=3)
    assert ask(e)["id"] == "x:T1:D1" and ask(e, attempt=2)["id"] == "x:T1:D2"          # asking again only returns what is recorded
    assert len(adv.asked) == 2 and ids(tmp_path) == ["x:T1:A1", "x:T1:D1", "x:T1:A2", "x:T1:D2"]
    e2 = setup5(tmp_path, adv)                                                         # and so after a restart
    with pytest.raises(ValueError):
        ask(e2, attempt=3)
    assert len(adv.asked) == 2


@pytest.mark.parametrize("outcome", [UPDATE, "not json", dict(decision="EXIT")], ids=["accepted", "bad json", "rejected exit"])
def test_a_settled_first_attempt_gets_no_second(tmp_path, outcome):
    adv = Scripted(outcome, UPDATE)
    e = setup5(tmp_path, adv)
    ask(e)
    with pytest.raises(ValueError):
        ask(e, attempt=2)
    assert len(adv.asked) == 1 and e.layer.next_attempt("x:T1") is None


def test_the_program_ends_after_the_answer_came_and_before_it_was_recorded(tmp_path, monkeypatch):
    adv = Scripted(UPDATE, dict(decision="HOLD"))
    e = setup5(tmp_path, adv)
    monkeypatch.setattr(ad.DecisionLayer, "_write", lambda self, rec: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        look(e, T1, 101.2)
    monkeypatch.undo()
    assert ids(tmp_path) == [f"{TRG}:A1"]
    e = setup5(tmp_path, adv)
    (r1,) = lines(tmp_path)
    assert r1["outcome"] == "failed" and r1["code"] == "interrupted" and r1["decision"] is None and r1["stop_price"] is None and r1["executed"] is False
    assert not r1["actionable"]                                               # the good answer that was never recorded moves nothing and marks nothing
    look(e, T1 + 16 * MIN, 101.2)
    assert [(r["attempt"], r["decision"]) for r in lines(tmp_path)][1] == (2, "HOLD") and len(adv.asked) == 2


def test_a_recorder_error_while_taking_the_answer_keeps_the_question_and_writes_it_once(tmp_path, monkeypatch):
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    real, n = e.layer.log.append, {"n": 0}

    def flaky(rec):
        n["n"] += 1
        if rec["kind"] == "decision" and n["n"] < 4:
            raise OSError("disk busy")
        return real(rec)
    monkeypatch.setattr(e.layer.log, "append", flaky)
    st = look(e, T1, 101.2)
    assert lines(tmp_path) == [] and [q["trigger"] for q in st["to_decide"]] == [TRG] and "OSError" in e.layer.error and TRG in e.layer.flights
    look(e, T1 + 20 * SEC, 101.2)                                             # still failing
    st = look(e, T1 + 40 * SEC, 101.2)                                        # the disk is back: the SAME answer is recorded, the advisor is not asked again
    assert [r["id"] for r in lines(tmp_path)] == [f"{TRG}:D1"] and len(adv.asked) == 1 and st["to_decide"] == [] and e.layer.flights == {}


# ====================================================================== rebuilt from the records alone
def test_what_is_owed_is_rebuilt_from_the_two_logs_when_the_state_is_gone(tmp_path):
    e = setup5(tmp_path, Scripted(RuntimeError("down")))
    look(e, T1, 101.2)
    for name in (tk.STATE_FILE, tk.BACKUP_FILE):
        (tmp_path / "state" / name).unlink()
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    st = look(e, T1 + 5 * MIN, 101.2)
    (q,) = st["to_decide"]
    assert (q["trigger"], q["attempt"]) == (TRG, 2) and pd.Timestamp(q["not_before"]) == T1 + 15 * MIN and adv.asked == []
    look(e, T1 + 15 * MIN, 101.2)
    assert [(r["attempt"], r["outcome"]) for r in lines(tmp_path)] == [(1, "failed"), (2, "accepted")] and len(adv.asked) == 1


def test_a_stale_state_file_that_still_lists_a_settled_question_asks_nothing(tmp_path):
    hang = Hang(UPDATE)
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0)
    look(e, T1, 101.2)
    assert hang.started.wait(5)
    stale = tmp_path / "stale.json"
    shutil.copyfile(tmp_path / "state" / tk.STATE_FILE, stale)                # says: T1 attempt 1 is owed
    assert json.loads(stale.read_text())["trades"][TID]["to_decide"][0]["attempt"] == 1
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    look(e, T1 + 20 * SEC, 101.2)
    assert lines(tmp_path)[0]["outcome"] == "accepted"
    for name in (tk.STATE_FILE, tk.BACKUP_FILE):
        shutil.copyfile(stale, tmp_path / "state" / name)                     # the old state comes back (a restored backup, a failed save)
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    st = look(e, T1 + 30 * MIN, 101.2)
    assert adv.asked == [] and st["to_decide"] == [] and len(lines(tmp_path)) == 1


def test_a_stale_state_file_cannot_bring_back_a_used_attempt_number(tmp_path):
    e = setup5(tmp_path, Scripted(RuntimeError("down")), inline_wait_seconds=0.2)
    look(e, T1, 101.2)                                                        # D1 failed; the state now says attempt 2 after the cooldown
    state = json.loads((tmp_path / "state" / tk.STATE_FILE).read_text())
    state["trades"][TID]["to_decide"] = [dict(trigger=TRG, attempt=1, not_before=None, reasons=[])]       # a damaged state: "attempt 1 is owed"
    for name in (tk.STATE_FILE, tk.BACKUP_FILE):
        (tmp_path / "state" / name).write_text(json.dumps(state))
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    st = look(e, T1 + 20 * SEC, 101.2)
    assert adv.asked == [] and [(q["attempt"], q["not_before"] is not None) for q in st["to_decide"]] == [(2, True)]
    look(e, T1 + 16 * MIN, 101.2)
    assert [r["id"] for r in lines(tmp_path)] == [f"{TRG}:D1", f"{TRG}:D2"]


def test_a_half_written_result_line_is_not_trusted_and_costs_one_more_question_at_most(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE))
    look(e, T1, 101.2)
    p = tmp_path / "state" / tk.DECISION_FILE
    raw = p.read_bytes().rstrip(b"\n")
    p.write_bytes(raw[: len(raw) - 40])                                       # the power went while the result line was being written
    adv = Scripted(UPDATE)
    e = setup5(tmp_path, adv)
    assert any("cannot be read" in n for n in e.layer.notes)
    (r1,) = lines(tmp_path)
    assert r1["code"] == "interrupted" and not r1["actionable"]               # the half line is no result: that attempt is closed as lost
    look(e, T1 + 16 * MIN, 101.2)
    rs = lines(tmp_path)
    assert [(r["id"], r["outcome"]) for r in rs] == [(f"{TRG}:D1", "failed"), (f"{TRG}:D2", "accepted")] and len(adv.asked) == 1
    assert sum(1 for r in rs if r["actionable"]) == 1                         # one readable actionable record, not two


# ====================================================================== no second "actionable" record
def test_one_decision_gives_at_most_one_actionable_record_whatever_is_repeated(tmp_path):
    adv = Scripted(UPDATE, UPDATE, UPDATE)
    e = setup5(tmp_path, adv)
    look(e, T1, 101.2)
    first = (tmp_path / "state" / tk.DECISION_FILE).read_bytes()
    kw = dict(trigger=TRG, trade=e.trade, reasons=[], picture={}, now=T1 + MIN, stop=97.0, price=101.2, hours_held=1.0)
    for _ in range(3):
        again = e.layer.evaluate(attempt=1, **kw)
        assert again["id"] == f"{TRG}:D1" and again["actionable"] is True
        assert e.layer.collect(TRG, now=T1 + MIN, trade=e.trade, trade_open=True, stop_now=97.0, price_now=101.2, hours_held=1.0)["id"] == f"{TRG}:D1"
    for k in range(1, 4):
        e = setup5(tmp_path, adv)
        look(e, T1 + k * H, 101.2)
        assert e.layer.evaluate(attempt=1, **kw)["id"] == f"{TRG}:D1"
    assert (tmp_path / "state" / tk.DECISION_FILE).read_bytes() == first and len(adv.asked) == 1 and len(e.rows.calls) == 0
    assert [r["id"] for r in lines(tmp_path) if r["actionable"]] == [f"{TRG}:D1"]


def test_the_log_itself_refuses_a_second_result_with_the_same_id(tmp_path):
    e = setup5(tmp_path, Scripted(UPDATE))
    look(e, T1, 101.2)
    (r,) = lines(tmp_path)
    assert e.layer.log.append(dict(r, actionable=True, valid_until_wall=9e9, decision="EXIT")) is False
    assert lines(tmp_path) == [r] and e.layer.log.logged[r["id"]]["decision"] == "UPDATE_STOP_LOSS"


# ====================================================================== money
def test_a_question_is_charged_while_it_is_out_and_the_real_cost_replaces_the_reservation(tmp_path):
    hang = Hang()                                                             # its answer will cost 0.01
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, reserve_per_call_usd=0.5)
    look(e, T1, 101.2)
    assert hang.started.wait(5) and e.layer.spent(DAY) == 0.5                 # nothing has come back yet: the reservation counts
    hang.go.set()
    e.layer.flights[TRG].done.wait(5)
    look(e, T1 + 20 * SEC, 101.2)
    (r,) = lines(tmp_path)
    assert (r["reserved"], r["cost"], r["charged"]) == (0.5, 0.01, 0.01) and e.layer.spent(DAY) == pytest.approx(0.01)
    assert e.m.view()["ai"]["spent_today_usd"] in (0.0, 0.01)                 # the dashboard figure is for the real today


def test_reservations_alone_can_use_up_the_budget_and_lost_questions_stay_charged(tmp_path):
    hang = Hang()
    trades = [trade(sl=97.0, tid=f"E-{i}-BTC-L-26122210-V2", key=f"{i}:BTC") for i in (1, 2, 3)]
    e = setup5(tmp_path, hang, inline_wait_seconds=0.0, reserve_per_call_usd=0.5, daily_budget_usd=1.0)
    from tests.p3_helpers import px
    e.m.step(T1, trades, px(101.2), True, None)
    rs = lines(tmp_path, None)
    assert [r["kind"] for r in rs] == ["ask", "ask", "decision"] and rs[2]["code"] == "budget" and rs[2]["outcome"] == "skipped" and rs[2]["charged"] == 0.0
    assert len(hang.asked) == 2 and e.layer.spent(DAY) == 1.0
    e2 = setup5(tmp_path, Scripted(), reserve_per_call_usd=0.5, daily_budget_usd=1.0)         # the program ends with both questions out
    assert [(r["code"], r["charged"]) for r in lines(tmp_path) if r["outcome"] == "failed"] == [("interrupted", 0.5)] * 2
    assert e2.layer.spent(DAY) == 1.0                                         # still spent: a crash does not give the money back
    e2.m.step(T1 + 16 * MIN, trades, px(101.2), True, None)
    assert e2.layer.advisor.asked == [] and [r["code"] for r in lines(tmp_path)][-2:] == ["budget", "budget"]     # the retries find no budget
    assert e2.layer.spent((T1 + 24 * H).isoformat()[:10]) == 0.0              # the next day starts at zero
    hang.go.set()


def test_an_advisor_error_and_a_timeout_stay_charged_at_the_reservation(tmp_path):
    e = setup5(tmp_path, Scripted(RuntimeError("down")), reserve_per_call_usd=0.2)
    assert ask(e)["charged"] == 0.2                                           # what the failed call cost is not known: the reservation stands
    e = setup5(tmp_path / "b", Scripted((25, dict(decision="HOLD")), clock=None, cost=0.07), reserve_per_call_usd=0.2)
    e.layer.advisor.clock = e.clock
    r = ask(e)
    assert r["code"] == "timeout" and (r["cost"], r["charged"]) == (0.07, 0.07)       # it did come back, late, with its bill


def test_records_written_before_phase_5_still_count_towards_the_budget(tmp_path):
    p = tmp_path / "state" / tk.DECISION_FILE
    p.parent.mkdir(parents=True)
    old = dict(id="o:T1:D1", kind="decision", trigger="o:T1", attempt=1, trade="o", key="9:BTC", time=T1.isoformat(), outcome="accepted", cost=0.7, code="")
    p.write_text(json.dumps(dict(old, id="o:T1:A1", kind="ask")) + "\n" + json.dumps(old) + "\n")
    e = setup5(tmp_path, Scripted(UPDATE), reserve_per_call_usd=0.4, daily_budget_usd=1.0)
    assert e.layer.spent(DAY) == 0.7 and ask(e)["code"] == "budget"


# ====================================================================== the pause after failures in a row
def test_three_technical_failures_in_a_row_pause_the_questions_and_the_pause_survives_a_restart(tmp_path):
    adv = Scripted(RuntimeError("1"), RuntimeError("2"), RuntimeError("3"), UPDATE)
    e = setup5(tmp_path, adv)
    assert ask(e)["outcome"] == "failed" and ask(e, attempt=2, now=T1 + MIN)["outcome"] == "failed" and e.layer.paused_until() is None
    assert ask(e, "x:T2", now=T1 + 2 * MIN)["outcome"] == "failed"
    until = T1 + 2 * MIN + 30 * MIN
    assert e.layer.paused_until() == until
    assert ask(e, "x:T3", now=T1 + 10 * MIN) is None and "paused" in e.layer.deferred and len(adv.asked) == 3      # held back: no record, no attempt used
    assert "x:T3:A1" not in ids(tmp_path)
    e = setup5(tmp_path, adv)                                                 # a new program reads the same pause out of the log
    assert e.layer.paused_until() == until and ask(e, "x:T3", now=until - SEC) is None and len(adv.asked) == 3
    r = ask(e, "x:T3", now=until)
    assert r["outcome"] == "accepted" and len(adv.asked) == 4 and e.layer.paused_until() is None       # a good answer ends the run


def test_interrupted_questions_and_rejected_answers_do_not_count_towards_the_pause(tmp_path):
    adv = Scripted(RuntimeError("1"), RuntimeError("2"), "not json", RuntimeError("3"))
    e = setup5(tmp_path, adv)
    ask(e), ask(e, attempt=2), ask(e, "x:T2")                                 # failed, failed, REJECTED: the run is broken
    assert e.layer.paused_until() is None
    ask(e, "x:T3")
    assert e.layer.paused_until() is None                                     # one failure in a row
    p = tmp_path / "state" / tk.DECISION_FILE
    with open(p, "a") as f:                                                   # two questions that were out when the program ended
        for k in (4, 5):
            f.write(json.dumps(dict(id=f"x:T{k}:A1", kind="ask", trigger=f"x:T{k}", attempt=1, trade=TID, key="1:BTC", time=T1.isoformat(), reserved=0)) + "\n")
    e = setup5(tmp_path, adv)
    assert [r["code"] for r in lines(tmp_path)][-2:] == ["interrupted"] * 2 and e.layer.paused_until() is None


def test_the_pause_can_be_set_and_a_failure_after_it_pauses_again(tmp_path):
    adv = Scripted(RuntimeError("1"), RuntimeError("2"), RuntimeError("3"))
    e = setup5(tmp_path, adv, pause_after_failures=1, pause_minutes=5)
    ask(e)
    assert e.layer.paused_until() == T1 + 5 * MIN and ask(e, attempt=2, now=T1 + 4 * MIN) is None
    assert ask(e, attempt=2, now=T1 + 6 * MIN)["outcome"] == "failed" and e.layer.paused_until() == T1 + 11 * MIN
