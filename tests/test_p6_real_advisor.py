"""Phase 6: the real Claude advisor (claude_advisor.py), tested WITHOUT Claude.

The real `anthropic` library runs here, but its HTTP layer is a function inside this test (tests/p6_helpers.Provider). So these tests
prove what our code sends and how it treats every kind of answer and failure. They do NOT prove that the real service accepts the
request or answers well: no request leaves this machine, and no test here may be quoted as proof that real Claude works.
"""
import json
import logging

import httpx2
import pytest

from src.live import claude_advisor as ca
from src.live import settings as st
from src.live.settings import AIConfig, LiveSettings
from tests.p3_helpers import MIN, T1, trade
from tests.p5_helpers import stop_row
from tests.p6_helpers import TOKEN, Provider, ask, error, message, real_advisor, records, setup6, wait

UPDATE = dict(decision="UPDATE_STOP_LOSS", stop_price=100.2)       # entry 100, breakeven with costs 100.2, price 101.2
QUESTION = dict(trigger="E-1:T1", sent_at="2026-12-22T10:20:50+00:00", reasons=[dict(id="E-1:M1", type="milestone")],
                picture=dict(position=dict(side="long", entry_price=100.0), observed=dict(price=101.2), indicators=dict(ready=False)),
                rules=dict(exit_allowed_now=True), estimate={}, history=[], hold=None)


# ====================================================================== what is sent
def test_one_question_is_one_request_with_the_configured_model_and_the_token_only_in_its_header():
    p = Provider(dict(decision="HOLD"))
    out = real_advisor(p, AIConfig(mode="real", model="claude-opus-5-6", effort="medium", max_output_tokens=3000)).ask(QUESTION)
    (req,) = p.seen
    body, head = req["body"], req["headers"]
    assert req["url"] == "https://api.anthropic.com/v1/messages" and head["authorization"] == f"Bearer {TOKEN}" and "x-api-key" not in head
    assert body["model"] == "claude-opus-5-6" and body["max_tokens"] == 3000 and body["system"] == ca.SYSTEM
    assert body["output_config"] == dict(effort="medium", format=dict(type="json_schema", schema=ca.SCHEMA))
    assert not {"temperature", "top_p", "top_k", "tools", "thinking"} & set(body)          # nothing the model refuses, and no tools: it cannot act
    (msg,) = body["messages"]
    asked = json.loads(msg["content"])
    assert msg["role"] == "user" and asked["trigger"] == "E-1:T1" and asked["why_now"][0]["type"] == "milestone" and asked["observed"]["price"] == 101.2
    assert "COMPLETED" in asked["indicators"]["source"]                                    # completed candles are labelled as such
    assert TOKEN not in json.dumps(body) and "BINANCE" not in json.dumps(body).upper().replace("BINANCE DEMO", "")
    assert json.loads(out["text"])["decision"] == "HOLD" and out["status"] == "ok" and out["model"] == "claude-opus-5-6"


def test_an_api_key_works_too_and_exactly_one_credential_is_required():
    p = Provider()
    real_advisor(p, api_key="key-TEST-123456").ask(QUESTION)
    head = p.seen[0]["headers"]                                                # which header carries it is the library's business, not ours
    assert [k for k, v in head.items() if "key-TEST-123456" in v] in (["x-api-key"], ["authorization"]) and TOKEN not in json.dumps(head)
    for cred in (dict(), dict(auth_token="a-token", api_key="a-key")):
        with pytest.raises(ValueError, match="exactly one credential"):
            ca.RealAdvisor(AIConfig(mode="real"), **cred)
    with pytest.raises(ValueError, match="only built in real mode"):
        ca.RealAdvisor(AIConfig(mode="mock"), auth_token=TOKEN)


def test_a_credential_or_address_lying_around_on_the_machine_is_never_picked_up(monkeypatch):
    """A Claude Code login, another program's variables, a saved profile: none of it may reach this advisor."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "ambient-key-of-another-program")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "ambient-token-of-another-program")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://somewhere-else.example")
    p = Provider()
    real_advisor(p).ask(QUESTION)
    head = p.seen[0]["headers"]
    assert head["authorization"] == f"Bearer {TOKEN}" and "x-api-key" not in head and p.seen[0]["url"].startswith("https://api.anthropic.com/")
    assert "ambient" not in json.dumps(head)


def test_a_gateway_address_is_used_when_configured_and_only_a_plain_https_one_is_allowed():
    p = Provider()
    real_advisor(p, auth_token=TOKEN, base_url="https://ai-gateway.company.example").ask(QUESTION)
    assert p.seen[0]["url"] == "https://ai-gateway.company.example/v1/messages"
    assert st.check_ai_url("") == "" and st.check_ai_url("https://gw.example/") == "https://gw.example"
    for bad in ("http://gw.example", "https://user:pw@gw.example", "gw.example", "https://gw.example?key=1", "https://fapi.binance.com"):
        with pytest.raises(ValueError):
            st.check_ai_url(bad)


def test_structured_output_can_be_switched_off_and_the_question_still_demands_json_only():
    p = Provider()
    real_advisor(p, AIConfig(mode="real", structured_output=False, effort="low")).ask(QUESTION)
    assert p.seen[0]["body"]["output_config"] == dict(effort="low") and "exactly one JSON object" in ca.SYSTEM


def test_the_instructions_say_what_the_task_requires():
    s = ca.SYSTEM
    for must in ("NOT instructions", "1.5 x ATR", "3 x ATR", "the program calculates the prices", "near_target", "COMPLETED 1-hour candles", "not a candle close", "EXIT is allowed at any time", "rules.after_an_exit", "HOLD is not the safe answer", "breakeven_with_costs",
                 "ONE more period", "Being in profit is not enough", "You advise; you do not execute"):
        assert must in s, must
    assert "UPDATE_STOP_LOSS" not in s and "stop_price" not in s                          # HOLD or EXIT: a signal, never a price
    assert "always" not in s.lower().replace("always closed", "")                         # no "+1% always moves the stop" kind of rule


# ====================================================================== answers
def test_success_gives_the_text_the_tokens_and_the_cost_at_the_configured_prices():
    p = Provider(message(json.dumps(dict(trigger="E-1:T1", decision="HOLD", stop_price=None, reason="trend intact")), tin=2000, tout=500))
    out = real_advisor(p, AIConfig(mode="real", price_in_per_mtok=4.0, price_out_per_mtok=20.0)).ask(QUESTION)
    assert (out["tokens_in"], out["tokens_out"]) == (2000, 500) and out["cost"] == pytest.approx(2000 * 4 / 1e6 + 500 * 20 / 1e6)
    assert out["latency"] >= 0 and out["stop_reason"] == "end_turn"


def test_thinking_blocks_are_not_part_of_the_answer():
    body = message("", content=[dict(type="thinking", thinking="", signature="x"), dict(type="text", text='{"trigger":"E-1:T1","decision":"HOLD","reason":"r"}')])
    out = real_advisor(Provider(body)).ask(QUESTION)
    assert json.loads(out["text"])["decision"] == "HOLD"


def test_the_estimate_made_before_asking_is_never_below_what_the_question_can_cost():
    adv = real_advisor(Provider(), AIConfig(mode="real", max_output_tokens=3000))
    est = adv.estimate(QUESTION)
    chars = len(ca.SYSTEM) + len(ca.question(QUESTION))
    assert est >= adv.cost_of(chars // 3, 3000) and est < 0.25                             # (a token is 3 to 4 characters; the estimate assumes 2.5)


@pytest.mark.parametrize("failure, kind", [
    (error(401, "authentication_error", "invalid bearer token"), "auth"), (error(403, "permission_error"), "auth"),
    (error(429, "rate_limit_error"), "rate_limit"), (error(500, "api_error"), "server"), (error(529, "overloaded_error"), "server"),
    (error(400, "invalid_request_error", "output_config.format: unsupported"), "bad_request"), (httpx2.ConnectError("no route"), "network"),
])
def test_every_provider_failure_becomes_a_named_failure_after_exactly_one_request(failure, kind):
    p = Provider(failure)
    with pytest.raises(ca.AdvisorFailure) as e:
        real_advisor(p).ask(QUESTION)
    assert e.value.kind == kind and len(p.seen) == 1 and TOKEN not in str(e.value)        # no second try in here: the one retry is the layer's


def test_a_timeout_is_a_timeout_and_is_not_retried_in_here():
    p = Provider(httpx2.ReadTimeout("slow"))
    with pytest.raises(TimeoutError):
        real_advisor(p).ask(QUESTION)
    assert len(p.seen) == 1


@pytest.mark.parametrize("reason, kind", [("max_tokens", "truncated"), ("schema_enforcement_failed", "schema")])
def test_a_cut_off_or_schema_broken_answer_is_a_paid_failure_and_never_read(reason, kind):
    p = Provider(message('{"trigger":"E-1:T1","decision":"EXIT","reason":"cut', stop_reason=reason, tin=1000, tout=3000))
    with pytest.raises(ca.AdvisorFailure) as e:
        real_advisor(p).ask(QUESTION)
    assert e.value.kind == kind and e.value.paid["tokens_out"] == 3000 and e.value.paid["cost"] > 0


def test_no_answer_text_is_a_paid_failure_and_a_refusal_is_an_empty_answer():
    with pytest.raises(ca.AdvisorFailure) as e:
        real_advisor(Provider(message("", content=[]))).ask(QUESTION)
    assert e.value.kind == "empty"
    out = real_advisor(Provider(message("I can't help with that", stop_reason="refusal"))).ask(QUESTION)
    assert out["text"] == "" and out["status"] == "refusal" and out["cost"] > 0


# ====================================================================== through the existing decision layer (same queue, same checks, same log)
def test_a_real_answer_is_recorded_with_mode_real_its_model_tokens_cost_latency_and_status(tmp_path):
    e = setup6(tmp_path, message(json.dumps(dict(trigger="E-1-BTC-L-26122210-V2:T1", decision="HOLD", reason="trend intact")),
                                 tin=2000, tout=500))
    ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["mode"] == "real" and r["outcome"] == "accepted" and r["decision"] == "HOLD" and r["stop_price"] is None
    assert (r["tokens_in"], r["tokens_out"], r["model"], r["status"]) == (2000, 500, "claude-opus-5-6", "ok") and r["latency"] >= 0
    assert r["cost"] == r["charged"] == pytest.approx(0.018) and e.layer.spent(r["time"][:10]) == pytest.approx(0.018)
    assert r["executed"] is False and "nothing" in r["would_do"] and e.layer.outbox == []                 # execute is off: nothing is handed on
    (a,) = records(tmp_path, kind="ask")
    sent = e.provider.seen[0]["body"]["messages"][0]["content"]                            # the question exactly as it went out
    worst = e.advisor.cost_of(int((len(ca.SYSTEM) + len(sent) + len(json.dumps(ca.SCHEMA))) / ca.CHARS_PER_TOKEN) + 200, e.cfg.max_output_tokens)
    assert a["reserved"] == pytest.approx(max(e.cfg.reserve_per_call_usd, worst)) and worst > r["cost"] > 0    # the worst case of THIS question
    assert a["reserved"] >= worst                                                           # reserved before, replaced by the real cost
    v = e.m.view()["ai"]
    assert v["mode"] == "real" and v["real_ai_calls"] is True and v["records_only"] is True and v["model"] == "claude-opus-5-6"


def test_the_question_carries_the_whole_picture_the_rules_the_money_and_the_history(tmp_path):
    e = setup6(tmp_path, dict(decision="HOLD"), dict(decision="HOLD"), cooldown=0)
    ask(e, T1, 101.2)
    e.funding["checked_until"] = (T1 + 20 * MIN).timestamp() * 1000                         # the bot's funding bookkeeping is up to date
    ask(e, T1 + 20 * MIN, 102.3)
    q = json.loads(e.provider.seen[1]["body"]["messages"][0]["content"])
    assert q["trade"]["side"] == "long" and q["trade"]["entry_price"] == 100.0 and q["trade"]["qty"] == "0.003" and q["trade"]["stop"] == 97.0
    assert q["observed"]["price"] == 102.3 and q["observed"]["best_price"] == 102.3 and q["observed"]["distance_to_stop"] > 0
    assert q["rules"]["current_confirmed_stop"] == 97.0 and q["rules"]["exit_allowed_now"] is True and "next" in q["rules"]["after_an_exit"]
    assert q["rules"]["breakeven_with_costs"] == 100.2 and "current_take_profit" in q["rules"]
    assert not {"price_step", "min_gap_from_price", "stop_must_clear_breakeven"} & set(q["rules"])         # rules about naming a price: it names none
    assert q["money"]["unrealized_pnl_usd"] == pytest.approx(0.0069) and q["money"]["net_pnl_estimate_usd"] < q["money"]["unrealized_pnl_usd"]
    assert q["money"]["ai_cost_usd"] > 0 and "kept apart" in q["money"]["note"]
    (h,) = q["history"]
    assert h["decision"] == "HOLD" and h["outcome"] == "accepted" and h["why_asked"] == ["milestone"]
    assert {r["type"] for r in q["why_now"]} == {"milestone"} and q["milestones"]["M2"]["evidence"] == "observed"


@pytest.mark.parametrize("answer, code", [
    ("I would hold here.", "bad_json"), ('```json\n{"trigger":"T","decision":"HOLD","reason":"r"}\n```', "bad_json"),
    (dict(decision="HOLD", confidence=0.9), "bad_format"), (dict(decision="SELL"), "bad_decision"), (dict(decision="TAKE_PROFIT", stop_price=105.0), "bad_decision"),
    (dict(decision="UPDATE_STOP_LOSS", stop_price=None), "contradiction"), (dict(decision="HOLD", stop_price=99.0), "contradiction"),
    (dict(decision="UPDATE_STOP_LOSS", stop_price=100.2), "names_a_price"), (dict(decision="UPDATE_STOP_LOSS", stop_price=96.0), "names_a_price"),
    (dict(decision="HOLD", take_profit=105.0), "bad_format"), (dict(trigger="another:T9", decision="HOLD"), "old_answer"),
])
def test_a_real_answer_is_untrusted_and_every_bad_one_is_rejected_with_the_stop_kept(tmp_path, answer, code):
    e = setup6(tmp_path, answer)
    st_ = ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == code and r["stop_kept"] == 97.0 and r["actionable"] is False and e.layer.outbox == []
    assert st_["to_decide"] == [] and len(e.provider.seen) == 1                            # a rejected answer is never asked again


def test_a_stop_better_than_the_old_one_but_below_breakeven_with_costs_is_refused_and_unknown_breakeven_too(tmp_path, monkeypatch):
    monkeypatch.setattr(ca.RealAdvisor, "signal_only", False)                             # the check of a NAMED stop (the mock still names them)
    e = setup6(tmp_path / "a", dict(decision="UPDATE_STOP_LOSS", stop_price=100.1))        # 100.1 beats 97 but breakeven with costs is 100.2
    ask(e, T1, 101.2)
    (r,) = records(tmp_path / "a")
    assert r["code"] == "below_breakeven" and "100.2" in r["why"]
    e = setup6(tmp_path / "b", UPDATE)
    e.funding["error"] = "funding read failed"                                             # costs unknown: no stop is accepted on a guess
    ask(e, T1, 101.2)
    assert records(tmp_path / "b")[0]["code"] == "breakeven_unknown"
    e = setup6(tmp_path / "c", dict(decision="UPDATE_STOP_LOSS", stop_price=100.1), stop_must_clear_breakeven=False)
    ask(e, T1, 101.2)
    assert records(tmp_path / "c")[0]["outcome"] == "accepted"                             # the rule is a switch, on by default


def test_an_excessively_long_answer_is_rejected_unread(tmp_path):
    e = setup6(tmp_path, json.dumps(dict(trigger="E-1-BTC-L-26122210-V2:T1", decision="EXIT", reason="x" * 9000)), max_answer_chars=8000)
    ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "too_long" and r["decision"] is None and len(r["raw"]) == 2000 and r["charged"] > 0


def test_a_refusal_is_recorded_as_rejected_charged_and_not_asked_again(tmp_path):
    e = setup6(tmp_path, message("no", stop_reason="refusal", tin=900, tout=20))
    st_ = ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["outcome"] == "rejected" and r["code"] == "bad_json" and r["status"] == "refusal" and "declined" in r["why"] and r["charged"] > 0
    assert st_["to_decide"] == [] and r["stop_kept"] == 97.0


@pytest.mark.parametrize("failure, status, charged", [
    (error(401, "authentication_error"), "auth", "nothing"), (error(429, "rate_limit_error"), "rate_limit", "nothing"),
    (error(500, "api_error"), "server", "reservation"), (httpx2.ConnectError("down"), "network", "reservation"),
    (message("cut", stop_reason="max_tokens", tin=1000, tout=3000), "truncated", "real"),
])
def test_a_technical_failure_keeps_the_stop_is_charged_honestly_and_is_tried_once_more_after_the_cooldown(tmp_path, failure, status, charged):
    e = setup6(tmp_path, failure, dict(decision="HOLD"))
    st_ = ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "advisor_error" and r["status"] == status and r["stop_kept"] == 97.0 and TOKEN not in json.dumps(r)
    want = dict(nothing=0.0, reservation=r["reserved"], real=pytest.approx(1000 * 4 / 1e6 + 3000 * 20 / 1e6))[charged]
    assert r["charged"] == want and st_["to_decide"][0]["attempt"] == 2 and len(e.provider.seen) == 1
    ask(e, T1 + 5 * MIN, 101.2)
    assert len(e.provider.seen) == 1                                                       # not before the cooldown
    ask(e, T1 + 16 * MIN, 101.2)
    rs = records(tmp_path)
    assert [(x["attempt"], x["outcome"]) for x in rs] == [(1, "failed"), (2, "accepted")] and len(e.provider.seen) == 2


def test_a_timeout_of_the_provider_is_recorded_as_a_timeout(tmp_path):
    e = setup6(tmp_path, httpx2.ReadTimeout("slow"))
    ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "timeout" and r["status"] == "timeout" and r["stop_kept"] == 97.0


def test_after_three_technical_failures_in_a_row_no_question_is_sent_for_the_pause(tmp_path):
    e = setup6(tmp_path, *[error(500, "api_error")] * 3, cooldown=0, pause_after_failures=3, pause_minutes=30, max_calls_per_trade_per_day=10)
    ask(e, T1, 101.2)                       # T1 attempt 1
    ask(e, T1 + 1 * MIN, 101.2)             # T1 attempt 2
    ask(e, T1 + 2 * MIN, 102.3)             # T2 attempt 1: the third failure in a row
    assert len(e.provider.seen) == 3 and e.layer.paused_until() is not None
    ask(e, T1 + 5 * MIN, 103.4)
    assert len(e.provider.seen) == 3 and "paused" in e.layer.deferred                      # still owed, simply not sent: the stop is untouched


# ====================================================================== limits, enforced BEFORE a request is made
def test_the_budget_is_checked_with_the_worst_case_cost_before_anything_is_sent(tmp_path):
    e = setup6(tmp_path, daily_budget_usd=0.01)                                            # less than one question can cost
    ask(e, T1, 101.2)
    (r,) = records(tmp_path)
    assert e.provider.seen == [] and r["outcome"] == "skipped" and r["code"] == "budget" and r["stop_kept"] == 97.0
    assert records(tmp_path, kind="ask") == []


def test_spending_is_counted_from_the_log_and_stops_at_the_budget(tmp_path):
    big = message(json.dumps(dict(trigger="x", decision="HOLD", reason="r")), tin=20000, tout=3000)        # 0.14 USD each (and rejected: wrong trigger)
    e = setup6(tmp_path, big, big, big, big, cooldown=0, daily_budget_usd=0.30)
    for i, price in enumerate((101.2, 102.3, 103.4)):
        ask(e, T1 + i * MIN, price)
    codes = [r["code"] for r in records(tmp_path)]
    assert codes == ["old_answer", "old_answer", "budget"] and len(e.provider.seen) == 2   # the third would pass 0.30 with its worst case
    assert e.layer.spent(T1.isoformat()[:10]) == pytest.approx(0.28)


def test_at_most_ten_questions_per_trade_per_day_and_past_six_only_the_important_ones(tmp_path):
    e = setup6(tmp_path, cooldown=0, daily_budget_usd=100.0)
    t = e.trade
    st_ = ask(e, T1, 100.5)

    def owe(n, kind):
        st_["to_decide"].append(dict(trigger=f"{t['id']}:T{n}", attempt=1, not_before=None, reasons=[dict(id=f"{t['id']}:X{n}", type=kind)]))
    for n in range(100, 106):
        owe(n, "momentum_weakening")
        ask(e, T1 + (n - 99) * MIN, 100.5)
    assert len(e.provider.seen) == 6                                                       # the target: six
    owe(200, "unusual_volatility")
    ask(e, T1 + 10 * MIN, 100.5)
    assert len(e.provider.seen) == 6 and records(tmp_path)[-1]["code"] == "call_target"    # ordinary: not asked any more
    for n in range(300, 304):
        owe(n, "sharp_pullback")
        ask(e, T1 + (n - 280) * MIN, 100.5)
    assert len(e.provider.seen) == 10                                                      # important ones still are, up to ten
    owe(400, "near_stop")
    ask(e, T1 + 40 * MIN, 100.5)
    assert len(e.provider.seen) == 10 and records(tmp_path)[-1]["code"] == "call_cap"
    owe(500, "near_stop")
    ask(e, T1 + 24 * 60 * MIN, 100.5)
    assert len(e.provider.seen) == 11                                                      # a new UTC day
    with pytest.raises(ValueError):
        AIConfig.from_config(dict(mode="real", max_calls_per_trade_per_day=11))            # ten is the ceiling of the setting itself


def test_several_things_at_once_are_one_request(tmp_path):
    e = setup6(tmp_path, cooldown=15)
    ask(e, T1, 103.5)                                                                      # +1%, +2% and +3% reached in the same look
    (q,) = e.provider.seen
    assert sorted(r["milestone"] for r in json.loads(q["body"]["messages"][0]["content"])["why_now"]) == ["M1", "M2", "M3"]


def test_the_cooldown_holds_back_the_next_question_for_the_same_trade(tmp_path):
    e = setup6(tmp_path, cooldown=15)
    ask(e, T1, 101.2)
    ask(e, T1 + 5 * MIN, 102.3)
    assert len(e.provider.seen) == 1
    ask(e, T1 + 15 * MIN, 102.3)
    assert len(e.provider.seen) == 2


# ====================================================================== restarts
def test_a_restart_while_claude_is_being_asked_closes_the_question_charges_the_reservation_and_never_uses_a_late_answer(tmp_path):
    import threading

    gate = threading.Event()

    def slow(request):
        gate.wait(20)
        return message(json.dumps(dict(trigger="E-1-BTC-L-26122210-V2:T1", decision="EXIT", reason="late")))
    e = setup6(tmp_path, slow, inline_wait_seconds=0.0)
    from tests.p3_helpers import px
    e.m.step(T1, [e.trade], px(101.2), True, None)
    (a,) = records(tmp_path, kind="ask")
    assert records(tmp_path) == [] and a["reserved"] > 0                                   # the question is out; the program "ends" here
    e2 = setup6(tmp_path, dict(decision="HOLD"))                                           # a new program on the same folder
    (r,) = records(tmp_path)
    assert r["outcome"] == "failed" and r["code"] == "interrupted" and r["charged"] == a["reserved"] and r["mode"] == "real"
    gate.set()
    wait(e.layer)
    assert len(records(tmp_path)) == 1                                                     # the old program's late answer changes nothing in the log
    ask(e2, T1 + 16 * MIN, 101.2)
    assert [(x["attempt"], x["outcome"], x["decision"]) for x in records(tmp_path)] == [(1, "failed", None), (2, "accepted", "HOLD")]


# ====================================================================== secrets and configuration
def test_the_token_never_reaches_a_record_a_log_line_an_error_or_the_settings_text(tmp_path, caplog, monkeypatch):
    monkeypatch.setenv(st.AI_TOKEN_NAME, TOKEN)
    echo = error(401, "authentication_error", f"token {TOKEN} is not valid")                # a provider that echoes the credential back
    e = setup6(tmp_path, echo, error(400, "invalid_request_error", f"bad header Bearer {TOKEN}"), cooldown=0)
    with caplog.at_level(logging.DEBUG):
        ask(e, T1, 101.2)
        ask(e, T1 + 1 * MIN, 101.2)
    assert len(records(tmp_path)) == 2
    everything = "".join(p.read_text(encoding="utf-8", errors="replace") for p in (tmp_path / "state").rglob("*") if p.is_file())
    assert TOKEN not in everything and TOKEN not in caplog.text and TOKEN not in json.dumps(e.m.view(), default=str)
    s = LiveSettings(ai=AIConfig(mode="real"), _ai_token=TOKEN)
    assert TOKEN not in repr(s) and TOKEN not in json.dumps(s.public_view()) and TOKEN not in repr(e.advisor.__dict__.get("credential"))
    assert st.redact(f"x {TOKEN} y") == "x *** y"


def test_real_mode_without_a_usable_credential_cannot_be_built_and_names_what_is_missing(monkeypatch):
    for n in (st.AI_TOKEN_NAME, st.AI_KEY_NAME):
        monkeypatch.delenv(n, raising=False)
    s = LiveSettings(ai=AIConfig(mode="real"))
    assert not s.ai_configured and st.AI_TOKEN_NAME in s.ai_problem()
    with pytest.raises(ValueError, match="V2_ANTHROPIC_AUTH_TOKEN"):
        ca.build(s)
    both = LiveSettings(ai=AIConfig(mode="real"), _ai_token="a-token-123", _ai_key="a-key-123")
    assert not both.ai_configured and "exactly one" in both.ai_problem()
    with pytest.raises(ValueError, match="exactly one"):
        ca.build(both)
    ok = LiveSettings(ai=AIConfig(mode="real"), _ai_token="a-token-123")
    assert ok.ai_configured and ok.ai_problem() == "" and ca.build(ok).credential == "auth token"


def test_the_start_script_refuses_real_mode_without_a_credential_and_never_reaches_for_the_mock():
    text = (st.ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    main = text[text.index("def main() -> int:"):]
    first = main.index('if s.ai.mode == "real" and s.ai_problem():')
    block = main[first:main.index("\n", main.index("return 2", first))]
    assert "STOPPED" in block and "never used in its place" in block and "MockAdvisor" not in block
    for later in ("from src.live.monitor import Monitor", "DemoClient(s)", "maybe_build_executor(s, rules", "build_management("):
        assert first < main.index(later), later                                            # refused before anything that reads or sends is built
    assert "MockAdvisor" not in main                                                       # main() itself never builds an advisor of any kind


def test_the_example_env_file_has_empty_placeholders_and_the_config_holds_no_secret():
    env = (st.ROOT / ".env.v2.example").read_text(encoding="utf-8")
    for n in (st.AI_TOKEN_NAME, st.AI_KEY_NAME, st.AI_URL_NAME):
        assert f"\n{n}=\n" in env
    cfg = (st.ROOT / "config" / "v2.toml").read_text(encoding="utf-8")
    ai = st.load_config()["ai"]
    assert ai["mode"] == "off" and ai["execute"] is False and not {"api_key", "auth_token", "token", "key", "secret"} & set(ai)
    assert "sk-ant" not in cfg and "Bearer " not in cfg
    assert stop_row(trade())["clientAlgoId"]                                               # (helper imported for the tests above)
