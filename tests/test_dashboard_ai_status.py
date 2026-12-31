"""The dashboard says what the AI advisor is doing (also when it is off), and never dresses a simulated trade up as a Binance one.

No network, no real Claude: the monitor is built on a temporary state folder; where an advisor runs it is the scripted stand-in on the
fake exchange (tests/p6_helpers).
"""
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.live import results as rs
from src.live.feed import LiveFeed
from src.live.monitor import Monitor
from src.live.server import create_app
from src.live.settings import AIConfig
from tests.p6_helpers import HOLD_ON, go, world6
from tests.test_live_demo import settings

PAGE = Path(__file__).resolve().parents[1] / "src" / "live" / "static" / "index.html"
UP = dict(decision="UPDATE_STOP_LOSS", stop_price=45073.1)


def quiet(tmp_path, **kw):
    """A monitor as the dashboard-only start builds it: no loop, no executor, no advisor, no network."""
    feed = LiveFeed()
    feed.refresh = lambda: None
    return Monitor(settings(state_dir=tmp_path / "state", **kw), feed=feed)


# ====================================================================== the status itself
def test_with_the_advisor_off_the_snapshot_says_so_in_plain_words(tmp_path):
    ai = quiet(tmp_path).build_snapshot()["ai"]
    assert (ai["mode"], ai["status"], ai["running"], ai["acts"], ai["extends"]) == ("off", "off", False, False, False)
    assert "The AI advisor is off" in ai["text"] and ai["model"] is None and ai["last_decision"] is None and ai["error"] == ""


@pytest.mark.parametrize("mode", ["mock", "real"])
def test_a_mode_that_is_set_but_not_running_is_never_shown_as_on(tmp_path, mode):
    """[ai] mode is set, but there is no demo execution: the advisor does not run. The page must not suggest that it does."""
    ai = quiet(tmp_path, ai=AIConfig(mode=mode, execute=True)).build_snapshot()["ai"]
    assert (ai["mode"], ai["status"], ai["running"], ai["acts"], ai["extends"]) == (mode, "not_running", False, False, False)
    assert "NOT running" in ai["text"] and ai["model"] is None


@pytest.mark.parametrize("mode, execute, status, acts, extends", [
    ("mock", False, "mock", False, False),
    ("mock", True, "mock", False, False),            # the mock is never shown as acting, whatever execute says
    ("real", False, "records", False, False),
    ("real", True, "acting", True, True),
])
def test_a_running_advisor_is_shown_for_what_it_really_does(tmp_path, mode, execute, status, acts, extends):
    w = world6(tmp_path, UP, mode=mode, execute=execute, hold=HOLD_ON if mode == "real" and execute else None)
    go(w, price=46400.0, seconds=3600)
    ai = w.m.build_snapshot()["ai"]
    assert (ai["mode"], ai["status"], ai["running"], ai["acts"], ai["extends"]) == (mode, status, True, acts, extends)
    assert ("NOT Claude" in ai["text"]) is (mode == "mock") and ("ACTS" in ai["text"]) is acts and ("only RECORDED" in ai["text"]) is (status == "records")
    assert ai["model"] == ("claude-opus-5-6" if mode == "real" else None) and ai["budget_usd"] == w.cfg.daily_budget_usd
    assert ai["spent_today_usd"] is not None and ai["last_decision"]["decision"] == "UPDATE_STOP_LOSS" and ai["last_decision"]["outcome"] == "accepted"


def test_an_actor_or_hold_policy_without_a_decision_layer_is_not_shown_as_acting(tmp_path):
    m = quiet(tmp_path)
    m.actor, m.hold = object(), object()             # whatever is attached: with no advisor running, nothing acts and nothing is extended
    ai = m.build_snapshot()["ai"]
    assert ai["status"] == "off" and ai["acts"] is False and ai["extends"] is False


def test_the_status_is_served_by_the_dashboard_and_is_plain_json(tmp_path):
    c = TestClient(create_app(quiet(tmp_path), run_loop=False))
    state = c.get("/api/state")
    assert state.status_code == 200 and state.json()["ai"]["status"] == "off" and json.dumps(state.json()["ai"])


# ====================================================================== the page
def test_the_page_shows_the_advisors_status_in_the_header_and_on_the_system_tab():
    page = PAGE.read_text(encoding="utf-8")
    for needle in ('"AI: "', "function aiCard()", 'card("AI advisor"', "aiCard(), ver, ord", "S.ai.text", "Holding past 24 hours"):
        assert needle in page, needle
    labels = page[page.index("const AI = {"):page.index("function aiCard()")]
    for status in ("off", "not_running", "mock", "records", "acting"):        # every status the bot can report has its own label
        assert status + ":[" in labels, status
    assert '"Off"' in labels and '"Mock, records only"' in labels and '"Claude, records only"' in labels and '"Claude, acting"' in labels


def test_a_simulated_trade_is_not_given_binance_records_on_the_page():
    page = PAGE.read_text(encoding="utf-8")
    part = page[page.index('h("h3", null, "Order records")') - 60:page.index('h("h3", null, "Binance records")') + 40]
    assert 'S.account.source !== "demo" ?' in part and "no order was sent to Binance" in part       # the paper book: no Binance heading at all
    assert page.count('"Binance records"') == 1 and "PAPER" not in page


# ====================================================================== the results download
def test_the_results_text_is_titled_after_the_source_it_really_has(tmp_path):
    paper = rs.to_text([], "Paper book (simulated; costs estimated)", "2026-12-22T10:00:00+00:00")
    demo = rs.to_text([], "Binance demo account (real fills, real fees)", "2026-12-22T10:00:00+00:00")
    assert paper.splitlines()[0] == "STRATEGY RESULTS (SIMULATED paper book: no orders were sent to Binance)" and "DEMO account" not in paper.splitlines()[0]
    assert demo.splitlines()[0] == "STRATEGY RESULTS (Binance DEMO account, virtual funds)"
    assert rs.to_text([], "something new", "t").splitlines()[0].startswith("STRATEGY RESULTS (SIMULATED")        # unknown is never called real
    txt = TestClient(create_app(quiet(tmp_path), run_loop=False)).get("/api/results.txt").text
    assert txt.splitlines()[0].startswith("STRATEGY RESULTS (SIMULATED") and txt.splitlines()[1] == "Source: Paper book (simulated; costs estimated)"


def test_with_real_demo_fills_the_results_text_keeps_its_demo_title(tmp_path):
    w = world6(tmp_path)
    txt = TestClient(create_app(w.m, run_loop=False)).get("/api/results.txt").text
    assert txt.splitlines()[0] == "STRATEGY RESULTS (Binance DEMO account, virtual funds)" and "Binance demo account" in txt.splitlines()[1]


def test_the_tables_have_no_grade_built_on_the_backtest_and_the_signal_strength_is_in_the_trade_detail_only():
    """The "Signal at entry" column went (the owner found it distracting): in its place the tables say how Claude was used on the trade."""
    page = PAGE.read_text(encoding="utf-8")
    assert "Confidence" not in page and "conf(" not in page and "grade_rule" not in page and "confidence.facts" not in page
    assert "Signal at entry" not in page and "sig(t)" not in page
    assert page.count('["Claude"]') == 2 and page.count("ai(t)]") == 2                                 # open trades and closed trades
    assert "t.at_entry.strength" in page and "Signal strength when it opened" in page and "not past results" in page


def test_the_page_says_no_time_limit_where_the_demo_book_has_none():
    page = PAGE.read_text(encoding="utf-8")
    assert 'const limit = () => S.account.source === "demo" ? S.demo_max_hold : S.max_hold;' in page
    for needle in ('"no time limit"', '"no limit"', 't.max_exit ? ["Time left", since(t.max_exit, true)] : null', "S.demo_max_hold == null ?"):
        assert needle in page, needle
