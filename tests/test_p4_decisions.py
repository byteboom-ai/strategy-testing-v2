"""Phase 4: the mock advisor behind the Phase 3 triggers. Its checked answers are RECORDED as "would do" and nothing else happens.

Covered: the mock rules, technical failures (error, timeout, budget), the single retry with the same trigger id, no retry for a rejected
answer, no duplicate record or duplicate question across restarts, and near-stop tracking that follows the CONFIRMED stop.
"""
import json
import threading
from decimal import Decimal

import pandas as pd
import pytest

from src.live import advisor as ad
from src.live import manage_indicators as mi
from src.live import tracking as tk
from src.live import triggers as tg
from src.live.settings import AIConfig, ManageConfig
from tests.p3_helpers import FILL, H, MIN, SEC, T1, TID, at, ind, px, records, trade

SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
TRG = f"{TID}:T1"


class Clock:
    """Wall clock and stopwatch of the decision layer, moved by hand."""

    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Scripted:
    """An advisor that says what the test tells it to. It carries the mock's name: the layer accepts no other."""
    name = "mock"

    def __init__(self, *answers, clock=None, cost=0.0):
        self.answers, self.asked, self.clock, self.cost = list(answers), [], clock, cost

    def ask(self, request):
        self.asked.append(request)
        a = self.answers.pop(0) if self.answers else dict(decision="HOLD")
        if isinstance(a, BaseException) or (isinstance(a, type) and issubclass(a, BaseException)):
            raise a
        if isinstance(a, tuple):                                    # (seconds it takes, answer)
            self.clock.t += a[0]
            a = a[1]
        text = a if isinstance(a, str) else json.dumps(dict(dict(trigger=request["trigger"], reason="test"), **a))
        return dict(text=text, tokens_in=11, tokens_out=7, cost=self.cost)


def setup(tmp_path, advisor=None, clock=None, cooldown=15, **ai):
    cfg = AIConfig(mode="mock", **ai)
    clock = clock or Clock()
    layer = ad.DecisionLayer(cfg, tmp_path / "state", advisor or ad.MockAdvisor(cfg), lambda coin: Decimal("0.1"), 4.0, clock=clock, timer=clock,
                             exit_fee_rate=0.0005, funding_state=lambda: dict(checked_until=T1.timestamp() * 1000, error=None))
    return tg.Manager(ManageConfig(cooldown_minutes=cooldown, pullback_without_atr=0.5), tmp_path / "state", None, decider=layer), layer


def look(m, now, price, t=None):
    m.step(now, [t or trade(sl=97.0)], px(price), True, None)
    return m.store.trades[TID]


def decisions(tmp_path, kind="decision"):
    p = tmp_path / "state" / tk.DECISION_FILE
    out = [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []
    return [r for r in out if kind is None or r["kind"] == kind]


# ====================================================================== the mock rules
@SIDES
@pytest.mark.parametrize("profit, milestone, target", [(0.011, "M1", 0.002), (0.021, "M2", 0.01), (0.031, "M3", 0.02)])      # M1: breakeven WITH costs, on the 0.1 grid
def test_mock_at_a_milestone_proposes_the_stop_and_it_is_only_written_down(tmp_path, d, profit, milestone, target):
    m, layer = setup(tmp_path)
    t = trade(d, sl=100 - 3 * d)
    look(m, T1, at(d, 100, profit), t)
    (r,) = decisions(tmp_path)
    assert r["id"] == f"{TRG}:D1" and r["trigger"] == TRG and r["attempt"] == 1 and r["outcome"] == "accepted" and r["mode"] == "mock"
    assert r["decision"] == "UPDATE_STOP_LOSS" and r["stop_price"] == pytest.approx(100 * (1 + d * target)) and milestone in r["model_reason"]
    assert r["executed"] is False and "recorded only, not done" in r["would_do"] and r["stop_kept"] == 100 - 3 * d
    assert r["cost"] == 0.0 and r["tokens_in"] == 0 and "milestone" in r["trigger_reasons"] and json.loads(r["raw"])["decision"] == "UPDATE_STOP_LOSS"
    assert [a["id"] for a in decisions(tmp_path, "ask")] == [f"{TRG}:A1"]
    assert t["sl"] == 100 - 3 * d and m.view()["ai"]["last_decision"]["decision"] == "UPDATE_STOP_LOSS"      # the trade's stop is what it was


def test_mock_holds_when_its_stop_would_not_be_better_than_the_confirmed_one(tmp_path):
    m, _ = setup(tmp_path)
    look(m, T1, 101.1, trade(sl=100.5))                             # the confirmed stop is already above the entry price
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "accepted" and r["decision"] == "HOLD" and r["would_do"].startswith("nothing")


@SIDES
def test_mock_exits_on_weakness_only_in_profit_and_after_four_hours(tmp_path, monkeypatch, d):
    box = {}
    monkeypatch.setattr(mi, "snapshot", lambda df, now, n: dict(box["ind"]) if box.get("ind") else dict(ready=False, why="test"))
    m, _ = setup(tmp_path, cooldown=0)
    t = trade(d, sl=100 - 3 * d)
    m.step(T1, [t], px(100.0), True, None)

    def weak(hour, price):
        box["ind"] = ind(hour, cross=dict(rsi=-d, macd=-d))
        m.step(hour + H + 10 * SEC, [t], px(price), True, {"BTC": None})
        return decisions(tmp_path)[-1]

    h1 = FILL.floor("1h") + H
    assert weak(h1, at(d, 100, 0.004))["decision"] == "HOLD"                         # in profit, but the trade is 40 minutes old
    assert weak(h1 + 4 * H, at(d, 100, -0.004))["decision"] == "HOLD"                # old enough, but losing
    r = weak(h1 + 5 * H, at(d, 100, 0.004))
    assert r["decision"] == "EXIT" and r["outcome"] == "accepted" and "would close the trade (recorded only, not done)" == r["would_do"] and r["executed"] is False


def test_the_mock_answers_with_text_like_a_model_and_it_is_checked_like_any_other(tmp_path):
    cfg = AIConfig(mode="mock")
    q = dict(trigger=TRG, reasons=[dict(type="milestone", milestone="M1")], stop=97.0, tick="0.1", min_hold_hours=4.0, breakeven=dict(ok=True, price=99.9),
             picture=dict(position=dict(side="long", entry_price=100.03, hours_held=1.0), observed=dict(profit=0.011)))
    a = ad.MockAdvisor(cfg).ask(q)
    assert isinstance(a["text"], str) and json.loads(a["text"]) == dict(trigger=TRG, decision="UPDATE_STOP_LOSS", stop_price=100.0,
                                                                        reason="mock rule: profit milestone M1 reached")      # on the 0.1 grid
    short = dict(q, stop=103.0, breakeven=dict(ok=True, price=100.2),
                 picture=dict(position=dict(side="short", entry_price=100.03, hours_held=1.0), observed=dict(profit=0.011)))
    assert json.loads(ad.MockAdvisor(cfg).ask(short)["text"])["stop_price"] == 100.1
    # Phase 5: never on the losing side of breakeven WITH costs, and no stop at all when that price is not known
    assert json.loads(ad.MockAdvisor(cfg).ask(dict(q, breakeven=dict(ok=True, price=100.2)))["text"])["stop_price"] == 100.2
    assert json.loads(ad.MockAdvisor(cfg).ask(dict(short, breakeven=dict(ok=True, price=99.8)))["text"])["stop_price"] == 99.8
    for unknown in (dict(ok=False, code="entry_fee_unknown"), None):
        ans = json.loads(ad.MockAdvisor(cfg).ask(dict(q, breakeven=unknown))["text"])
        assert ans["decision"] == "HOLD" and "stop_price" not in ans and "breakeven" in ans["reason"]
    assert json.loads(ad.MockAdvisor(cfg).ask(dict(q, stop=None))["text"])["decision"] == "HOLD"         # no confirmed stop: it proposes none


def test_a_mock_stop_too_close_to_the_price_is_rejected_like_any_other(tmp_path):
    cfg = dict(mock_stop_m1=0.009, mock_stop_m2=0.01, mock_stop_m3=0.02)            # at +1% the mock asks for a stop only 0.1% under the price
    m, _ = setup(tmp_path, **cfg)
    t = trade(sl=97.0)
    look(m, T1, 101.0, t)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "stop_too_close" and r["decision"] == "UPDATE_STOP_LOSS" and r["stop_price"] == 100.9
    assert r["stop_kept"] == 97.0 and r["would_do"].startswith("nothing") and r["executed"] is False and t["sl"] == 97.0


# ====================================================================== rejected answers: recorded, the stop kept, never retried
@pytest.mark.parametrize("answer, code", [
    ("not json at all", "bad_json"), ("", "bad_json"), (dict(decision="HOLD", stop_price=99.0), "contradiction"), (dict(decision="UPDATE_STOP_LOSS"), "contradiction"),
    (dict(decision="UPDATE_STOP_LOSS", stop_price=96.0), "stop_not_better"), (dict(decision="UPDATE_STOP_LOSS", stop_price=101.05), "off_grid"),
    (dict(decision="UPDATE_STOP_LOSS", stop_price=101.1), "stop_too_close"), (dict(decision="UPDATE_STOP_LOSS", stop_price=150.0), "stop_too_close"),
    (dict(decision="EXIT"), "exit_too_early"), (dict(decision="BUY_MORE"), "bad_decision"), (dict(decision="HOLD", trigger="E-9:T1"), "old_answer"),
    (dict(decision="HOLD", reason=""), "bad_format"), ("[1, 2]", "bad_format"),
])
def test_a_rejected_answer_keeps_the_confirmed_stop_and_is_not_asked_again(tmp_path, answer, code):
    adv = Scripted(answer)
    m, layer = setup(tmp_path, adv)
    t = trade(sl=97.0)
    look(m, T1, 101.2, t)
    for k in range(1, 4):
        look(m, T1 + k * 16 * MIN, 101.2, t)                        # well past the cooldown, several times
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == code and r["why"] and r["attempt"] == 1
    assert r["stop_kept"] == 97.0 and r["executed"] is False and r["would_do"] == "nothing: the confirmed stop stays as it is"
    assert len(adv.asked) == 1 and layer.next_attempt(TRG) is None and m.store.trades[TID]["to_decide"] == [] and t["sl"] == 97.0
    assert r["tokens_in"] == 11 and r["tokens_out"] == 7             # a rejected answer was still paid for, and that is recorded


def test_an_answer_without_a_confirmed_stop_cannot_move_one(tmp_path):
    adv = Scripted(dict(decision="UPDATE_STOP_LOSS", stop_price=100.0))
    m, _ = setup(tmp_path, adv)
    look(m, T1, 101.2, dict(trade(sl=97.0), stop_confirmed=False))  # recorded at 97, but Binance has not confirmed it (or it is being replaced)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "no_confirmed_stop" and r["stop_kept"] is None and adv.asked[0]["stop"] is None
    assert adv.asked[0]["picture"]["position"]["stop_confirmed"] is False and adv.asked[0]["picture"]["position"]["stop"] is None


def test_the_trade_is_looked_at_again_when_the_answer_arrives(tmp_path):
    cfg, clock = AIConfig(mode="mock"), Clock()
    layer = ad.DecisionLayer(cfg, tmp_path / "state", Scripted(dict(decision="UPDATE_STOP_LOSS", stop_price=100.0), dict(decision="EXIT"), dict(decision="HOLD")),
                             lambda c: Decimal("0.1"), 4.0, clock=clock, timer=clock)
    kw = dict(trade=trade(sl=97.0), reasons=[], picture={}, now=T1, stop=97.0, price=102.0, hours_held=6.0)
    r = layer.evaluate(trigger="t:T1", attempt=1, recheck=lambda: (True, 98.0, 102.0), **kw)             # the stop changed while it was thinking
    assert (r["outcome"], r["code"], r["stop_kept"]) == ("rejected", "old_answer", 98.0)
    r = layer.evaluate(trigger="t:T2", attempt=1, recheck=lambda: (False, None, 102.0), **kw)            # the trade closed meanwhile
    assert (r["outcome"], r["code"]) == ("rejected", "old_answer")
    assert layer.evaluate(trigger="t:T3", attempt=1, recheck=lambda: (True, 97.0, 102.0), **kw)["outcome"] == "accepted"


# ====================================================================== technical failures: one retry, same trigger, attempt 2
@pytest.mark.parametrize("failure, code", [(RuntimeError("boom"), "advisor_error"), (ConnectionError, "advisor_error"), (TimeoutError("slow"), "timeout"),
                                           ((21.0, dict(decision="HOLD")), "timeout"), (None, "advisor_error")])
def test_a_technical_failure_is_retried_once_after_the_cooldown_under_the_same_trigger(tmp_path, failure, code):
    clock = Clock()

    class NoAnswer(Scripted):
        def ask(self, request):
            self.asked.append(request)
            return None
    adv = Scripted(failure, dict(decision="UPDATE_STOP_LOSS", stop_price=100.0), clock=clock) if failure is not None else NoAnswer()
    m, layer = setup(tmp_path, adv, clock)
    t = trade(sl=97.0)
    look(m, T1, 101.2, t)
    (r1,) = decisions(tmp_path)
    assert r1["id"] == f"{TRG}:D1" and r1["outcome"] == "failed" and r1["code"] == code and r1["stop_kept"] == 97.0 and r1["decision"] is None
    assert r1["would_do"].startswith("nothing") and t["sl"] == 97.0 and layer.next_attempt(TRG) == 2
    look(m, T1 + 15 * MIN - SEC, 101.2, t)
    assert len(decisions(tmp_path)) == 1 and len(adv.asked) == 1                    # not before the cooldown is over
    look(m, T1 + 15 * MIN, 101.2, t)
    r2 = decisions(tmp_path)[1]
    assert r2["id"] == f"{TRG}:D2" and r2["trigger"] == TRG and r2["attempt"] == 2 and adv.asked[1]["trigger"] == TRG and adv.asked[1]["attempt"] == 2
    assert [a["id"] for a in decisions(tmp_path, "ask")] == [f"{TRG}:A1", f"{TRG}:A2"] and len(records(tmp_path, "trigger")) == 1
    if failure is not None:
        assert r2["outcome"] == "accepted" and r2["decision"] == "UPDATE_STOP_LOSS"
    for k in range(2, 5):
        look(m, T1 + k * 16 * MIN, 101.2, t)
    assert len(decisions(tmp_path)) == 2 and layer.next_attempt(TRG) is None        # a second failure is the end of it


def test_two_technical_failures_end_it_and_the_stop_is_kept(tmp_path):
    adv = Scripted(RuntimeError("a"), RuntimeError("b"), dict(decision="EXIT"))
    m, layer = setup(tmp_path, adv)
    t = trade(sl=97.0)
    look(m, T1, 101.2, t)
    for k in range(1, 5):
        look(m, T1 + k * 16 * MIN, 101.2, t)
    assert [(r["attempt"], r["outcome"]) for r in decisions(tmp_path)] == [(1, "failed"), (2, "failed")] and len(adv.asked) == 2 and t["sl"] == 97.0


def test_a_late_answer_is_thrown_away_even_if_it_was_a_good_one(tmp_path):
    clock = Clock()
    m, _ = setup(tmp_path, Scripted((20.5, dict(decision="UPDATE_STOP_LOSS", stop_price=100.0)), clock=clock), clock)
    look(m, T1, 101.2)
    (r,) = decisions(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "timeout" and r["decision"] is None and r["stop_price"] is None and r["tokens_in"] == 11


def test_an_answer_just_inside_the_time_limit_counts(tmp_path):
    clock = Clock()
    m, _ = setup(tmp_path, Scripted((19.5, dict(decision="HOLD")), clock=clock), clock)
    look(m, T1, 101.2)
    assert decisions(tmp_path)[0]["outcome"] == "accepted"


def test_an_error_text_with_a_secret_in_it_is_not_written_down(tmp_path, monkeypatch):
    monkeypatch.setenv("V2_BINANCE_DEMO_API_KEY", "SECRETKEY1234567890")
    m, _ = setup(tmp_path, Scripted(RuntimeError("401 for key SECRETKEY1234567890")))
    look(m, T1, 101.2)
    raw = (tmp_path / "state" / tk.DECISION_FILE).read_text()
    assert "SECRETKEY" not in raw and "***" in raw


# ====================================================================== budget
def test_when_the_daily_budget_is_used_up_no_question_is_sent(tmp_path):
    adv = Scripted(dict(decision="HOLD"), dict(decision="HOLD"), dict(decision="EXIT"), cost=0.4)
    m, layer = setup(tmp_path, adv, cooldown=0, daily_budget_usd=1.0, mock_cost_per_call=0.4)
    t = trade(sl=90.0)
    look(m, T1, 101.1, t)
    look(m, T1 + 20 * SEC, 102.1, t)
    look(m, T1 + 40 * SEC, 103.1, t)                                 # 0.8 spent; a third call would make 1.2
    rs = decisions(tmp_path)
    assert [r["outcome"] for r in rs] == ["accepted", "accepted", "skipped"] and rs[2]["code"] == "budget" and len(adv.asked) == 2
    assert rs[2]["cost"] == 0.0 and rs[2]["stop_kept"] == 90.0 and rs[2]["would_do"].startswith("nothing") and layer.next_attempt(rs[2]["trigger"]) is None
    assert layer.spent(T1.isoformat()[:10]) == pytest.approx(0.8) and len(decisions(tmp_path, "ask")) == 2
    assert len(records(tmp_path, "milestone")) == 3                  # the milestones themselves are still recorded


def test_the_budget_is_per_utc_day_and_survives_a_restart(tmp_path):
    adv = Scripted(cost=0.6)
    m, _ = setup(tmp_path, adv, cooldown=0, daily_budget_usd=1.0, mock_cost_per_call=0.6)
    t = trade(sl=90.0)
    look(m, T1, 101.1, t)
    m2, layer2 = setup(tmp_path, adv, cooldown=0, daily_budget_usd=1.0, mock_cost_per_call=0.6)          # a new program: it reads what was spent
    look(m2, T1 + 20 * SEC, 102.1, t)
    assert [r["outcome"] for r in decisions(tmp_path)] == ["accepted", "skipped"]
    look(m2, T1 + 24 * H, 103.1, t)                                  # the next day
    assert decisions(tmp_path)[-1]["outcome"] == "accepted" and len(adv.asked) == 2


# ====================================================================== no duplicates, also across restarts
def test_a_restart_neither_asks_nor_records_a_second_time(tmp_path):
    adv = Scripted(dict(decision="HOLD"))
    m, _ = setup(tmp_path, adv)
    look(m, T1, 101.2)
    before = (tmp_path / "state" / tk.DECISION_FILE).read_bytes()
    for k in range(1, 4):
        m2, layer2 = setup(tmp_path, adv)
        look(m2, T1 + k * 16 * MIN, 101.2)
    assert (tmp_path / "state" / tk.DECISION_FILE).read_bytes() == before and len(adv.asked) == 1 and layer2.next_attempt(TRG) is None


def test_the_same_question_put_twice_is_answered_from_the_record(tmp_path):
    adv = Scripted(dict(decision="HOLD"), dict(decision="EXIT"))
    cfg, clock = AIConfig(mode="mock"), Clock()
    layer = ad.DecisionLayer(cfg, tmp_path / "state", adv, lambda c: Decimal("0.1"), 4.0, clock=clock, timer=clock)
    kw = dict(trigger=TRG, attempt=1, trade=trade(sl=97.0), reasons=[], picture={}, now=T1, stop=97.0, price=102.0, hours_held=6.0)
    a, b = layer.evaluate(**kw), layer.evaluate(**kw)
    assert a == b and a["decision"] == "HOLD" and len(adv.asked) == 1 and len(decisions(tmp_path, None)) == 2


class Crash(BaseException):
    pass


class Hang:
    """An advisor that does not answer until it is released: the program "ends" while it is thinking."""
    name = "mock"

    def __init__(self):
        self.go, self.asked = threading.Event(), []

    def ask(self, request):
        self.asked.append(request)
        self.go.wait(30)
        return dict(text=json.dumps(dict(trigger=request["trigger"], decision="HOLD", reason="too late")), tokens_in=1, tokens_out=1, cost=0.0)


def test_the_program_ends_while_the_advisor_is_thinking(tmp_path):
    hang, adv = Hang(), Scripted(dict(decision="UPDATE_STOP_LOSS", stop_price=100.2))
    m, _ = setup(tmp_path, hang, inline_wait_seconds=0.0)
    look(m, T1, 101.2)                                                               # the question is out; this program is never heard of again
    adv.asked.append(hang.asked[0])
    assert [r["id"] for r in decisions(tmp_path, None)] == [f"{TRG}:A1"]             # asked, no result
    m2, layer2 = setup(tmp_path, adv)                                                # the new program closes that attempt as a technical failure
    (r1,) = decisions(tmp_path)
    assert r1["id"] == f"{TRG}:D1" and r1["outcome"] == "failed" and r1["code"] == "interrupted" and r1["stop_kept"] == 97.0 and r1["executed"] is False
    look(m2, T1 + 20 * SEC, 101.2)
    assert len(adv.asked) == 1                                                       # attempt 1 is NOT asked again ...
    look(m2, T1 + 16 * MIN, 101.2)
    r2 = decisions(tmp_path)[1]
    assert r2["id"] == f"{TRG}:D2" and r2["outcome"] == "accepted" and adv.asked[1]["attempt"] == 2 and len(records(tmp_path, "trigger")) == 1     # ... attempt 2 is
    m3, _ = setup(tmp_path, adv)
    look(m3, T1 + 40 * MIN, 101.2)
    assert len(decisions(tmp_path)) == 2 and len(adv.asked) == 2
    hang.go.set()                                                                    # the old program's worker answers at last: nobody listens
    assert len(decisions(tmp_path)) == 2


@pytest.mark.parametrize("lose", ["state", "state and backup"])
def test_a_trigger_written_just_before_a_crash_still_gets_its_one_decision(tmp_path, monkeypatch, lose):
    adv = Scripted(dict(decision="HOLD"))
    m, _ = setup(tmp_path, adv)
    look(m, T1, 100.2)
    monkeypatch.setattr(ad.DecisionLayer, "evaluate", lambda *a, **k: (_ for _ in ()).throw(Crash()))     # dies after the trigger line, before the question
    with pytest.raises(Crash):
        look(m, T1 + 20 * SEC, 101.2)
    monkeypatch.undo()
    for n in ([tk.STATE_FILE] if lose == "state" else [tk.STATE_FILE, tk.BACKUP_FILE]):
        (tmp_path / "state" / n).unlink(missing_ok=True)
    m2, layer2 = setup(tmp_path, adv)
    look(m2, T1 + 40 * SEC, 101.2)
    look(m2, T1 + 60 * SEC, 101.2)
    assert [r["id"] for r in decisions(tmp_path)] == [f"{TRG}:D1"] and len(adv.asked) == 1 and len(records(tmp_path, "trigger")) == 1


def test_a_half_written_decision_line_is_skipped_kept_and_not_trusted(tmp_path):
    adv = Scripted(dict(decision="HOLD"), dict(decision="EXIT"))
    m, _ = setup(tmp_path, adv)
    look(m, T1, 101.2)
    p = tmp_path / "state" / tk.DECISION_FILE
    whole = p.read_bytes()
    p.write_bytes(whole[: whole.rindex(b'{"trigger"') + 60])                         # the result line is torn; the "asked" line before it is whole
    m2, layer2 = setup(tmp_path, adv)
    assert any("cannot be read" in w for w in m2.warnings) and (tmp_path / "state" / tk.DECISION_DAMAGED_FILE).exists()
    (r,) = decisions_ok(p)
    assert r["outcome"] == "failed" and r["code"] == "interrupted"                   # the result is unknown: a technical failure, not a guess
    look(m2, T1 + 16 * MIN, 101.2)
    assert [x["id"] for x in decisions_ok(p)] == [f"{TRG}:D1", f"{TRG}:D2"] and len(adv.asked) == 2


def decisions_ok(p):
    out = []
    for line in p.read_bytes().split(b"\n"):
        try:
            r = json.loads(line)
            if r["kind"] == "decision":
                out.append(r)
        except ValueError:
            pass
    return out


def test_a_closed_trade_is_not_asked_about(tmp_path):
    adv = Scripted(RuntimeError("x"), dict(decision="EXIT"))
    m, _ = setup(tmp_path, adv)
    look(m, T1, 101.2)
    m.step(T1 + 16 * MIN, [], px(101.2), True, None)                                 # the trade is gone before the retry is due
    m.step(T1 + 32 * MIN, [], px(101.2), True, None)
    assert len(adv.asked) == 1 and len(decisions(tmp_path)) == 1


def test_triggers_owed_at_the_same_time_become_one_question_and_none_is_lost(tmp_path):
    """Phase 6 (cost): two triggers of one trade that are owed at once are ONE question, about the newest, carrying the reasons of both.
    The older one is recorded as combined into it. Nothing is dropped without a record, and nobody is asked twice about the same moment."""
    adv = Scripted()
    m, _ = setup(tmp_path, adv, cooldown=0)
    t = trade(sl=90.0)
    st = look(m, T1, 100.2, t)
    st["to_decide"] = [dict(trigger=f"{TID}:T7", attempt=1, not_before=None, reasons=[]), dict(trigger=f"{TID}:T8", attempt=1, not_before=None, reasons=[])]
    look(m, T1 + 20 * SEC, 100.2, t)
    look(m, T1 + 40 * SEC, 100.2, t)
    assert [q["trigger"] for q in adv.asked] == [f"{TID}:T8"] and st["to_decide"] == []
    by = {r["trigger"]: r for r in decisions(tmp_path)}
    assert by[f"{TID}:T7"]["outcome"] == "skipped" and by[f"{TID}:T7"]["code"] == "merged" and f"{TID}:T8" in by[f"{TID}:T7"]["why"]
    assert by[f"{TID}:T8"]["outcome"] == "accepted"


# ====================================================================== off, and what the layer refuses to be
def test_with_the_mode_off_triggers_are_written_and_nothing_else(tmp_path):
    m = tg.Manager(ManageConfig(), tmp_path / "state", None)
    look(m, T1, 101.2)
    assert len(records(tmp_path, "trigger")) == 1 and not (tmp_path / "state" / tk.DECISION_FILE).exists() and m.view()["ai"] == dict(mode="off")
    assert m.store.trades[TID]["to_decide"] == []


def test_the_layer_is_built_only_with_the_advisor_its_mode_names(tmp_path):
    """Phase 6: a real mode exists now. What must still be impossible: mock mode with another advisor, real mode with the mock."""
    class Other:
        name = "claude"

        def ask(self, request):
            raise AssertionError("an advisor the config did not ask for must never be asked")
    with pytest.raises(ValueError, match="never swapped"):
        ad.DecisionLayer(AIConfig(mode="mock"), tmp_path, Other(), lambda c: None, 4.0)
    with pytest.raises(ValueError, match="never swapped"):
        ad.DecisionLayer(AIConfig(mode="real"), tmp_path, ad.MockAdvisor(AIConfig()), lambda c: None, 4.0)
    with pytest.raises(ValueError, match="only built in mock or real mode"):
        ad.DecisionLayer(AIConfig(mode="off"), tmp_path, ad.MockAdvisor(AIConfig()), lambda c: None, 4.0)
    assert not list(tmp_path.iterdir())


def test_a_broken_decision_recorder_does_not_stop_tracking_or_triggers(tmp_path, monkeypatch):
    m, layer = setup(tmp_path, cooldown=0)
    monkeypatch.setattr(ad.DecisionLayer, "evaluate", lambda *a, **k: 1 / 0)
    t = trade(sl=90.0)
    look(m, T1, 101.2, t)
    st = look(m, T1 + 20 * SEC, 102.2, t)
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1", "M2"] and len(records(tmp_path, "trigger")) == 2
    assert m.view()["ai"]["error"] and any("decision recording failed" in w for w in m.warnings) and len(st["to_decide"]) == 1     # still owed (as ONE combined question)
    monkeypatch.undo()
    look(m, T1 + 40 * SEC, 102.2, t)
    look(m, T1 + 60 * SEC, 102.2, t)
    assert [(r["trigger"], r["code"]) for r in decisions(tmp_path)] == [(f"{TID}:T1", "merged"), (f"{TID}:T2", "")] and m.view()["ai"]["error"] == ""


# ====================================================================== near the stop: the CONFIRMED stop of this moment
@SIDES
def test_near_stop_follows_a_new_confirmed_stop(tmp_path, d):
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9, milestones=(0.5,)), tmp_path / "state", None)
    t = trade(d, sl=100 - 4 * d)                                     # entry stop: 4.0 away; a quarter of it is 1.0
    m.step(T1, [t], px(100 + 3 * d), True, None)
    t = dict(t, sl=100 + 1 * d)                                      # the stop was moved up to 101 while the price is at 103: 2.0 away; a quarter is 0.5
    m.step(T1 + 20 * SEC, [t], px(100 + 3 * d), True, None)
    st = m.store.trades[TID]
    assert st["stop_ref"] == dict(stop=100 + 1 * d, price=100 + 3 * d, at=(T1 + 20 * SEC).isoformat())
    m.step(T1 + 40 * SEC, [t], px(100 + 1.6 * d), True, None)        # 0.6 left: against the ENTRY stop this would be far away from "near"
    assert records(tmp_path) == []
    m.step(T1 + 60 * SEC, [t], px(100 + 1.4 * d), True, None)        # 0.4 left of 2.0
    (r,) = records(tmp_path, "trigger")[0]["reasons"]
    assert r["type"] == "near_stop" and r["stop"] == 100 + 1 * d and r["distance_when_confirmed"] == pytest.approx(0.02) and r["distance_left"] == pytest.approx(0.004)
    assert r["stop_confirmed_at"] == (T1 + 20 * SEC).isoformat()


def test_the_old_rule_would_have_fired_wrongly_after_a_stop_was_tightened(tmp_path):
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9, milestones=(0.5,)), tmp_path / "state", None)
    t = trade(sl=96.0)
    m.step(T1, [t], px(106.0), True, None)
    t = dict(t, sl=105.0)                                            # tightened to 105 with the price at 106: 1.0 away, which is "25% of the entry distance"
    m.step(T1 + 20 * SEC, [t], px(106.0), True, None)
    m.step(T1 + 40 * SEC, [t], px(105.9), True, None)
    assert records(tmp_path) == []                                   # 0.9 of 1.0 is left: not near
    m.step(T1 + 60 * SEC, [t], px(105.2), True, None)
    assert [r["type"] for r in records(tmp_path, "trigger")[0]["reasons"]] == ["near_stop"]


def test_while_the_stop_is_not_confirmed_nothing_is_measured_and_the_picture_says_so(tmp_path):
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9), tmp_path / "state", None)
    t = dict(trade(sl=96.0), stop_confirmed=False)
    m.step(T1, [t], px(100.0), True, None)
    m.step(T1 + 20 * SEC, [t], px(96.3), True, None)                 # very close to the recorded price, but that stop is not confirmed
    assert records(tmp_path) == [] and m.store.trades[TID]["stop_ref"] is None
    m.step(T1 + 40 * SEC, [t], px(101.2), True, None)
    p = records(tmp_path, "trigger")[0]["picture"]
    assert p["position"]["stop"] is None and p["position"]["stop_confirmed"] is False and p["position"]["stop_recorded"] == 96.0
    assert p["observed"]["distance_to_stop"] is None
    m.step(T1 + 60 * SEC, [dict(t, stop_confirmed=True)], px(96.5), True, None)      # confirmed again: measured again
    assert records(tmp_path, "trigger")[-1]["reasons"][0]["type"] == "near_stop"


def test_a_minute_candle_from_before_the_new_stop_was_confirmed_does_not_count(tmp_path):
    from tests.p3_helpers import Minutes, minutes
    a = FILL.floor("1min") + MIN
    f = Minutes(minutes({a: (103.1, 101.1), a + 2 * MIN: (103.1, 101.3)}))            # 101.1 is "near" the new stop of 101 - but it happened before that stop existed
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9, milestones=(0.5,), minute_candles=True), tmp_path / "state", f)
    t = trade(sl=96.0)
    m.step(T1, [t], px(103.0), True, None)
    t = dict(t, sl=101.0)
    m.step(a + MIN + 30 * SEC, [t], px(103.0), True, None)           # the candle `a` is read in the same cycle that first sees the new stop
    assert records(tmp_path) == []
    m.step(a + 3 * MIN + SEC, [t], px(103.0), True, None)            # a later candle touches 101.3: 0.3 of 2.0 left
    (r,) = records(tmp_path, "trigger")[0]["reasons"]
    assert r["type"] == "near_stop" and r["evidence"] == "possible" and r["candle"]["time"] == (a + 2 * MIN).isoformat()


def test_a_late_arriving_candle_from_before_the_new_stop_does_not_count_either(tmp_path):
    from tests.p3_helpers import Minutes, minutes
    a = FILL.floor("1min") + MIN
    f = Minutes(minutes({a: (103.1, 101.1)}))
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9, milestones=(0.5,), minute_candles=True), tmp_path / "state", f)
    t = trade(sl=96.0)
    m.step(T1, [t], px(103.0), True, None)
    f.fail = TimeoutError()                                          # the candle request fails in the cycle that first sees the new stop ...
    t = dict(t, sl=101.0)
    m.step(a + MIN + 30 * SEC, [t], px(103.0), True, None)
    f.fail = None
    m.step(a + MIN + 50 * SEC, [t], px(103.0), True, None)           # ... and that old minute is only read afterwards
    assert m.store.trades[TID]["minute_done"] == a.isoformat() and records(tmp_path) == []


@pytest.mark.parametrize("leg, confirmed", [
    (dict(), True), (dict(protect=dict(S="SENT")), False), (dict(protect=dict(S="UNKNOWN")), False), (dict(protect=dict(S="MISSING")), False),
    (dict(protect=dict(S="CANCELLED")), False), (dict(protect=dict(S="NONE")), False), (dict(protect={}), False),
    (dict(replacing=dict(stage="planned", new="45000")), False), (dict(replacing=dict(stage="cancelled")), False), (dict(sl_price=None), False),
])
def test_a_stop_is_confirmed_only_when_binance_accepted_it_and_no_replacement_is_running(leg, confirmed):
    base = dict(key="1:BTC", coin="BTC", dir=1, ids=dict(E=TID), state="OPEN", qty="0.003", entry_price=45010.0, fill_time=FILL.isoformat(),
                sl_price="44260", protect=dict(S="NEW"), replacing=None)
    (t,) = tg.trades_from_legs({"1:BTC": dict(base, **leg)})
    assert t["stop_confirmed"] is confirmed and (tg.confirmed_stop(t) == 44260.0) is confirmed
    assert tg.confirmed_stop(t) is None or t["sl"] == 44260.0


# ====================================================================== an event id is used once, exactly (Phase 3 review)
def test_an_event_id_is_never_used_twice_however_many_events_lie_between(tmp_path):
    m = tg.Manager(ManageConfig(cooldown_minutes=0, pullback_without_atr=0.9, milestones=(0.5,)), tmp_path / "state", None)
    t = trade(sl=50.0)
    st = look(m, T1, 100.0, t)
    old = f"{TID}:MOMENTUM:first"
    m._event(st, old, "momentum_weakening", "indicator", T1)
    look(m, T1 + 20 * SEC, 100.0, t)                                 # written into trigger 1
    for k in range(600):                                             # far more than the short list of recent ids holds
        m._event(st, f"{TID}:X:{k}", "test", "indicator", T1)
        if k % 50 == 0:
            look(m, T1 + (k + 2) * 20 * SEC, 100.0, t)
    look(m, T1 + 700 * 20 * SEC, 100.0, t)
    assert old not in st["seen"] and len(st["seen"]) == 400          # the short list has forgotten it ...
    m._event(st, old, "momentum_weakening", "indicator", T1)
    assert st["pending"] == []                                       # ... the log has not
    m2 = tg.Manager(ManageConfig(cooldown_minutes=0), tmp_path / "state", None)      # and after a restart the same holds
    st2 = m2.store.trades[TID]
    m2._event(st2, old, "momentum_weakening", "indicator", T1)
    m2._event(st2, f"{TID}:X:3", "test", "indicator", T1)
    assert st2["pending"] == []
    ids = [r["id"] for g in records(tmp_path, "trigger") for r in g["reasons"]]
    assert len(ids) == len(set(ids)) == 601


def test_an_id_that_is_still_waiting_is_not_added_twice(tmp_path):
    m = tg.Manager(ManageConfig(), tmp_path / "state", None)
    st = look(m, T1, 100.0)
    m._event(st, "a:1", "test", "indicator", T1)
    st["seen"] = []                                                  # even if the short list were lost
    m._event(st, "a:1", "test", "indicator", T1)
    assert [p["id"] for p in st["pending"]] == ["a:1"]


def always(self, st, eid, kind, evidence, when, **detail):
    st["pending"].append(dict(id=eid, type=kind, evidence=evidence, at=str(when)))


def test_the_first_guard_alone_stops_a_repeated_near_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(tg.Manager, "_event", always)                # the id check is taken away: only "already fired for this stop" is left
    m = tg.Manager(ManageConfig(cooldown_minutes=600, pullback_without_atr=0.9, milestones=(0.5,)), tmp_path / "state", None)
    t = trade(sl=96.0)
    for k, price in enumerate((100.0, 96.9, 96.8, 97.5, 96.7)):
        m.step(T1 + k * 20 * SEC, [t], px(price), True, None)
    assert len(records(tmp_path, "trigger")[0]["reasons"]) == 1 and m.store.trades[TID]["pending"] == []


def test_the_first_guard_alone_stops_a_candle_from_being_judged_twice(tmp_path, monkeypatch):
    monkeypatch.setattr(tg.Manager, "_event", always)
    hour = FILL.floor("1h") + H
    monkeypatch.setattr(mi, "snapshot", lambda df, now, n: ind(hour, cross=dict(rsi=-1, macd=-1)))
    m = tg.Manager(ManageConfig(cooldown_minutes=600), tmp_path / "state", None)
    t = trade(sl=90.0)
    for k in range(5):
        m.step(hour + H + k * 20 * SEC, [t], px(100.0), True, {"BTC": None})
    assert len(records(tmp_path, "trigger")[0]["reasons"]) == 1 and m.store.trades[TID]["pending"] == []
