"""Phase 4: every rule an advisor's answer must pass, just inside and just outside its limit, for long and short. Pure checks, no I/O."""
import json
from decimal import Decimal

import pytest

from src.live import decisions as dc
from src.live.settings import AIConfig, LiveSettings, load_config

SIDES = pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
TRG = "E-1-BTC-L-26122210-V2:T1"


def ctx(d=1, **kw):
    """A long at 100 with its confirmed stop at 97 and the price at 102 (short: mirrored). Six hours old. Tick 0.1."""
    base = dict(trigger=TRG, direction=d, sent_at=1000.0, now=1001.0, trade_open=True, stop_at_request=100 - 3 * d, stop_now=100 - 3 * d,
                price_now=100 + 2 * d, hours_held=6.0, tick=Decimal("0.1"), min_hold_hours=4.0, max_age=60.0, min_gap=0.002, max_reason=300)
    base.update(kw)
    return base


def ans(decision="HOLD", **kw):
    return json.dumps(dict(dict(trigger=TRG, decision=decision, reason="because"), **kw))


def verdict(text, d=1, **kw):
    return dc.check(text, **ctx(d, **kw))


def rejected(text, code, d=1, **kw):
    v = verdict(text, d, **kw)
    assert v["accepted"] is False and v["code"] == code and v["why"], v
    return v


# ====================================================================== good answers
@SIDES
def test_the_three_decisions_are_accepted_when_everything_is_right(d):
    assert verdict(ans(), d) == dict(accepted=True, code="", why="", decision="HOLD", stop_price=None, reason="because")
    v = verdict(ans("UPDATE_STOP_LOSS", stop_price=100 + d * 0.5), d)
    assert v["accepted"] and v["decision"] == "UPDATE_STOP_LOSS" and v["stop_price"] == 100 + d * 0.5
    assert verdict(ans("EXIT"), d)["accepted"] and verdict(ans("EXIT", stop_price=None), d)["accepted"]       # "stop_price": null says nothing
    assert verdict("  \n" + ans() + "\n ", d)["accepted"]                                                    # blank space around it is not text


def test_hold_needs_neither_a_stop_nor_a_price():
    assert verdict(ans(), stop_at_request=None, stop_now=None, price_now=None, tick=None)["accepted"]


# ====================================================================== format
@pytest.mark.parametrize("text, code", [
    ("", "bad_json"), ("   ", "bad_json"), (None, "bad_json"), (b'{"decision": "HOLD"}', "bad_json"), (dict(decision="HOLD"), "bad_json"),
    ('{"trigger": "x", "decision": "HOLD", "reason": "r"', "bad_json"),                    # cut off
    ("{'trigger': 'x', 'decision': 'HOLD', 'reason': 'r'}", "bad_json"),                   # not JSON quotes
    ('HOLD', "bad_json"), ('Sure! ' + ans(), "bad_json"), (ans() + ' Hope this helps.', "bad_json"), ('```json\n' + ans() + '\n```', "bad_json"),
    (ans() + ans(), "bad_json"),                                                             # two objects
    ('[' + ans() + ']', "bad_format"), ('"HOLD"', "bad_format"), ('42', "bad_format"), ('null', "bad_format"), ('true', "bad_format"),
    ('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": NaN, "reason": "r"}' % TRG, "bad_json"),
    ('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": Infinity, "reason": "r"}' % TRG, "bad_json"),
    ('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": -Infinity, "reason": "r"}' % TRG, "bad_json"),
])
def test_text_that_is_not_one_json_object_is_rejected_and_never_repaired(text, code):
    rejected(text, code)


@pytest.mark.parametrize("change, code", [
    (dict(decision=None), "bad_format"), (dict(decision=["HOLD"]), "bad_format"), (dict(decision=1), "bad_format"), (dict(reason=None), "bad_format"),
    (dict(reason=""), "bad_format"), (dict(reason="   "), "bad_format"), (dict(reason=dict(a=1)), "bad_format"), (dict(reason="x" * 301), "bad_format"),
    (dict(trigger=5), "bad_format"), (dict(confidence=0.9), "bad_format"), (dict(take_profit=110), "bad_format"), (dict(remove_stop=True), "bad_format"),
    (dict(decision="hold"), "bad_decision"), (dict(decision="SELL"), "bad_decision"), (dict(decision="HOLD, EXIT"), "bad_decision"),
    (dict(decision="REMOVE_STOP_LOSS"), "bad_decision"), (dict(decision=""), "bad_decision"),
])
def test_wrong_fields_types_and_words(change, code):
    rejected(ans(**change), code)


@pytest.mark.parametrize("missing", ["trigger", "decision", "reason"])
def test_a_missing_field(missing):
    obj = dict(trigger=TRG, decision="HOLD", reason="r")
    del obj[missing]
    rejected(json.dumps(obj), "bad_format")


def test_a_reason_of_exactly_the_allowed_length_passes():
    assert verdict(ans(reason="x" * 300))["accepted"]


# ====================================================================== contradictions
@pytest.mark.parametrize("text", [
    ans("HOLD", stop_price=100.5), ans("EXIT", stop_price=100.5), ans("HOLD", stop_price=0), ans("UPDATE_STOP_LOSS"), ans("UPDATE_STOP_LOSS", stop_price=None),
    '{"trigger": "%s", "decision": "HOLD", "decision": "EXIT", "reason": "r"}' % TRG,
    '{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": 100.5, "stop_price": 90, "reason": "r"}' % TRG,
])
def test_answers_that_contradict_themselves(text):
    rejected(text, "contradiction")


# ====================================================================== old answers
def test_an_answer_for_another_trigger_is_old():
    rejected(ans(trigger=TRG[:-1] + "2"), "old_answer")
    rejected(ans(trigger=""), "old_answer")


def test_the_age_limit():
    assert verdict(ans(), now=1060.0)["accepted"]
    assert "61 seconds" in rejected(ans(), "old_answer", now=1061.0)["why"]
    rejected(ans(), "old_answer", now=999.0)                               # "from the future": a clock problem, not trusted either
    rejected(ans(), "old_answer", now=float("nan"))


@SIDES
def test_a_closed_trade_or_a_changed_stop_makes_the_answer_old(d):
    rejected(ans("EXIT"), "old_answer", d, trade_open=False)
    rejected(ans(), "old_answer", d, stop_now=100 - 2 * d)                 # the stop was moved meanwhile
    rejected(ans("UPDATE_STOP_LOSS", stop_price=100.0), "old_answer", d, stop_now=None)       # it is being replaced right now


# ====================================================================== EXIT
@SIDES
def test_exit_by_judgement_only_after_four_hours(d):
    assert "4 hours" in rejected(ans("EXIT"), "exit_too_early", d, hours_held=3.999)["why"]
    assert verdict(ans("EXIT"), d, hours_held=4.0)["accepted"]
    rejected(ans("EXIT"), "exit_too_early", d, hours_held=float("nan"))
    assert verdict(ans("UPDATE_STOP_LOSS", stop_price=100.0), d, hours_held=0.1)["accepted"]             # tightening the stop is allowed at any time


# ====================================================================== UPDATE_STOP_LOSS
@pytest.mark.parametrize("price", ['"100.5"', "true", "[100.5]", '{"p": 100.5}', "0", "-5", "0.0", "1e999", "-1e999"])
def test_a_stop_price_that_is_not_a_positive_finite_number(price):
    rejected('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": %s, "reason": "r"}' % (TRG, price), "bad_price")


@SIDES
def test_the_stop_may_only_move_in_the_trades_favour(d):
    stop = 100 - 3 * d
    assert verdict(ans("UPDATE_STOP_LOSS", stop_price=round(stop + d * 0.1, 1)), d)["accepted"]              # one tick better
    assert "only move in the trade's favour" in rejected(ans("UPDATE_STOP_LOSS", stop_price=stop), "stop_not_better", d)["why"]      # the same
    rejected(ans("UPDATE_STOP_LOSS", stop_price=round(stop - d * 0.1, 1)), "stop_not_better", d)             # one tick looser
    rejected(ans("UPDATE_STOP_LOSS", stop_price=round(stop - d * 20, 1)), "stop_not_better", d)              # far away = removed in all but name


@SIDES
def test_the_stop_must_stay_on_the_safe_side_of_the_price_with_the_minimum_gap(d):
    price = 100 + 2 * d                                                     # 0.2% of it is 0.204 (long) / 0.196 (short)
    ok, close = (101.7, 101.8) if d > 0 else (98.2, 98.1)
    assert verdict(ans("UPDATE_STOP_LOSS", stop_price=ok), d)["accepted"]
    assert "0.2%" in rejected(ans("UPDATE_STOP_LOSS", stop_price=close), "stop_too_close", d)["why"]
    rejected(ans("UPDATE_STOP_LOSS", stop_price=price), "stop_too_close", d)                    # at the price: it would fire at once
    rejected(ans("UPDATE_STOP_LOSS", stop_price=price + d * 5), "stop_too_close", d)            # beyond the price: the wrong side
    assert verdict(ans("UPDATE_STOP_LOSS", stop_price=close), d, min_gap=0.001)["accepted"]     # the gap is a setting, not a law


@SIDES
def test_a_price_off_the_exchange_grid_is_rejected_not_rounded(d):
    v = rejected(ans("UPDATE_STOP_LOSS", stop_price=100.05), "off_grid", d)
    assert v["stop_price"] == 100.05 and "not rounded" in v["why"]
    rejected('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": 100.10000000000001, "reason": "r"}' % TRG, "off_grid", d)
    for good in ("100.1", "100.10", "100", "1.001e2", "100.0"):
        assert verdict('{"trigger": "%s", "decision": "UPDATE_STOP_LOSS", "stop_price": %s, "reason": "r"}' % (TRG, good), d)["accepted"], good
    assert verdict(ans("UPDATE_STOP_LOSS", stop_price=100.05), d, tick=Decimal("0.05"))["accepted"]


@SIDES
def test_without_a_confirmed_stop_a_price_or_a_grid_no_stop_is_accepted(d):
    up = ans("UPDATE_STOP_LOSS", stop_price=100.0)
    rejected(up, "no_confirmed_stop", d, stop_at_request=None, stop_now=None)
    rejected(up, "no_price", d, price_now=None)
    rejected(up, "no_price", d, price_now=0.0)
    rejected(up, "grid_unknown", d, tick=None)
    rejected(up, "grid_unknown", d, tick=Decimal("0"))


def test_a_rejection_still_shows_what_was_asked_but_is_not_accepted():
    v = rejected(ans("UPDATE_STOP_LOSS", stop_price=90.0), "stop_not_better")
    assert v["decision"] == "UPDATE_STOP_LOSS" and v["stop_price"] == 90.0 and v["reason"] == "because"
    v = rejected("garbage", "bad_json")
    assert v["decision"] is None and v["stop_price"] is None


def test_very_deep_or_very_long_text_is_just_a_bad_answer():
    rejected("[" * 100000, "bad_json")
    assert verdict('{"a":' * 5000 + "1" + "}" * 5000)["accepted"] is False
    rejected(ans(reason="x" * 1_000_000), "bad_format")


def test_checking_never_raises_whatever_comes_in():
    for junk in (object(), 3.5, [], "\x00", "{" * 50, '{"decision": {"a": {"b": {}}}}', '{"trigger": null}', "\ud800"):
        assert dc.check(junk, **ctx())["accepted"] is False


# ====================================================================== settings
def test_only_off_mock_and_real_exist():
    assert AIConfig().mode == "off" and LiveSettings().ai.mode == "off" and AIConfig().execute is False
    assert AIConfig.from_config(dict(mode="mock")).mode == "mock" and AIConfig.from_config(None).mode == "off"
    assert AIConfig.from_config(dict(mode="real")).mode == "real"             # Phase 6
    for word in ("live", "claude", "anthropic", "on", "MOCK", "REAL", "", None, True, 1):
        with pytest.raises(ValueError, match="must be one of"):
            AIConfig.from_config(dict(mode=word))


def test_the_shipped_config_is_off_with_the_documented_numbers():
    import dataclasses

    c = AIConfig.from_config(load_config()["ai"])
    assert c.mode == "off" and c.execute is False and c.min_stop_gap == 0.002 and c.max_answer_age_seconds == 60
    assert c.daily_budget_usd == 15.0 and c.timeout_seconds == 45 and c.max_calls_per_trade_per_day == 10 and c.stop_must_clear_breakeven is True
    assert dataclasses.replace(c, daily_budget_usd=2.0, timeout_seconds=20.0) == AIConfig(mode="off")       # everything else is the built-in default


@pytest.mark.parametrize("bad", [
    dict(daily_budget_usd=-1), dict(daily_budget_usd="2"), dict(timeout_seconds=0), dict(max_answer_age_seconds=0), dict(min_stop_gap=0), dict(min_stop_gap=0.5),
    dict(max_reason_chars=5), dict(max_reason_chars=50.5), dict(mock_cost_per_call=-0.1), dict(mock_stop_m2=0.0, mock_stop_m1=0.01), dict(mock_stop_m3=True),
    dict(model="not a model!"), dict(api_key="x"), dict(auth_token="x"), dict(effort="extreme"), dict(provider="other"), dict(execute="yes"),
    dict(base_url="http://insecure.example"), dict(base_url="https://user:pw@gw.example"), dict(max_calls_per_trade_per_day=11),
    dict(target_calls_per_trade_per_day=8, max_calls_per_trade_per_day=6), dict(reconcile_max_age_seconds=1), dict(max_clock_offset_seconds=0),
])
def test_a_wrong_ai_setting_stops_the_start(bad):
    with pytest.raises(ValueError, match=r"config \[ai\]"):
        AIConfig.from_config(bad)
