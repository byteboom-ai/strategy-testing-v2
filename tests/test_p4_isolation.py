"""Phase 4 is RECORDS ONLY: an accepted UPDATE_STOP_LOSS or EXIT is written down and never reaches the executor.

A real executor on the fake exchange, the trade manager and the mock layer in the monitor loop. Checked: no request is sent, the stop
on the exchange and in the records is unchanged, none of the executor's files change, and a broken layer stops nothing else.
"""
import ast
import json
from decimal import Decimal
from pathlib import Path

import pytest

from src.live import advisor as ad
from src.live import decisions as dc
from src.live import tracking as tk
from src.live.settings import AIConfig
from tests.test_live_orders import T0
from tests.test_p3_isolation import SRC, World
from tests.test_p4_decisions import Scripted

ROOT = SRC.parents[1]
H4 = 4 * 3600 + 60


def world(tmp_path, advisor=None, **ai):
    w = World(tmp_path)
    cfg = AIConfig(mode="mock", **ai)
    w.layer = ad.DecisionLayer(cfg, tmp_path / "state", advisor or ad.MockAdvisor(cfg), lambda coin: Decimal("0.1"), 4.0, exit_fee_rate=0.0005,
                               funding_state=lambda: dict(checked_until=w.now.timestamp() * 1000, error=None))
    w.manager.decider = w.layer
    w.ex.legs["1:BTC"]["fill_time"] = T0.isoformat()                     # the test rig stamps fills with the real clock; the trade was filled at T0
    w.cycle()
    return w


def decisions(tmp_path):
    p = tmp_path / "state" / tk.DECISION_FILE
    return [r for r in map(json.loads, p.read_text().splitlines()) if r["kind"] == "decision"] if p.exists() else []


def exchange_stops(w):
    return {c: (a["quantity"], a["triggerPrice"]) for c, a in w.fx.algos.items() if a["algoStatus"] == "NEW"}


def owned(w):
    """The executor's and the safety layer's files (the Phase 3/4 records are not theirs)."""
    mine = (tk.STATE_FILE, tk.BACKUP_FILE, tk.LOG_FILE, tk.DAMAGED_FILE, tk.DECISION_FILE, tk.DECISION_DAMAGED_FILE)
    return {k: v for k, v in w.files().items() if Path(k).name not in mine}


def test_accepted_stop_moves_are_only_written_down(tmp_path):
    w = world(tmp_path)                                                   # one BTC long at 45010 with its stop at 44260 on the exchange
    sent, files, stops, leg = w.writes(), owned(w), exchange_stops(w), json.dumps(w.ex.legs, sort_keys=True, default=str)
    for price in (45500.0, 45950.0, 46400.0):                             # +1%, +2%, +3%: the mock proposes a better stop each time
        w.cycle(price=price, seconds=16 * 60)
    rs = decisions(tmp_path)
    assert [(r["decision"], r["outcome"]) for r in rs] == [("UPDATE_STOP_LOSS", "accepted")] * 3
    assert [r["stop_price"] for r in rs] == [45073.1, 45460.1, 45910.2] and all(r["executed"] is False and "not done" in r["would_do"] for r in rs)
    assert all(r["stop_kept"] == 44260.0 for r in rs)                     # every answer was judged against the stop that is really there
    assert w.writes() == sent and exchange_stops(w) == stops and len(stops) == 1
    assert float(w.ex.legs["1:BTC"]["sl_price"]) == 44260 and w.ex.legs["1:BTC"]["state"] == "OPEN" and not w.ex.legs["1:BTC"].get("replacing")
    assert not w.ex.legs["1:BTC"].get("stop_moves") and not w.guard.halted()
    assert owned(w) == files or json.dumps(w.ex.legs, sort_keys=True, default=str) == leg


def test_an_accepted_exit_closes_nothing(tmp_path):
    w = world(tmp_path, Scripted(dict(decision="EXIT")))
    sent, stops, qty = w.writes(), exchange_stops(w), dict(w.fx.positions)
    w.cycle(price=45500.0, seconds=H4)                                    # older than 4 hours, +1%: the answer EXIT passes every check
    (r,) = decisions(tmp_path)
    assert (r["decision"], r["outcome"], r["executed"]) == ("EXIT", "accepted", False) and r["would_do"] == "would close the trade (recorded only, not done)"
    for _ in range(3):
        w.cycle(price=45500.0)
    assert w.writes() == sent and exchange_stops(w) == stops and w.fx.positions == qty
    assert w.ex.legs["1:BTC"]["state"] == "OPEN" and not w.ex.trades and not w.guard.halted()


@pytest.mark.parametrize("answer", ["garbage", dict(decision="UPDATE_STOP_LOSS", stop_price=40000.0), dict(decision="UPDATE_STOP_LOSS", stop_price=45499.9),
                                    dict(decision="UPDATE_STOP_LOSS", stop_price=45010.05), dict(decision="EXIT"), RuntimeError("down"), TimeoutError()])
def test_a_rejected_or_failed_answer_leaves_the_confirmed_stop_exactly_as_it_is(tmp_path, answer):
    w = world(tmp_path, Scripted(answer, answer))
    sent, stops = w.writes(), exchange_stops(w)
    w.cycle(price=45500.0)
    w.cycle(price=45500.0, seconds=16 * 60)
    rs = decisions(tmp_path)
    assert rs and all(r["outcome"] in ("rejected", "failed") and r["stop_kept"] == 44260.0 and r["executed"] is False for r in rs)
    assert w.writes() == sent and exchange_stops(w) == stops and float(w.ex.legs["1:BTC"]["sl_price"]) == 44260 and not w.guard.halted()
    assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"]


def test_a_broken_layer_stops_neither_the_loop_nor_a_stop_loss(tmp_path, monkeypatch):
    w = world(tmp_path)
    monkeypatch.setattr(ad.DecisionLayer, "evaluate", lambda *a, **k: 1 / 0)
    snap = w.cycle(price=45500.0)
    assert snap["error"] == "" and snap["manage"]["ai"]["error"] and not w.guard.halted()
    sent = w.writes()
    w.fx.trigger(w.ex.legs["1:BTC"]["ids"]["S"])                          # the real stop-loss fires on the exchange
    w.cycle(price=44000.0)
    assert "1:BTC" not in w.ex.legs and w.ex.trades[-1]["reason"] == "sl" and w.writes() == sent and not w.guard.halted()


def test_the_dashboard_data_says_mock_and_records_only(tmp_path):
    w = world(tmp_path)
    ai = w.cycle(price=45500.0)["manage"]["ai"]
    assert ai["mode"] == "mock" and ai["records_only"] is True and ai["real_ai_calls"] is False and ai["last_decision"]["decision"] == "UPDATE_STOP_LOSS"
    assert "recorded only" in ai["last_decision"]["would_do"]


# ====================================================================== the code itself has no way to act on a decision
def imports(path):
    mods = set()
    for n in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods |= {(n.module or "") + "." + a.name for a in n.names} | {n.module or ""}
    return mods


@pytest.mark.parametrize("name", ["advisor.py", "decisions.py"])
def test_the_new_modules_import_no_order_code_no_executor_and_no_network(name):
    bad = ("orders", "executor", "execution", "safety", "book", "demo", "venue", "monitor", "httpx", "requests", "urllib", "socket", "ccxt", "anthropic", "openai")
    mods = imports(SRC / name)
    assert not [m for m in mods if any(part in bad for part in m.split("."))], mods
    text = (SRC / name).read_text(encoding="utf-8")
    assert not any(w in text for w in ("replace_stop", "_exit_leg", ".legs", "client.", "api_key", "ANTHROPIC", "http://", "https://"))


def test_decisions_py_touches_no_file():
    assert imports(SRC / "decisions.py") <= {"__future__", "__future__.annotations", "json", "math", "decimal", "decimal.Decimal", "decimal.InvalidOperation"}


def test_no_order_safety_or_entry_code_knows_the_decision_layer():
    files = [SRC / n for n in ("executor.py", "orders.py", "execution.py", "safety.py", "book.py", "venue.py", "demo.py", "feed.py", "signals.py", "instance.py")]
    files += [ROOT / "scripts" / "emergency_stop.py", ROOT / "src" / "engine.py", ROOT / "src" / "indicators.py", *sorted((ROOT / "src" / "strategies").glob("*.py"))]
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert not any(w in text for w in ("advisor", "import decisions", "decisions as", "decisions.jsonl", "DecisionLayer", "would_do", "AIConfig")), f.name


def test_nothing_reads_the_decision_log_to_act_on_it():
    users = [f.name for f in sorted(SRC.glob("*.py")) + sorted((ROOT / "scripts").glob("*.py")) if "DECISION_FILE" in f.read_text(encoding="utf-8")
             or "decisions.jsonl" in f.read_text(encoding="utf-8")]
    # run_live only prints the file's name. ai_usage and its script only MEASURE the log (tokens, answer times, cost) for a person to read
    assert sorted(set(users) - {"run_live.py"}) == ["advisor.py", "ai_usage.py", "ai_usage_report.py", "tracking.py"]
    for f in (SRC / "ai_usage.py", ROOT / "scripts" / "ai_usage_report.py"):                        # and a reader that measures has no way to act
        text = f.read_text(encoding="utf-8")
        for word in ("executor", "ai_actions", "DemoClient", "replace_stop", "close_by", "request(", "advisor import", "import advisor", "DecisionLayer",
                     "would_do", "safety", "Book", "order"):
            assert word not in text, (f.name, word)


def test_the_stop_moving_code_is_called_from_one_place_only():
    callers = [f.name for f in sorted(SRC.glob("*.py")) if "replace_stop(" in f.read_text(encoding="utf-8")]
    assert callers == ["ai_actions.py", "executor.py"]                    # Phase 6: the actor, after its own checks. Nothing else, and not the advisor
    assert "replace_stop" not in (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")


def test_the_advisors_in_the_code_are_the_mock_and_real_claude_and_run_live_builds_exactly_the_one_asked_for():
    tree = ast.parse((SRC / "advisor.py").read_text(encoding="utf-8"))
    classes = [n.name for n in tree.body if isinstance(n, ast.ClassDef)]
    assert classes == ["MockAdvisor", "_Flight", "DecisionLayer"]                  # _Flight is one waiting question, not an advisor
    text = (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert text.count("MockAdvisor(") == 1 and "Advisor(" not in text.replace("MockAdvisor(", "") and text.count("advisor = build(s)") == 1
    real = ast.parse((SRC / "claude_advisor.py").read_text(encoding="utf-8"))
    assert [n.name for n in real.body if isinstance(n, ast.ClassDef)] == ["AdvisorFailure", "RealAdvisor", "_Paid"]


def test_the_three_words_are_all_there_is():
    assert dc.DECISIONS == ("HOLD", "UPDATE_STOP_LOSS", "EXIT") and dc.FIELDS == ("trigger", "decision", "stop_price", "reason")
