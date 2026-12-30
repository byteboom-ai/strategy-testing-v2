"""scripts/ai_connection_test.py: ONE question to real Claude, without trading. Tested WITHOUT Claude.

The real `anthropic` library runs here with a fake HTTP layer (tests/p6_helpers.Provider), so these tests prove what the script sends,
when it sends nothing, and how it reports each kind of answer. They do NOT prove that the real service accepts the question: no request
leaves this machine, and the script itself has never been run with `--send` against the real service.
"""
import ast
import json
from pathlib import Path

import pytest

from src.live import claude_advisor as ca
from src.live.settings import AIConfig
from tests.p6_helpers import TOKEN, Provider, error, message, real_advisor
from tests.test_v2_database_isolation import script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ai_connection_test.py"
GO = ("--send", "--confirm", "ASK CLAUDE")


class Run:
    def __init__(self, monkeypatch, tmp_path, *answers, token=TOKEN):
        for k in ("V2_ANTHROPIC_AUTH_TOKEN", "V2_ANTHROPIC_API_KEY", "V2_ANTHROPIC_BASE_URL"):
            monkeypatch.delenv(k, raising=False)
        if token:
            monkeypatch.setenv("V2_ANTHROPIC_AUTH_TOKEN", token)
        monkeypatch.setenv("V2_STATE_DIR", str(tmp_path / "state"))
        self.m, self.p, self.out, self.built = script("ai_connection_test", monkeypatch), Provider(*answers), [], []

        def fake(s, cfg):                                                                           # ca.build, with the fake HTTP layer under the real library
            if s.ai_problem():
                raise ValueError(s.ai_problem())
            self.built.append(cfg)
            return real_advisor(self.p, cfg)

        monkeypatch.setattr(self.m, "advisor_for", fake)

    def go(self, *argv, typed=""):
        code = self.m.main(list(argv), ask=lambda prompt: typed, say=self.out.append)
        self.text = "\n".join(self.out)
        return code


def answer(**kw):
    return dict(dict(trigger="EXAMPLE-1:T1", decision="HOLD", stop_price=None, reason="Trend and momentum are intact; the stop is far enough."), **kw)


# ====================================================================== when nothing is sent
def test_without_send_nothing_is_sent_and_no_advisor_is_even_built(monkeypatch, tmp_path):
    r = Run(monkeypatch, tmp_path)
    assert r.go() == 0 and not r.p.seen and not r.built
    assert "NOTHING WAS SENT" in r.text and "claude-opus-5-6" in r.text and "The most this one question can cost: about 0.0" in r.text
    assert "credential in .env.v2: set" in r.text and TOKEN not in r.text
    assert not (tmp_path / "state").exists()                                                        # no file, no folder


def test_without_a_credential_it_says_which_names_are_missing_and_send_stops(monkeypatch, tmp_path):
    r = Run(monkeypatch, tmp_path, token=None)
    assert r.go() == 0 and "credential in .env.v2: NONE" in r.text and "It cannot be sent yet: neither V2_ANTHROPIC_AUTH_TOKEN nor V2_ANTHROPIC_API_KEY" in r.text
    assert r.go(*GO) == 2 and "STOPPED:" in r.text and "Nothing was sent" in r.text and not r.p.seen


@pytest.mark.parametrize("typed", ["", "yes", "ask claude", "ASK", "ASK CLAUDE NOW"])
def test_send_without_the_typed_words_sends_nothing(monkeypatch, tmp_path, typed):
    r = Run(monkeypatch, tmp_path)
    assert r.go("--send", typed=typed) == 1 and "Not confirmed. Nothing was sent." in r.text and not r.p.seen
    assert r.go("--send", "--confirm") == 1 and r.go("--send", "--confirm", "ASKCLAUDE") == 1 and not r.p.seen


# ====================================================================== the one question
def test_send_asks_exactly_one_question_about_the_invented_trade_and_reports_tokens_time_and_cost(monkeypatch, tmp_path):
    r = Run(monkeypatch, tmp_path, lambda req: message(json.dumps(answer()), tin=2100, tout=640))
    assert r.go("--send", typed="ASK CLAUDE") == 0
    (req,) = r.p.seen
    body = req["body"]
    asked = json.loads(body["messages"][0]["content"])
    assert req["url"] == "https://api.anthropic.com/v1/messages" and body["model"] == "claude-opus-5-6" and body["max_tokens"] == 3000
    assert body["output_config"] == dict(effort="medium", format=dict(type="json_schema", schema=ca.SCHEMA)) and "tools" not in body
    assert asked["trigger"] == "EXAMPLE-1:T1" and "INVENTED EXAMPLE" in asked["notes"][0] and asked["rules"]["python_acts_on_accepted_decisions"] is False
    assert len(asked["recent_candles"]) == 12 and asked["trade"]["coin"] == "BTC"
    assert "Tokens: 2,100 in, 640 out (answer limit 3,000; 21% used)" in r.text and "Cost: about 0.0212 USD" in r.text and "about 47 such questions" in r.text
    assert "ANSWERED by claude-opus-5-6" in r.text and "The bot's checks ACCEPT it: HOLD." in r.text
    assert "Nothing was traded, nothing was recorded, and no setting was changed" in r.text and TOKEN not in r.text


def test_the_settings_file_keeps_its_mode_and_nothing_is_written(monkeypatch, tmp_path):
    r = Run(monkeypatch, tmp_path)
    before = (ROOT / "config" / "v2.toml").read_bytes()
    assert r.go(*GO) == 0
    (cfg,) = r.built
    assert cfg.mode == "real" and cfg.execute is False and not cfg.acts                             # the copy in memory: real, and never acting
    assert (ROOT / "config" / "v2.toml").read_bytes() == before and b'mode = "off"' in before and not (tmp_path / "state").exists()


def test_a_stop_update_goes_through_the_bots_own_checks(monkeypatch, tmp_path):
    good = Run(monkeypatch, tmp_path, answer(decision="UPDATE_STOP_LOSS", stop_price=45100.0))
    assert good.go(*GO) == 0 and "ACCEPT it: UPDATE_STOP_LOSS at 45100" in good.text
    for price, code in ((44000.0, "stop_not_better"), (45100.05, "off_grid"), (45900.0, "stop_too_close"), (44900.0, "below_breakeven")):
        bad = Run(monkeypatch, tmp_path, answer(decision="UPDATE_STOP_LOSS", stop_price=price))
        assert bad.go(*GO) == 1 and f"REJECT it ({code})" in bad.text and "the stop-loss would stay as it is" in bad.text


def test_an_answer_for_another_trigger_or_with_an_extra_field_is_rejected(monkeypatch, tmp_path):
    for a in (answer(trigger="E-9:T9"), dict(answer(), order="BUY 1 BTC"), "I think you should hold."):
        r = Run(monkeypatch, tmp_path, a)
        assert r.go(*GO) == 1 and "REJECT it" in r.text


# ====================================================================== failures
@pytest.mark.parametrize("item,kind,hint", [
    (error(401, "authentication_error"), "auth", "did not accept the credential"),
    (error(400, "invalid_request_error", "output_config: unknown"), "bad_request", "structured_output = false"),
    (error(429, "rate_limit_error"), "rate_limit", "Nothing was charged"),
    (error(529, "overloaded_error"), "server", "a problem of its own")])
def test_a_failure_is_named_with_what_to_do_and_no_credential_in_the_text(monkeypatch, tmp_path, item, kind, hint):
    r = Run(monkeypatch, tmp_path, item)
    assert r.go(*GO) == 1 and f"FAILED ({kind})" in r.text and hint in r.text and TOKEN not in r.text and len(r.p.seen) == 1     # one try, no retry


def test_a_cut_off_answer_and_a_refusal_are_reported_as_paid(monkeypatch, tmp_path):
    cut = Run(monkeypatch, tmp_path, lambda req: message('{"trigger": "EXA', stop_reason="max_tokens", tin=2000, tout=3000))
    assert cut.go(*GO) == 1 and "FAILED (truncated)" in cut.text and "Charged: 2,000 tokens in, 3,000 out, about 0.0680 USD" in cut.text
    no = Run(monkeypatch, tmp_path, lambda req: message("", stop_reason="refusal", tin=2000, tout=40))
    assert no.go(*GO) == 1 and "The model declined to answer" in no.text and "Cost: about 0.0088 USD" in no.text


def test_no_answer_in_time_is_said_plainly(monkeypatch, tmp_path):
    import httpx2

    r = Run(monkeypatch, tmp_path, httpx2.ReadTimeout("slow"))
    assert r.go(*GO) == 1 and "NO ANSWER" in r.text and "45 seconds" in r.text


# ====================================================================== what the script can reach
def test_the_script_has_no_way_to_trade_to_write_a_file_or_to_read_the_credential_itself():
    t = SCRIPT.read_text(encoding="utf-8")
    mods = {(n.module or "") + "." + a.name for n in ast.walk(ast.parse(t)) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert mods == {"decimal.Decimal", "pathlib.Path", "src.live.claude_advisor", "src.live.decisions", "src.live.settings.LiveSettings"}
    code = t.split('"""', 2)[2]                                                                    # everything after the opening description
    for word in ("executor", "OrderClient", "DemoClient", "fapi", "replace_stop", "close_by", "write_text", "open(", "mkdir", "environ", "getenv",
                 "dotenv", ".jsonl", "SafetyGuard", "ARMED", "subprocess"):
        assert word not in code, word
    assert "return ca.build(s, cfg)" in code and "dataclasses.replace(s.ai, mode=ca.NAME, execute=False)" in code and "ai_credentials" not in t
    assert t.count("advisor.ask(") == 1 and t.count(".ask(request)") == 1                           # one question, in one place
    assert 'if "--send" not in argv:' in t and t.index('if "--send" not in argv:') < t.index("advisor = advisor_for(s, cfg)") < t.index("advisor.ask(request)")
    assert t.index("typed.strip() != PHRASE") < t.index("advisor.ask(request)")


def test_the_worst_case_cost_needs_no_credential_and_equals_the_advisors_own_estimate(monkeypatch, tmp_path):
    r = Run(monkeypatch, tmp_path)
    cfg = AIConfig(mode="real")
    req = r.m.example(cfg)
    assert ca.worst_case(cfg, req) == real_advisor(Provider(), cfg).estimate(req) and 0.06 < ca.worst_case(cfg, req) < 0.08
    assert ca.worst_case(AIConfig(mode="off", max_output_tokens=1000), req) < ca.worst_case(cfg, req)
