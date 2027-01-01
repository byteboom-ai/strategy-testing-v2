"""The AI usage report: a read-only measurement, made before any limit or the budget is raised. No network, no real Claude.

The first tests let the REAL advisor code path (advisor.py + claude_advisor.py, with a fake provider inside the test process) write the
decisions log, and check that the report reads back exactly what was recorded. The rest use hand-made records for the cases that are
awkward to stage (a used-up budget, lost answers, damaged lines).
"""
import importlib.util
import json
from pathlib import Path

import httpx2
import pandas as pd
import pytest

from src.live import ai_usage as au
from src.live import settings as st
from src.live.settings import AIConfig, HoldConfig
from tests.p3_helpers import T1
from tests.p6_helpers import ask, message, setup6
from tests.test_live_demo import settings
from tests.test_live_orders import arm

ROOT = Path(__file__).resolve().parents[1]
CFG = AIConfig.from_config(dict(st.load_config(ROOT / "config" / "v2.toml")["ai"], mode="real"))      # the shipped limits (15 USD a day, 45 s, ...)


def sized(tin, tout, stop_reason="end_turn"):
    """A provider answer (HOLD) that reports this many tokens."""
    def answer(request):
        trig = json.loads(json.loads(request.content)["messages"][0]["content"])["trigger"]
        text = json.dumps(dict(trigger=trig, decision="HOLD", stop_price=None, reason="test evidence"))
        return httpx2.Response(200, json=message(text, stop_reason=stop_reason, tin=tin, tout=tout))
    return answer


def rec(i, day="2026-12-01", trade="T1", mode="real", tin=1200, tout=300, latency=3.2, **kw):
    cost = round((tin * CFG.price_in_per_mtok + tout * CFG.price_out_per_mtok) / 1e6, 6)
    base = dict(id=f"x{i}:D1", kind="decision", trigger=f"x{i}", attempt=1, trade=trade, time=f"{day}T10:{i % 60:02d}:00+00:00", mode=mode,
                outcome="accepted", code="", tokens_in=tin, tokens_out=tout, cost=cost, charged=cost, reserved=0.07, model=CFG.model,
                latency=latency, status="ok")
    return dict(base, **kw)


def held_back(i, code, **kw):
    """A question that was never sent (budget used up, or too many questions about the trade)."""
    return dict(id=f"h{i}:D1", kind="decision", trigger=f"h{i}", attempt=1, trade=kw.pop("trade", "T1"), time=f"{kw.pop('day', '2026-12-01')}T11:00:00+00:00",
                mode="real", outcome="skipped", code=code, tokens_in=0, tokens_out=0, cost=0.0, charged=0.0, reserved=0.0, **kw)


def enough(n=30, **kw):
    """Thirty ordinary answers over two days and three trades: the least the report accepts as 'enough'."""
    return [rec(i, day="2026-12-01" if i % 2 else "2026-12-02", trade=f"T{i % 3}", **kw) for i in range(n)]


def text_of(records, cfg=CFG, **kw):
    return "\n".join(au.lines(au.measure(records, cfg), cfg, **kw))


# ====================================================================== what the real code path recorded is what the report shows
def test_the_report_reads_back_exactly_what_the_advisor_recorded(tmp_path):
    e = setup6(tmp_path, sized(1500, 420), sized(1800, 610), cooldown=0)
    ask(e, T1, 101.2)
    ask(e, T1 + pd.Timedelta(minutes=20), 102.3)
    m, lines = au.report(tmp_path / "state", e.cfg)
    assert (m["real"], m["sent"], m["answered"], m["mock"], m["trades"], m["days"]) == (2, 2, 2, 0, 1, 1)
    assert m["tokens_in"]["total"] == 3300 and m["tokens_in"]["max"] == 1800 and m["tokens_out"]["total"] == 1030 and m["tokens_out"]["max"] == 610
    assert m["cost"]["total"] == pytest.approx((3300 * 4.0 + 1030 * 20.0) / 1e6) and m["price_mismatch"] == 0 and m["models"] == ["claude-opus-5-6"]
    assert m["most_questions_one_trade_one_day"] == 2 and m["worst_day_cost"] == pytest.approx(m["cost"]["total"]) and m["latency"]["n"] == 2
    assert m["reserve_ratio"] > 1 and not m["enough"]                                        # set aside more than it cost; two answers are not enough
    text = "\n".join(lines)
    assert "Questions really sent to the provider: 2; answered and billed: 2" in text and "NOT ENOUGH TO JUDGE YET: 2 answers" in text
    assert "This report changes nothing." in text and len(e.provider.seen) == 2              # reading the report asked the provider nothing


def test_an_answer_cut_off_at_the_limit_is_billed_and_counted(tmp_path):
    e = setup6(tmp_path, sized(1400, 3000, stop_reason="max_tokens"))
    ask(e, T1, 101.2)
    m, lines = au.report(tmp_path / "state", e.cfg)
    assert m["answered"] == 1 and m["truncated"] == 1 and m["tokens_out"]["max"] == 3000 and m["cost"]["total"] == pytest.approx((1400 * 4 + 3000 * 20) / 1e6)
    assert "cut off at the limit: 1" in "\n".join(lines) and "the largest used 100% of it" in "\n".join(lines)


def test_mock_decisions_are_not_taken_for_real_usage(tmp_path):
    m = au.measure([rec(i, mode="mock", tin=0, tout=0, latency=0.0) for i in range(40)], AIConfig(mode="mock"))
    assert (m["mock"], m["real"], m["answered"], m["enough"]) == (40, 0, 0, False)
    text = text_of([rec(i, mode="mock", tin=0, tout=0) for i in range(40)])
    assert "NOTHING TO MEASURE YET" in text and "Mock decisions use no tokens" in text and "keep the limits and the budget as they are" in text


def test_without_a_log_there_is_nothing_to_measure_and_the_report_says_so(tmp_path):
    m, lines = au.report(tmp_path / "state", AIConfig())
    text = "\n".join(lines)
    assert m["records"] == 0 and not m["enough"] and "NOTHING TO MEASURE: there is no decisions log" in text and "needs approval first" in text
    assert 'mode "off", execute false' in text and not (tmp_path / "state").exists()          # and nothing was created


# ====================================================================== judging: enough data, and which limits came close
def test_what_the_settings_allow_on_paper():
    p = au.on_paper(AIConfig.from_config(st.load_config()["ai"]))
    assert p["worst_answer_usd"] == pytest.approx(0.06) and p["questions_per_day_at_worst"] == 250 and (p["budget"], p["cap"], p["target"]) == (15.0, 10, 6)


@pytest.mark.parametrize("records,ok", [(enough(29), False), (enough(30), True), ([rec(i, trade=f"T{i % 3}") for i in range(40)], False),
                                        ([rec(i, day="2026-12-01" if i % 2 else "2026-12-02") for i in range(40)], False)],
                         ids=["29-answers", "30-answers-2-days-3-trades", "one-day-only", "one-trade-only"])
def test_a_judgement_needs_30_answers_over_2_days_and_3_trades(records, ok):
    assert au.measure(records, CFG)["enough"] is ok
    assert ("ENOUGH TO JUDGE." in text_of(records)) is ok and ("NOT ENOUGH TO JUDGE YET" in text_of(records)) is not ok


def test_usage_far_from_every_limit_gives_no_reason_to_raise_anything():
    text = text_of(enough())
    assert "No limit was reached or came close: the measurement gives no reason to raise anything." in text
    m = au.measure(enough(), CFG)
    assert m["days_near_budget"] == 0 and m["worst_day_cost"] == pytest.approx(15 * 0.0108) and m["most_questions_one_trade_one_day"] == 5


@pytest.mark.parametrize("extra,named", [
    ([held_back(1, "budget")], "the daily budget"),
    ([rec(100 + i, tin=35000, tout=300, trade=f"Z{i}") for i in range(84)], "the daily budget"),          # that day: 12.5 USD of 15
    ([rec(200 + i, trade="BUSY", day="2026-12-01") for i in range(10)], "the questions per trade per day"),
    ([held_back(2, "call_cap")], "the questions per trade per day"),
    ([rec(300, tout=2400)], "the answer length"),
    ([rec(301, tout=3000, status="truncated", outcome="failed", code="advisor_error")], "the answer length"),
    ([rec(400 + i, latency=40.0) for i in range(4)], "the time limit"),
    ([dict(rec(500, tin=0, tout=0), latency=None, status=None, outcome="failed", code="timeout", cost=0.0, charged=0.07)], "the time limit"),
], ids=["budget-refused", "day-near-budget", "trade-at-the-cap", "question-limit-refused", "long-answer", "cut-off", "slow-answers", "no-answer-in-time"])
def test_a_limit_that_was_reached_or_came_close_is_named(extra, named):
    text = text_of(enough() + extra)
    assert f"Limits that were reached or came close: {named}." in text and "This report changes nothing." in text


def test_a_lost_answer_counts_as_sent_and_at_what_the_budget_charged_for_it():
    lost = dict(rec(1, tin=0, tout=0), latency=None, status=None, outcome="failed", code="interrupted", cost=0.0, charged=0.07)
    m = au.measure([rec(0), lost, held_back(3, "budget")], CFG)
    assert (m["real"], m["sent"], m["answered"], m["lost"], m["refused_for_budget"]) == (3, 2, 1, 1, 1)
    assert m["by_day"]["2026-12-01"]["cost"] == pytest.approx(0.0108 + 0.07) and m["by_day"]["2026-12-01"]["questions"] == 2
    assert m["latency"]["n"] == 1 and m["tokens_in"]["n"] == 1                                # a lost answer has no time and no tokens to measure


def test_prices_changed_since_the_answers_were_recorded_are_pointed_out():
    other = AIConfig(mode="real", price_in_per_mtok=2.0, price_out_per_mtok=10.0)
    assert au.measure(enough(), other)["price_mismatch"] == 30 and "recorded at other prices" in text_of(enough(), other)


def test_spread_of_numbers():
    assert au.spread([]) == dict(n=0, total=0.0, median=0.0, p95=0.0, max=0.0)
    s = au.spread(range(1, 101))
    assert (s["n"], s["total"], s["median"], s["p95"], s["max"]) == (100, 5050.0, 50.5, 95.0, 100.0)
    assert au.spread([7])["p95"] == 7.0 and au.spread([None, "x", 3])["max"] == 3.0


# ====================================================================== read-only
def test_reading_the_log_skips_what_it_cannot_read_and_changes_nothing(tmp_path):
    folder = tmp_path / "state"
    folder.mkdir()
    p = folder / "decisions.jsonl"
    good = [rec(0), dict(id="x0:A1", kind="ask", mode="real", reserved=0.07), rec(1)]
    p.write_bytes(b"\n".join([json.dumps(good[0]).encode(), b"{not json", json.dumps(good[1]).encode(), b"[1, 2]", b"\xff\xfe", json.dumps(good[2]).encode()]) + b"\n")
    before = (p.read_bytes(), p.stat().st_mtime_ns)
    records, bad = au.read(p)
    assert [r["id"] for r in records] == ["x0:D1", "x1:D1"] and bad == 3
    m, lines = au.report(folder, CFG)
    assert m["answered"] == 2 and "NOTE: 3 line(s) of the log could not be read" in "\n".join(lines)
    assert (p.read_bytes(), p.stat().st_mtime_ns) == before and [x.name for x in folder.iterdir()] == ["decisions.jsonl"]      # nothing moved aside, nothing written


def test_the_report_code_cannot_ask_a_question_or_write_anything():
    for name in ("src/live/ai_usage.py", "scripts/ai_usage_report.py"):
        src = (ROOT / name).read_text(encoding="utf-8").split('"""', 2)[2]
        for word in ("anthropic", "httpx", "RealAdvisor", "DecisionLayer", "messages.create", "write_text", "write_bytes", "open(", "replace_with_retry",
                     "daily_budget_usd =", "max_output_tokens ="):
            assert word not in src, (name, word)


def test_the_shipped_settings_still_have_the_ai_off_and_now_the_extension_too():
    conf = st.load_config(ROOT / "config" / "v2.toml")
    ai, hold = AIConfig.from_config(conf["ai"]), HoldConfig.from_config(conf["hold"], normal_limit=24.0)
    assert ai.mode == "off" and ai.execute is False and ai.acts is False
    assert conf["hold"]["extension_enabled"] is False and hold.extension_enabled is False and hold == HoldConfig()
    assert (ai.daily_budget_usd, ai.max_output_tokens, ai.max_calls_per_trade_per_day, ai.timeout_seconds) == (15.0, 3000, 10, 45.0)      # only the budget was raised (1 January 2027)


# ====================================================================== the script
def script(monkeypatch, state_dir, ai):
    spec = importlib.util.spec_from_file_location("ai_usage_report", ROOT / "scripts" / "ai_usage_report.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    monkeypatch.setattr(m, "LiveSettings", type("Settings", (), {"from_env": staticmethod(lambda: settings(state_dir=state_dir, ai=ai))}))
    return m


def listing(folder):
    return sorted((p.relative_to(folder).as_posix(), p.stat().st_size, p.stat().st_mtime_ns) for p in Path(folder).rglob("*") if p.is_file())


def test_the_script_reports_and_leaves_the_state_folder_exactly_as_it_was(tmp_path, monkeypatch, capsys):
    arm(tmp_path)                                                                             # a marked Version 2 state folder (temporary)
    state = tmp_path / "state"
    m = script(monkeypatch, state, AIConfig())
    before = listing(state)
    assert m.main([]) == 1 and "NOTHING TO MEASURE" in capsys.readouterr().out and listing(state) == before
    (state / "decisions.jsonl").write_text("\n".join(json.dumps(r) for r in enough()) + "\n", encoding="utf-8")
    before = listing(state)
    assert script(monkeypatch, state, CFG).main([]) == 0
    out = capsys.readouterr().out
    assert "ENOUGH TO JUDGE." in out and "2026-12-01    15 questions" in out and "2026-12-02    15 questions" in out and listing(state) == before
    assert script(monkeypatch, state, CFG).main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["answered"] == 30 and listing(state) == before


def test_the_script_refuses_a_folder_that_is_not_version_2s(tmp_path, monkeypatch, capsys):
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "decisions.jsonl").write_text(json.dumps(rec(0)) + "\n", encoding="utf-8")
    assert script(monkeypatch, other, CFG).main([]) == 2 and "STOPPED" in capsys.readouterr().out
