"""Phase 6: how narrow the door is between the advisor and Binance. These read the source files; nothing runs and nothing is sent."""
import ast
import json
import subprocess

import pytest

from src.live import claude_advisor as ca
from src.live.settings import SECRET_NAMES, LiveSettings
from tests.test_p3_isolation import SRC

ROOT = SRC.parents[1]


def imports(path):
    mods = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods |= {(n.module or "") + "." + a.name for a in n.names} | {n.module or ""}
    return mods


def text_of(name):
    return (SRC / name).read_text(encoding="utf-8")


def test_the_real_advisor_knows_nothing_of_binance_orders_files_or_the_bots_state():
    mods = imports(SRC / "claude_advisor.py")
    assert mods == {"__future__", "__future__.annotations", "json", "time", "settings", "settings.AIConfig", "settings.drop_ambient_ai_env", "settings.redact",
                    "anthropic", "claude_code_advisor", "claude_code_advisor.build"}        # the last two: the hand-over for a subscription
    t = text_of("claude_advisor.py")
    for word in ("fapi", "OrderClient", "DemoClient", "replace_stop", "close_by_decision", "open(", "Path(", "os.environ", "getenv",
                 "subprocess", "tools=", "tool_choice", "BINANCE_"):
        assert word not in t, word


def test_the_request_to_the_advisor_has_no_tools_and_one_fixed_shape():
    assert set(ca.SCHEMA["properties"]) == {"trigger", "decision", "reason"} and ca.SCHEMA["additionalProperties"] is False
    assert ca.SCHEMA["properties"]["decision"]["enum"] == ["HOLD", "EXIT"] and sorted(ca.SCHEMA["required"]) == sorted(ca.SCHEMA["properties"])
    tree = ast.parse(text_of("claude_advisor.py"))
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "create"]
    assert len(calls) == 1                                           # one place sends a question, and it sends exactly these arguments
    assert {k.arg for k in calls[0].keywords} == {"model", "max_tokens", "system", "messages", "output_config"}


def test_the_advisor_is_given_no_secret_and_the_credential_is_read_in_one_place_only():
    assert {"V2_ANTHROPIC_AUTH_TOKEN", "V2_ANTHROPIC_API_KEY"} <= set(SECRET_NAMES)
    users = sorted(f.name for f in list(SRC.glob("*.py")) + list((ROOT / "scripts").glob("*.py")) if "ai_credentials(" in f.read_text(encoding="utf-8"))
    assert users == ["claude_advisor.py", "settings.py"]
    readers = sorted(f.name for f in list(SRC.glob("*.py")) + list((ROOT / "scripts").glob("*.py"))
                     if any(w in f.read_text(encoding="utf-8") for w in ("environ", "getenv", "dotenv"))
                     and any(w in f.read_text(encoding="utf-8") for w in ("AI_TOKEN_NAME", "AI_KEY_NAME")))
    assert readers == ["settings.py"]                                # the environment is read for it in the settings, nowhere else
    for f in list(SRC.glob("*.py")) + list((ROOT / "scripts").glob("*.py")):
        t = f.read_text(encoding="utf-8")
        assert ".credentials.json" not in t and ".claude/" not in t and "claude -p" not in t, f.name      # nobody's saved terminal login is ever read
        if f.name not in ("settings.py", "claude_code_advisor.py", "ai_connection_test.py"):       # the subscription token: named in these, and only
            assert "CLAUDE_CODE_OAUTH" not in t, f.name                                               # claude_code_advisor.py hands it to the program
    users = sorted(f.name for f in list(SRC.glob("*.py")) + list((ROOT / "scripts").glob("*.py")) if "claude_code_token(" in f.read_text(encoding="utf-8"))
    assert users == ["claude_code_advisor.py", "settings.py"]
    assert "TOKEN_VARIABLE" not in text_of("settings.py") and "CLAUDE_CODE_OAUTH" not in text_of("claude_advisor.py")
    s = LiveSettings()
    assert "token" not in json.dumps(s.public_view()).lower().replace("tokens", "") or "_ai_token" not in json.dumps(s.public_view())


def test_the_actor_and_the_hold_policy_send_nothing_themselves():
    for name, allowed in (("ai_actions.py", {"decisions", "settings", "tracking", "triggers"}), ("extension.py", {"decisions", "settings", "tracking", "triggers"})):
        mods = {m.split(".")[0] for m in imports(SRC / name)} - {"__future__", "logging", "threading", "time", "decimal", "pathlib", "pandas", ""}
        assert mods <= allowed, (name, mods)
        t = text_of(name)
        for word in ("OrderClient", "httpx", "anthropic", "_signed(", "POST", "DELETE", ".place_", ".cancel_"):
            assert word not in t, (name, word)
    a = text_of("ai_actions.py")
    assert a.count("self.ex.set_target(") == 1 and a.count("self.ex.levels(") == 1                                   # the take-profit: no order
    assert a.count("self.ex.replace_stop(") == 2 and a.count("self.ex.book.close_by_decision(") == 1          # the two existing doors, once each
    assert a.count(".public(") == 1 and 'TIME_PATH = "/fapi/v1/time"' in a          # its only read: Binance's clock
    e = text_of("extension.py")
    assert "replace_stop" not in e and "close_by_decision" not in e and "self.ex" not in e                      # it only answers "may it stay?"


def test_the_actor_writes_that_it_is_about_to_act_before_it_acts():
    t = text_of("ai_actions.py")
    one = t[t.index("    def _one("):t.index("    def _check(")]
    assert one.index('kind="action_start"') < one.index("self.ex.replace_stop(") and one.index('kind="action_start"') < one.index("close_by_decision(")
    assert one.index("self._check(") < one.index('kind="action_start"')                    # every check comes before the first word of acting


def test_no_production_trading_address_and_no_new_order_path_came_with_phase_6():
    for name in ("claude_advisor.py", "ai_actions.py", "extension.py"):
        t = text_of(name)
        assert "https://fapi.binance.com" not in t and "api.binance.com" not in t and "/fapi/v1/order" not in t and "algoOrder" not in t, name
    assert ca.DEFAULT_URL == "https://api.anthropic.com"


def test_the_book_asks_the_hold_policy_only_at_the_holding_limit_and_falls_back_to_closing():
    t = text_of("book.py")
    body = t[t.index("    def _time_exit("):]
    body = body[:body.index("\n    def ", 10)]
    assert "hold_policy" in body and '"time"' in body and "except Exception" in body       # a broken policy = closed at the limit, as before
    assert t.count("self.hold_policy") <= 4 and t.count("_time_exit(") == 2


def test_strategies_entry_rules_indicators_and_the_engine_are_untouched_by_this_work():
    """git: nothing under src/strategies, src/engine.py, src/indicators.py or the signal code differs from the last commit."""
    try:
        out = subprocess.run(["git", "status", "--porcelain", "--", "src/strategies", "src/engine.py", "src/indicators.py", "src/live/signals.py",
                              "src/live/feed.py", "src/live/orders.py", "src/live/executor.py", "src/live/safety.py"],
                             cwd=ROOT, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        pytest.skip("git is not available here")
    if out.returncode != 0:
        pytest.skip("not a git checkout")
    assert out.stdout.strip() == "", out.stdout
