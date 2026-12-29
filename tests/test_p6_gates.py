"""Phase 6: the three gates found in the final review.

1. [ai] execute = false means NOTHING the advisor says changes anything: no stop, no exit, and no longer holding time either.
2. The mock advisor's fixed test rules are never carried out, whatever [ai] execute says.
3. Variables of other programs (ANTHROPIC_...) cannot change what is sent to the AI provider, least of all the credential.

All on the stateful fake exchange and a fake AI provider. No network, no real Claude, no real order.
"""
import os
from dataclasses import replace

import pandas as pd
import pytest

from src.live import ai_actions as act
from src.live import claude_advisor as ca
from src.live import settings as st
from src.live import triggers as tg
from src.live.settings import AIConfig, LiveSettings
from tests.p6_helpers import HOLD_ON, TOKEN, Provider, actions, go, holds, real_advisor, records, stops, world6
from tests.test_live_orders import ALGO, ORDER
from tests.test_p6_extension import GOOD, SAFE_STOP, TID, UP, healthy, is_open, kinds, to
from tests.test_p6_real_advisor import QUESTION

H = 3600
OLD = {"S-1-BTC-L-26122210-V2": ("0.0123", "44260")}


def observe_only(w):
    """The same bot, started again with [ai] execute = false: the settings say so everywhere, and no actor is built (as the start script does)."""
    w.cfg = replace(w.cfg, execute=False)
    w.layer.cfg = w.cfg
    w.actor = w.m.actor = None
    return w


# ====================================================================== one rule, one place
@pytest.mark.parametrize("mode, execute, acts", [("real", True, True), ("real", False, False), ("mock", True, False), ("mock", False, False),
                                                 ("off", True, False), ("off", False, False)])
def test_python_acts_only_with_execute_on_and_the_real_advisor(mode, execute, acts):
    assert AIConfig(mode=mode, execute=execute).acts is acts
    assert AIConfig.from_config(dict(mode=mode, execute=execute)).acts is acts
    with pytest.raises(AttributeError):
        AIConfig(mode=mode, execute=execute).acts = True             # it cannot be set, only derived


def test_every_part_asks_the_same_question():
    src = st.ROOT / "src" / "live"
    for name, needle in (("advisor.py", "if self.cfg.acts:"), ("ai_actions.py", "if not cfg.acts or"), ("extension.py", "self.decider.cfg.acts is True")):
        assert needle in (src / name).read_text(encoding="utf-8"), name
    for name in ("advisor.py", "extension.py"):                       # nowhere does the bare switch decide by itself any more
        assert "cfg.execute" not in (src / name).read_text(encoding="utf-8").replace("self.cfg.execute or self.cfg.mode", ""), name
    run = (st.ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert "if s.ai.acts:" in run and "if s.ai.acts and s.hold.extension_enabled:" in run


# ====================================================================== 1. execute = false extends nothing
def test_with_execute_false_no_trade_is_extended_even_with_a_safe_stop_a_good_profit_and_a_willing_advisor(tmp_path):
    """The case of the review: the stop was moved to breakeven in an earlier run with execute = true. Now the bot runs observe-only."""
    w = observe_only(healthy(tmp_path))
    assert stops(w) == SAFE_STOP and w.hold.acting() is False and w.hold.view()["acting"] is False
    asked = len(w.said.asked)
    to(w, 23.4)                                                      # inside the review window, +3%, stop at breakeven, advisor would say HOLD
    assert len(w.said.asked) == asked and holds(tmp_path) == []      # no review is asked (or paid) for: it could extend nothing
    assert w.hold.facts(tg.trades_from_legs(w.ex.legs)[0], [], w.now)["extension_possible"] is False
    n = len(w.writes())
    to(w, 24.05)
    assert not is_open(w) and [(t["key"], t["reason"]) for t in w.ex.trades] == [("1:BTC", "time")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and stops(w) == {}
    (d,) = holds(tmp_path)
    assert d["kind"] == "denied" and d["code"] == "not_acting" and "execute is false" in d["text"]


def test_with_execute_false_from_the_start_decisions_are_records_and_the_trade_closes_at_24_hours(tmp_path):
    w = world6(tmp_path, UP, hold=HOLD_ON, execute=False)
    w.said.default = dict(decision="HOLD")
    n = len(w.writes())
    go(w, price=GOOD, seconds=1 * H)
    (r,) = records(tmp_path)
    assert r["outcome"] == "accepted" and "act" not in r and "recorded only, not done" in r["would_do"]
    assert w.actor is None and w.layer.outbox == [] and actions(tmp_path) == [] and stops(w) == OLD and w.writes()[n:] == []
    assert w.said.asked[0]["rules"]["python_acts_on_accepted_decisions"] is False and w.said.asked[0]["hold"]["extension_possible"] is False
    to(w, 23.4)
    assert len(w.said.asked) == 1 and holds(tmp_path) == []
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and kinds(tmp_path) == [("DENY", "not_acting")]


def test_a_review_answered_keep_while_acting_grants_nothing_once_execute_is_false(tmp_path):
    """Defence in depth: the review was asked and answered HOLD under execute = true, but before the period was granted the bot runs
    observe-only. The grant step itself refuses."""
    w = healthy(tmp_path)
    w.m.hold = None                                                  # (the grant step is held back)
    to(w, 23.3)
    rec = records(tmp_path)[-1]
    assert rec["decision"] == "HOLD" and rec["outcome"] == "accepted" and any(":HOLD:1" in x for x in rec["reason_ids"])
    observe_only(w)
    w.m.hold = w.hold
    t = tg.trades_from_legs(w.ex.legs)[0]
    assert "execute is false" in w.hold._why_not(t, rec, w.now, GOOD)
    to(w, 23.5)
    assert holds(tmp_path) == [] and w.hold.grants(TID) == []
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and kinds(tmp_path) == [("DENY", "not_acting")]


def test_a_trade_extended_earlier_is_closed_at_the_first_check_of_an_observe_only_run(tmp_path):
    w = healthy(tmp_path)
    to(w, 23.4)
    to(w, 24.5)
    assert is_open(w) and kinds(tmp_path) == [("G1", None)]          # extended, under execute = true
    observe_only(w)
    n = len(w.writes())
    go(w, price=GOOD)                                                # the next 20-second check
    assert not is_open(w) and w.ex.trades[0]["reason"] == "hold_end" and kinds(tmp_path) == [("G1", None), ("END", "not_acting")]
    assert w.writes()[n:] == [("DELETE", ALGO), ("POST", ORDER)] and w.fx.positions.get(("BTCUSDT", "LONG"), 0) == 0


def test_a_hold_policy_whose_decision_layer_cannot_be_read_extends_nothing(tmp_path):
    w = healthy(tmp_path)
    w.hold.decider = object()                                        # no settings to ask: the answer is no
    assert w.hold.acting() is False
    assert w.hold.verdict(dict(key="1:BTC"), w.now + pd.Timedelta(hours=24), GOOD) == (False, "time")


# ====================================================================== 2. the mock never acts
def test_in_mock_mode_with_execute_true_an_accepted_decision_changes_nothing(tmp_path):
    w = world6(tmp_path, UP, mode="mock", execute=True, hold=HOLD_ON)
    w.said.default = dict(decision="HOLD")
    n = len(w.writes())
    go(w, price=GOOD, seconds=1 * H)
    (r,) = records(tmp_path)
    assert r["mode"] == "mock" and r["decision"] == "UPDATE_STOP_LOSS" and r["outcome"] == "accepted"
    assert "act" not in r and "recorded only, not done" in r["would_do"] and r["executed"] is False
    assert w.actor is None and w.layer.outbox == [] and actions(tmp_path) == []
    assert stops(w) == OLD and w.writes()[n:] == [] and w.ex.legs["1:BTC"]["sl_price"] == "44260"
    assert w.said.asked[0]["rules"]["python_acts_on_accepted_decisions"] is False
    v = w.layer.view()
    assert v["mode"] == "mock" and v["records_only"] is True and v["real_ai_calls"] is False


def test_an_actor_handed_a_mock_decision_refuses_it(tmp_path):
    """Even if an actor existed in mock mode (it is not built), and even if a mock decision reached a real-mode actor."""
    for run_mode in ("mock", "real"):
        folder = tmp_path / run_mode
        w = world6(folder, UP, mode="mock", execute=True)
        go(w, price=GOOD, seconds=1 * H)
        (r,) = records(folder)
        cfg = AIConfig(mode=run_mode, execute=True)
        actor = act.Actor(cfg, folder / "state", w.ex, w.layer, safety=lambda: w.safety(), clock_watch=w.watch, price_of=lambda s: w.client.price,
                          min_hold_hours=4.0, armed=lambda: True)
        w.layer.log.logged[r["id"]] = dict(r, act=True, actionable=True)       # as if everything else had marked it for acting
        w.layer.outbox.append(r["id"])
        n = len(w.writes())
        actor.step(w.now)
        (a,) = actions(folder)
        assert a["done"] is False and a["code"] == "not_real" and "real advisor" in a["why"], run_mode
        assert stops(w) == OLD and w.writes()[n:] == []


def test_a_mock_exit_after_four_hours_is_not_carried_out_either(tmp_path):
    w = world6(tmp_path, mode="mock", execute=True)
    w.said.default = dict(decision="EXIT")
    n = len(w.writes())
    go(w, price=45500.0, seconds=4 * H + 600)
    (r,) = records(tmp_path)
    assert r["decision"] == "EXIT" and r["outcome"] == "accepted" and "act" not in r and "would close the trade (recorded only, not done)" == r["would_do"]
    assert is_open(w) and w.ex.trades == [] and w.writes()[n:] == [] and stops(w) == OLD


# ====================================================================== 3. other programs' variables
AMBIENT = dict(ANTHROPIC_CUSTOM_HEADERS="X-Ambient: other-program\nAuthorization: Bearer AMBIENT-SECRET-VALUE\nx-api-key: AMBIENT-KEY-VALUE",
               ANTHROPIC_BASE_URL="https://elsewhere.example", ANTHROPIC_API_KEY="AMBIENT-KEY-VALUE", ANTHROPIC_AUTH_TOKEN="AMBIENT-SECRET-VALUE",
               ANTHROPIC_PROFILE="someone", ANTHROPIC_MODEL="another-model")


def ambient(monkeypatch):
    for k, v in AMBIENT.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("V2_ANTHROPIC_AUTH_TOKEN", "v2-own-setting")
    monkeypatch.setenv("UNRELATED_SETTING", "stays")


@pytest.mark.parametrize("cred", [dict(auth_token=TOKEN), dict(api_key="key-TEST-not-real-0123456789"),
                                  dict(auth_token=TOKEN, base_url="https://gateway.company.example")])
def test_variables_of_other_programs_cannot_change_the_request_or_the_credential(monkeypatch, cred):
    ambient(monkeypatch)
    p = Provider()
    a = real_advisor(p, **cred)
    a.ask(QUESTION)
    (seen,) = p.seen
    own = cred.get("auth_token") or cred["api_key"]
    assert seen["headers"]["authorization"] == f"Bearer {own}"       # this bot's credential, in the header the library uses for both kinds
    assert "x-ambient" not in seen["headers"] and seen["headers"].get("x-api-key") in (None, own)
    assert seen["url"] == (cred.get("base_url") or "https://api.anthropic.com") + "/v1/messages"
    assert seen["body"]["model"] == "claude-opus-5-6"
    assert "AMBIENT" not in str(seen["headers"]) + str(seen["body"])
    assert a.ignored == sorted(AMBIENT) and not [n for n in os.environ if n.upper().startswith("ANTHROPIC_")]
    assert os.environ["V2_ANTHROPIC_AUTH_TOKEN"] == "v2-own-setting" and os.environ["UNRELATED_SETTING"] == "stays"


def test_removing_them_reports_names_only_and_a_clean_machine_reports_nothing(monkeypatch):
    for n in [n for n in os.environ if n.upper().startswith("ANTHROPIC_")]:
        monkeypatch.delenv(n)
    assert st.drop_ambient_ai_env() == []
    ambient(monkeypatch)
    names = st.drop_ambient_ai_env()
    assert names == sorted(AMBIENT) and not any(v in " ".join(names) for v in AMBIENT.values())
    assert st.drop_ambient_ai_env() == []                            # gone for the rest of the process
    assert real_advisor(Provider()).ignored == []


def test_a_client_that_would_carry_another_credential_stops_real_mode_before_anything_is_sent(monkeypatch):
    """If the library picked something up anyway (a variable it reads by itself in a later version, say), the finished client is
    checked and real mode does not start. Simulated by switching the clean-up off."""
    monkeypatch.setattr(ca, "drop_ambient_ai_env", lambda: [])
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer AMBIENT-SECRET-VALUE")
    p = Provider()
    for cred in (dict(auth_token=TOKEN), dict(api_key="key-TEST-not-real-0123456789")):
        with pytest.raises(ValueError) as e:
            real_advisor(p, **cred)
        assert "would not send this bot's own credential" in str(e.value) and "AMBIENT" not in str(e.value) and TOKEN not in str(e.value)
    with pytest.raises(ValueError, match="would not send this bot's own credential"):
        ca.build(LiveSettings(ai=AIConfig(mode="real"), _ai_token=TOKEN))
    assert p.seen == []
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Harmless: 1")  # (a header that leaves the credential alone does not trip this check)
    assert real_advisor(p).credential == "auth token"


def test_the_finished_client_is_checked_against_its_address_too(monkeypatch):
    a = real_advisor(Provider())
    a.address = "https://elsewhere.example"                          # as if the client had been built for another address than the bot's
    with pytest.raises(ValueError, match="own address"):
        a._confirm(TOKEN)
    a.address = "https://api.anthropic.com"
    a._confirm(TOKEN)
    with pytest.raises(ValueError):
        a._confirm("some-other-credential-0123")
