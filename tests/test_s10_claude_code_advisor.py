"""The advisor that asks through the Claude Code program (a Claude subscription). Tested WITHOUT Claude.

The program is replaced by a fake here, so these tests prove what the bot would start, with which environment, and how it reads each
kind of result. They do NOT prove that the real program gives an answer: that is the one-question test with the owner's own token."""
import ast
import dataclasses
import json
import subprocess
from pathlib import Path

import pytest

from src.live import claude_advisor as ca
from src.live import claude_code_advisor as cc
from src.live import settings as st
from src.live.settings import AIConfig

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "sk-ant-oat01-TEST-not-a-real-subscription-token-0123456789"
REQUEST = dict(trigger="T-1:M1", sent_at="2026-12-30T10:00:00+00:00", reasons=[], picture={}, estimate={}, rules={}, hold=None, history=[])
CFG = AIConfig(mode="real", provider="claude_code")


def printed(**kw):
    """What the program prints for one question (the fields this bot reads)."""
    base = dict(type="result", subtype="success", is_error=False, stop_reason="end_turn", num_turns=1, duration_ms=2100,
                result="", structured_output=dict(trigger="T-1:M1", decision="HOLD", stop_price=None, reason="Momentum is intact."),
                usage=dict(input_tokens=1500, cache_creation_input_tokens=200, cache_read_input_tokens=300, output_tokens=400),
                total_cost_usd=0.0183, modelUsage={"claude-opus-5-6": dict(outputTokens=400), "claude-haiku-5-5": dict(outputTokens=12)})
    base.update(kw)
    return json.dumps(base)


class Program:
    """Stands in for subprocess.run: remembers how it was started and answers with the next scripted item."""

    def __init__(self, *script):
        self.script, self.calls = list(script), []

    def __call__(self, cmd, **kw):
        self.calls.append(dict(cmd=list(cmd), **kw))
        item = self.script.pop(0) if self.script else printed()
        if isinstance(item, BaseException):
            raise item
        out, code, err = (item if isinstance(item, tuple) else (item, 0, ""))
        return subprocess.CompletedProcess(cmd, code, stdout=out, stderr=err)


def advisor(tmp_path, *script, cfg=CFG, token=TOKEN):
    p = Program(*script)
    a = cc.ClaudeCodeAdvisor(cfg, token=token, program="/opt/claude", run=p, home=str(tmp_path / "home"))
    return a, p


def test_one_question_starts_the_program_once_with_no_tools_and_the_fixed_answer_format(tmp_path):
    a, p = advisor(tmp_path)
    out = a.ask(REQUEST)
    assert len(p.calls) == 1
    cmd = p.calls[0]["cmd"]
    assert cmd[0] == "/opt/claude" and cmd[1] == "-p"
    assert cmd[cmd.index("--tools") + 1] == ""                                  # no tool at all: it can only answer
    assert cmd[cmd.index("--setting-sources") + 1] == "" and "--strict-mcp-config" in cmd and "--no-session-persistence" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk" and "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--system-prompt") + 1] == ca.SYSTEM and json.loads(cmd[cmd.index("--json-schema") + 1]) == ca.SCHEMA
    assert cmd[cmd.index("--model") + 1] == "claude-opus-5-6" and cmd[cmd.index("--effort") + 1] == "medium"
    for word in ("--dangerously-skip-permissions", "--allow-dangerously-skip-permissions", "--add-dir", "--mcp-config", "--continue", "--resume", "bypassPermissions"):
        assert word not in cmd
    assert p.calls[0]["input"] == ca.question(REQUEST) and p.calls[0]["timeout"] == CFG.timeout_seconds
    assert json.loads(out["text"])["decision"] == "HOLD" and out["status"] == "ok"


def test_the_program_sees_the_token_and_ordinary_variables_and_nothing_of_the_bot(tmp_path, monkeypatch):
    for name, value in (("V2_BINANCE_DEMO_API_KEY", "AK_secret_value_123"), ("V2_BINANCE_DEMO_API_SECRET", "SK_secret_value_456"),
                        ("V2_ANTHROPIC_API_KEY", "sk-ant-api-zzz"), ("V2_DASHBOARD_PASSWORD", "dash-pw-123"), ("ANTHROPIC_API_KEY", "other-program"),
                        ("V2_CLAUDE_CODE_OAUTH_TOKEN", TOKEN), ("PATH", "/usr/bin")):
        monkeypatch.setenv(name, value)
    a, p = advisor(tmp_path)
    a.ask(REQUEST)
    env = p.calls[0]["env"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TOKEN and env["PATH"] == "/usr/bin"
    assert not [k for k in env if k.startswith("V2_") or "BINANCE" in k or k.startswith("ANTHROPIC")]
    assert not {"AK_secret_value_123", "SK_secret_value_456", "sk-ant-api-zzz", "dash-pw-123", "other-program"} & set(env.values())
    home = str(tmp_path / "home")
    assert env["HOME"] == env["USERPROFILE"] == home and env["CLAUDE_CONFIG_DIR"].startswith(home)      # nobody's settings, login or history
    assert env["DISABLE_AUTOUPDATER"] == "1" and env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == str(CFG.max_output_tokens)
    work = Path(p.calls[0]["cwd"])
    assert work.is_dir() and not list(work.iterdir()) and ROOT not in work.parents and work != ROOT                # an empty folder of its own


def test_tokens_time_and_the_cost_the_program_reports_are_recorded(tmp_path):
    ticks = iter([100.0, 103.25])
    p = Program()
    a = cc.ClaudeCodeAdvisor(CFG, token=TOKEN, program="/opt/claude", run=p, home=str(tmp_path / "h"), timer=lambda: next(ticks))
    out = a.ask(REQUEST)
    assert (out["tokens_in"], out["tokens_out"], out["cost"], out["latency"]) == (2000, 400, 0.0183, 3.25)
    assert out["model"] == "claude-opus-5-6" and out["stop_reason"] == "end_turn"         # the model that wrote the answer, not a helper


def test_without_a_reported_cost_the_cost_comes_from_the_prices_in_the_settings(tmp_path):
    a, _ = advisor(tmp_path, printed(total_cost_usd=0))
    out = a.ask(REQUEST)
    assert out["cost"] == round((2000 * 4.0 + 400 * 20.0) / 1_000_000, 6)


def test_the_reservation_before_a_question_is_the_same_worst_case_as_for_the_other_door(tmp_path):
    a, p = advisor(tmp_path)
    assert a.estimate(REQUEST) == ca.worst_case(CFG, REQUEST) and not p.calls              # worked out without asking anything


def test_plain_text_is_passed_on_when_the_program_gives_no_structured_answer(tmp_path):
    a, _ = advisor(tmp_path, printed(structured_output=None, result='{"trigger":"T-1:M1","decision":"EXIT","stop_price":null,"reason":"Turned."}'))
    assert json.loads(a.ask(REQUEST)["text"])["decision"] == "EXIT"
    no_format, p = advisor(tmp_path, cfg=AIConfig(mode="real", provider="claude_code", structured_output=False))
    no_format.ask(REQUEST)
    assert "--json-schema" not in p.calls[0]["cmd"]


@pytest.mark.parametrize("fields,kind", [
    (dict(api_error_status=401, api_error_type="authentication_error", result="Failed to authenticate. API Error: 401 OAuth access token is invalid."), "auth"),
    (dict(api_error_status=403, api_error_type="permission_error", result="not allowed"), "auth"),
    (dict(api_error_status=429, api_error_type="rate_limit_error", result="slow down"), "rate_limit"),
    (dict(result="Claude usage limit reached. Your limit will reset at 5pm."), "rate_limit"),
    (dict(api_error_status=529, api_error_type="overloaded_error", result="Overloaded"), "server"),
    (dict(api_error_status=400, api_error_type="invalid_request_error", result="model: not available"), "bad_request"),
    (dict(result="Connection error."), "network"),
    (dict(result="something else"), "provider"),
])
def test_a_failure_the_program_reports_is_named_and_was_not_used(tmp_path, fields, kind):
    zero = dict(input_tokens=0, cache_creation_input_tokens=0, cache_read_input_tokens=0, output_tokens=0)
    a, p = advisor(tmp_path, (printed(is_error=True, structured_output=None, usage=zero, total_cost_usd=0, modelUsage={}, **fields), 1, ""))
    with pytest.raises(ca.AdvisorFailure) as e:
        a.ask(REQUEST)
    assert e.value.kind == kind and not hasattr(e.value, "paid") and len(p.calls) == 1          # one try; the retry belongs to advisor.py
    assert TOKEN not in str(e.value)


def test_a_failure_after_the_model_was_reached_counts_as_used(tmp_path):
    a, _ = advisor(tmp_path, (printed(is_error=True, structured_output=None, api_error_status=529, api_error_type="overloaded_error", result="Overloaded"), 1, ""))
    with pytest.raises(ca.AdvisorFailure) as e:
        a.ask(REQUEST)
    assert e.value.kind == "server" and e.value.paid["tokens_in"] == 2000 and e.value.paid["cost"] == 0.0183


def test_a_cut_off_answer_an_empty_answer_and_a_refusal(tmp_path):
    a, _ = advisor(tmp_path, printed(stop_reason="max_tokens"), printed(structured_output=None, result="  "), printed(stop_reason="refusal"))
    with pytest.raises(ca.AdvisorFailure) as cut:
        a.ask(REQUEST)
    with pytest.raises(ca.AdvisorFailure) as empty:
        a.ask(REQUEST)
    assert (cut.value.kind, empty.value.kind) == ("truncated", "empty") and cut.value.paid["tokens_out"] == 400
    refused = a.ask(REQUEST)
    assert refused["status"] == "refusal" and refused["text"] == ""


def test_no_answer_in_time_is_a_timeout_and_a_program_that_cannot_start_or_prints_nonsense_is_a_failure(tmp_path):
    a, _ = advisor(tmp_path, subprocess.TimeoutExpired("claude", 45), FileNotFoundError("claude"), ("not json at all", 3, f"crash with {TOKEN} in it"),
                   (json.dumps(dict(type="other")), 0, ""))
    with pytest.raises(TimeoutError):
        a.ask(REQUEST)
    for _ in range(3):
        with pytest.raises(ca.AdvisorFailure) as e:
            a.ask(REQUEST)
        assert e.value.kind == "provider" and TOKEN not in str(e.value)


def test_it_is_only_built_in_real_mode_for_this_provider_with_a_token_and_an_installed_program(tmp_path, monkeypatch):
    for bad in (dict(cfg=AIConfig(mode="mock", provider="claude_code")), dict(cfg=AIConfig(mode="real")), dict(token="")):
        with pytest.raises(ValueError):
            advisor(tmp_path, **bad)
    monkeypatch.setattr(cc.shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="not installed"):
        cc.ClaudeCodeAdvisor(CFG, token=TOKEN, home=str(tmp_path / "x"))
    with pytest.raises(ValueError):
        ca.RealAdvisor(CFG, auth_token=TOKEN)                                            # the API door refuses this provider


def test_the_settings_choose_the_door_and_say_what_is_missing_by_name_only(monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for n in list(st.SECRET_NAMES) + ["V2_AI_PROVIDER"]:
        monkeypatch.delenv(n, raising=False)
    assert st.LiveSettings.from_env().ai.provider == "anthropic"                         # nothing changes unless someone chooses
    monkeypatch.setenv("V2_AI_PROVIDER", "claude_code")
    s = st.LiveSettings.from_env()
    assert s.ai.provider == "claude_code" and s.ai.mode == "off"                         # the door, not the switch: the AI stays off
    assert "V2_CLAUDE_CODE_OAUTH_TOKEN is not set" in s.ai_problem()
    monkeypatch.setenv("V2_ANTHROPIC_API_KEY", "sk-ant-api-zzz")                          # an API credential does not open this door
    assert "V2_CLAUDE_CODE_OAUTH_TOKEN is not set" in st.LiveSettings.from_env().ai_problem()
    monkeypatch.setenv("V2_CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    s = st.LiveSettings.from_env()
    assert s.ai_problem() == "" and s.claude_code_token() == TOKEN
    assert TOKEN not in repr(s) and TOKEN not in json.dumps(s.public_view()) and "V2_CLAUDE_CODE_OAUTH_TOKEN" in st.SECRET_NAMES
    monkeypatch.setenv("V2_AI_PROVIDER", "somebody-else")
    with pytest.raises(ValueError):
        st.LiveSettings.from_env()


def test_the_one_builder_hands_over_to_the_program_and_never_sends_the_subscription_token_itself(monkeypatch, tmp_path):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for n in st.SECRET_NAMES:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("V2_AI_PROVIDER", "claude_code")
    monkeypatch.setenv("V2_CLAUDE_CODE_OAUTH_TOKEN", TOKEN)
    monkeypatch.setattr(cc.shutil, "which", lambda name: "/opt/claude")
    monkeypatch.setattr(cc.tempfile, "mkdtemp", lambda **k: str(tmp_path / "made"))
    s = st.LiveSettings.from_env()
    import dataclasses
    built = ca.build(s, dataclasses.replace(s.ai, mode="real"))
    assert isinstance(built, cc.ClaudeCodeAdvisor) and built.credential == "Claude subscription token" and built.ignored == []
    assert TOKEN not in built.address and TOKEN not in repr(vars(built).get("cfg"))
    assert s.ai_credentials() == dict(auth_token=None, api_key=None, base_url=None)       # nothing for the API door to send


def test_the_file_can_start_one_program_and_knows_nothing_of_binance_or_the_records():
    t = (ROOT / "src" / "live" / "claude_code_advisor.py").read_text(encoding="utf-8")
    tree = ast.parse(t)
    mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | \
           {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert mods == {"__future__", "json", "os", "shutil", "subprocess", "tempfile", "time", "claude_advisor", "settings"}
    for word in ("fapi", "OrderClient", "DemoClient", "replace_stop", "close_by_decision", "BINANCE", "anthropic.", "httpx", "requests",
                 "state_dir", "shell=True", "dangerously", "bypassPermissions", "--add-dir", "--mcp-config", "open("):
        assert word not in t, word
    starts = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "_run"]
    assert len(starts) == 1 and t.count("subprocess.run") == 1                         # one place starts the program (the default of `run`)
    assert not [name for name in cc.PASS_ON if name.startswith("V2_") or "BINANCE" in name or "ANTHROPIC" in name or "TOKEN" in name or "KEY" in name]
    assert cc.FLAGS[cc.FLAGS.index("--tools") + 1] == ""


def test_the_server_image_carries_a_fixed_version_of_the_program_that_does_not_update_itself():
    d = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "ARG CLAUDE_CODE_VERSION=" in d and 'bash -s "${CLAUDE_CODE_VERSION}"' in d and "DISABLE_AUTOUPDATER=1" in d
    assert "COPY --from=claude-code" in d and d.index("USER bot") < d.index("install.sh")          # installed as the ordinary user, not root
    compose = (ROOT / "docker-compose.coolify.yml").read_text(encoding="utf-8")
    assert "V2_CLAUDE_CODE_OAUTH_TOKEN: ${V2_CLAUDE_CODE_OAUTH_TOKEN:-}" in compose and "V2_AI_PROVIDER: ${V2_AI_PROVIDER:-}" in compose


# ---------------------------------------------------------------------- the one-question test script, through this door
class Script:
    def __init__(self, monkeypatch, tmp_path, *answers, token=TOKEN):
        from tests.test_v2_database_isolation import script

        for n in list(st.SECRET_NAMES) + ["V2_ANTHROPIC_BASE_URL"]:
            monkeypatch.delenv(n, raising=False)
        monkeypatch.setenv("V2_AI_PROVIDER", "claude_code")
        if token:
            monkeypatch.setenv("V2_CLAUDE_CODE_OAUTH_TOKEN", token)
        monkeypatch.setenv("V2_STATE_DIR", str(tmp_path / "state"))
        self.m, self.p, self.out = script("ai_connection_test", monkeypatch), Program(*answers), []

        def fake(s, cfg):                                   # ca.build, with the fake program in place of the real one
            if s.ai_problem():
                raise ValueError(s.ai_problem())
            return cc.ClaudeCodeAdvisor(cfg, token=s.claude_code_token(), program="/opt/claude", run=self.p, home=str(tmp_path / "home"))

        monkeypatch.setattr(self.m, "advisor_for", fake)

    def go(self, *argv):
        code = self.m.main(list(argv), ask=lambda prompt: "", say=self.out.append)
        self.text = "\n".join(self.out)
        return code


EXAMPLE = dict(trigger="EXAMPLE-1:T1", decision="HOLD", stop_price=None, reason="Trend and momentum are intact; the stop is far enough.")


def test_the_test_script_without_send_starts_nothing_and_names_this_door(monkeypatch, tmp_path):
    r = Script(monkeypatch, tmp_path)
    assert r.go() == 0 and not r.p.calls
    assert "Through: the Claude Code program, with a Claude subscription token   token: set" in r.text and "NOTHING WAS SENT" in r.text
    assert "A subscription is not billed per question" in r.text and TOKEN not in r.text
    none = Script(monkeypatch, tmp_path, token="")
    assert none.go("--send", "--confirm", "ASK CLAUDE") == 2 and not none.p.calls and "V2_CLAUDE_CODE_OAUTH_TOKEN is not set" in none.text


def test_the_test_script_asks_one_question_through_the_program_and_checks_the_answer(monkeypatch, tmp_path):
    r = Script(monkeypatch, tmp_path, printed(structured_output=EXAMPLE))
    assert r.go("--send", "--confirm", "ASK CLAUDE") == 0 and len(r.p.calls) == 1
    asked = json.loads(r.p.calls[0]["input"])
    assert asked["trigger"] == "EXAMPLE-1:T1" and "INVENTED EXAMPLE" in asked["notes"][0]
    assert "ANSWERED by claude-opus-5-6" in r.text and "Tokens: 2,000 in, 400 out" in r.text and "The bot's checks ACCEPT it: HOLD" in r.text
    assert "Nothing was traded, nothing was recorded, and no setting was changed" in r.text and TOKEN not in r.text


def test_the_test_script_says_what_to_do_when_the_subscription_token_is_refused_or_its_limit_is_reached(monkeypatch, tmp_path):
    zero = dict(input_tokens=0, output_tokens=0)
    refused = Script(monkeypatch, tmp_path, (printed(is_error=True, structured_output=None, usage=zero, total_cost_usd=0, api_error_status=401,
                                                      api_error_type="authentication_error", result="OAuth access token is invalid."), 1, ""))
    assert refused.go("--send", "--confirm", "ASK CLAUDE") == 1 and "FAILED (auth)" in refused.text and "claude setup-token" in refused.text
    limit = Script(monkeypatch, tmp_path, (printed(is_error=True, structured_output=None, usage=zero, total_cost_usd=0, result="Claude usage limit reached."), 1, ""))
    assert limit.go("--send", "--confirm", "ASK CLAUDE") == 1 and "FAILED (rate_limit)" in limit.text and "usage limit or rate limit of the Claude subscription" in limit.text
    assert TOKEN not in refused.text + limit.text


# ---------------------------------------------------------------------- switching the advisor on for a server
def test_switching_the_advisor_on_never_switches_acting_on_with_it(monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for n in list(st.SECRET_NAMES) + ["V2_AI_PROVIDER", "V2_AI_MODE", "V2_AI_EXECUTE", "V2_HOLD_EXTENSION"]:
        monkeypatch.delenv(n, raising=False)
    assert st.LiveSettings.from_env().ai.mode == "off"                                   # the file's word when nobody says otherwise
    monkeypatch.setenv("V2_AI_MODE", "real")
    for name in ("V2_EXECUTE", "V2_AI_ACTS", "V2_AI_EXECUTION", "V2_HOLD_EXTENSION_ENABLED", "V2_EXTENSION_ENABLED"):
        monkeypatch.setenv(name, "true")
    s = st.LiveSettings.from_env()
    assert s.ai.mode == "real" and s.ai.execute is False and s.ai.acts is False and s.hold.extension_enabled is False
    monkeypatch.setenv("V2_AI_MODE", " OFF ")
    assert st.LiveSettings.from_env().ai.mode == "off"
    monkeypatch.setenv("V2_AI_MODE", "live")
    with pytest.raises(ValueError):
        st.LiveSettings.from_env()
    text = (ROOT / "src" / "live" / "settings.py").read_text(encoding="utf-8")
    body = text[text.index("    def from_env("):]
    assert body.count('e("AI_') == 3 and 'e("AI_PROVIDER")' in body and 'e("AI_MODE")' in body and 'e("AI_EXECUTE")' in body   # these three, no other
    assert body.count('e("HOLD_') == 1 and 'e("HOLD_EXTENSION")' in body                 # one word about staying longer, and only on or off:
    assert not [w for w in ("MIN_PROFIT", "PERIOD", "ABSOLUTE", "MAX_HOURS") if w in body]                # its conditions are the file's alone
    compose = (ROOT / "docker-compose.coolify.yml").read_text(encoding="utf-8")
    assert "V2_AI_MODE: ${V2_AI_MODE:-}" in compose and "V2_AI_EXECUTE: ${V2_AI_EXECUTE:-}" in compose and "V2_HOLD_EXTENSION: ${V2_HOLD_EXTENSION:-}" in compose


def test_acting_is_its_own_switch_and_needs_the_exact_word(monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for n in list(st.SECRET_NAMES) + ["V2_AI_PROVIDER", "V2_AI_MODE", "V2_AI_EXECUTE", "V2_HOLD_EXTENSION"]:
        monkeypatch.delenv(n, raising=False)
    monkeypatch.setenv("V2_AI_EXECUTE", "true")
    s = st.LiveSettings.from_env()
    assert s.ai.execute is True and s.ai.mode == "off" and s.ai.acts is False            # acting without an advisor is nothing
    monkeypatch.setenv("V2_AI_MODE", "mock")
    assert st.LiveSettings.from_env().ai.acts is False                                   # the mock's test rules are never carried out
    monkeypatch.setenv("V2_AI_MODE", "real")
    s = st.LiveSettings.from_env()
    assert s.ai.acts is True and s.hold.extension_enabled is False                       # stop and exit, yes; longer than 24 hours, no
    monkeypatch.setenv("V2_AI_EXECUTE", " False ")
    assert st.LiveSettings.from_env().ai.acts is False
    for word in ("yes", "1", "on", "TRUE!", "demo"):
        monkeypatch.setenv("V2_AI_EXECUTE", word)
        with pytest.raises(ValueError, match="V2_AI_EXECUTE must be true or false"):
            st.LiveSettings.from_env()


def test_staying_past_24_hours_is_a_third_switch_of_its_own(monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for n in list(st.SECRET_NAMES) + ["V2_AI_PROVIDER", "V2_AI_MODE", "V2_AI_EXECUTE", "V2_HOLD_EXTENSION"]:
        monkeypatch.delenv(n, raising=False)
    file_says = st.LiveSettings.from_env().hold
    assert file_says.extension_enabled is False                                          # the file as shipped: closed at 24 hours
    monkeypatch.setenv("V2_HOLD_EXTENSION", "true")
    s = st.LiveSettings.from_env()
    assert s.hold.extension_enabled is True and s.ai.acts is False                       # alone it does nothing: the start script needs acting too
    assert dataclasses.replace(s.hold, extension_enabled=False) == file_says             # only on/off came from outside; every condition is the file's
    monkeypatch.setenv("V2_AI_MODE", "real")
    monkeypatch.setenv("V2_AI_EXECUTE", "true")
    s = st.LiveSettings.from_env()
    assert s.ai.acts is True and s.hold.extension_enabled is True
    run = (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert "if s.ai.acts and s.hold.extension_enabled:" in run                           # ... and only then is anything held longer
    monkeypatch.setenv("V2_HOLD_EXTENSION", "FALSE")
    assert st.LiveSettings.from_env().hold.extension_enabled is False
    for word in ("yes", "1", "on", "72"):
        monkeypatch.setenv("V2_HOLD_EXTENSION", word)
        with pytest.raises(ValueError, match="V2_HOLD_EXTENSION must be true or false"):
            st.LiveSettings.from_env()
