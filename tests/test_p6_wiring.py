"""Phase 6: the wiring in scripts/run_live.py is RUN here, not read. build_management() is the function the start script itself calls.

Everything it builds is the real thing (decision layer, real-advisor class, stop reader, clock watch, actor, hold policy, trigger manager),
on the real executor and monitor loop. Only the two ends are stand-ins: Binance is the stateful fake exchange (and a read-only client
class that answers from it), and the AI provider is a function inside the test process under the real `anthropic` library.
No network, no real Claude, no real order.
"""
import importlib.util
import threading
import time
import types
from dataclasses import replace

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.live import ai_actions as act
from src.live import claude_advisor as ca
from src.live import executor as exm
from src.live import extension as ext
from src.live import monitor as mon
from src.live import settings as st
from src.live.server import create_app
from src.live.settings import AIConfig, HoldConfig, ManageConfig
from tests.p6_helpers import TOKEN, Provider, actions, holds, records, stops, wait
from tests.test_live_demo import settings
from tests.test_live_orders import RULES, T0
from tests.test_p3_isolation import World

H = 3600
UP = dict(decision="HOLD")           # the trade goes on: the bot moves the stop-loss to 1.5 x ATR (500) under the price, 46400 - 750
GOOD = 46400.0
NEW_STOP = {"S1-1-BTC-L-26122210-V2": ("0.0123", "45650")}
OLD_STOP = {"S-1-BTC-L-26122210-V2": ("0.0123", "44260")}


def script():
    spec = importlib.util.spec_from_file_location("v2_run_live_under_test", st.ROOT / "scripts" / "run_live.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def wired(tmp_path, monkeypatch, *answers, mode="real", execute=True, extension=True, token=TOKEN, startup_passed=True, **ai):
    """The World of the earlier phases (real executor + monitor, one BTC long filled at 45010, stop 44260) with the advisor parts built
    by the start script's own function."""
    w = World(tmp_path)
    w.provider, w.notes, w.clients, w.skew, w.time_fails, w.recon_age_extra = Provider(*answers), [], [], 0.0, False, 0.0

    class Demo:
        """Stands in for the read-only DemoClient: answers from the fake exchange, never from a network."""

        def __init__(self, s, transport=None, timeout=8.0):
            self.timeout, self.calls = timeout, []
            w.clients.append(self)

        def public(self, venue, path, params=None):
            self.calls.append((venue, path, dict(params or {})))
            if path == "/fapi/v1/time":
                if w.time_fails:
                    raise RuntimeError("no answer")
                return dict(serverTime=int((time.time() + w.skew) * 1000))
            if path == "/fapi/v1/premiumIndex":
                return dict(symbol=params["symbol"], markPrice=str(w.client.price))
            return []

        def _signed(self, venue, path, params=None):
            self.calls.append((venue, path, dict(params or {})))
            return [dict(a) for a in w.fx.algos.values() if a["algoStatus"] == "NEW"]

    class Wired(ca.RealAdvisor):                                               # the real class; only its HTTP transport is the fake provider
        def __init__(self, cfg, **kw):
            super().__init__(cfg, http_client=w.provider.client(), **kw)

    monkeypatch.setattr("src.live.demo.DemoClient", Demo)
    monkeypatch.setattr(ca, "RealAdvisor", Wired)
    w.s = settings(state_dir=tmp_path / "state", ai=AIConfig(mode=mode, execute=execute, **ai), hold=HoldConfig(extension_enabled=extension),
                   manage=ManageConfig(cooldown_minutes=0, minute_candles=False), _ai_token=token)
    w.startup = types.SimpleNamespace(passed=startup_passed)
    w.parts = script().build_management(w.s, execu=w.ex, guard=w.guard, rules=RULES, startup=w.startup, say=w.notes.append)
    w.manager = w.m.manager = w.parts["manager"]
    w.m.actor, w.m.hold, w.m.clock_watch, w.m.s = w.parts["actor"], w.parts["hold"], w.parts["watch"], w.s
    w.parts["attach"](w.m)
    w.layer, w.actor, w.hold, w.watch = w.manager.decider, w.parts["actor"], w.parts["hold"], w.parts["watch"]
    real_state = w.m.demo.state

    def state():                                                               # (the fake account reading gets the stopwatch time the real one carries)
        d = real_state()
        d["exchange"]["read_started_mono"] = time.monotonic() - w.recon_age_extra
        return d
    w.m.demo.state = state
    w.ex.legs["1:BTC"]["fill_time"] = T0.isoformat()
    real_cycle = w.cycle

    def cycle(price=None, seconds=20):
        w.ex.funding["checked_until"] = int((w.now + pd.Timedelta(seconds=seconds)).timestamp() * 1000)      # the funding bookkeeping is up to date
        return real_cycle(price=price, seconds=seconds)
    w.cycle = cycle
    w.cycle()
    return w


def held_back(tmp_path, monkeypatch, **kw):
    """One hour in at +3%: the advisor's answer (HOLD) is ready but has not been looked at yet. -> (w, look)"""
    release = threading.Event()

    def slow(request):
        assert release.wait(10)
        return UP
    w = wired(tmp_path, monkeypatch, slow, **kw)
    w.cycle(price=GOOD, seconds=1 * H)
    assert w.layer.flights and stops(w) == OLD_STOP

    def look():
        release.set()
        wait(w.layer)
        w.m._ai_look()
        assert not w.m.manage_error, w.m.manage_error
    return w, look


def go(w, price=None, seconds=20):
    snap = w.cycle(price=price, seconds=seconds)
    for _ in range(5):
        if w.layer is None or not (w.layer.flights or w.layer.outbox):
            break
        wait(w.layer)
        w.m._ai_look()
        assert not w.m.manage_error, w.m.manage_error
    return snap


def to(w, hours, price=GOOD):
    return go(w, price=price, seconds=(T0 + pd.Timedelta(hours=hours) - w.now).total_seconds())


def is_open(w):
    return "1:BTC" in w.ex.book.positions and w.ex.legs["1:BTC"]["state"] == "OPEN"


# ====================================================================== what is built, by mode and by the execute switch
@pytest.mark.parametrize("mode, execute, extension, actor, hold", [
    ("real", True, True, True, True),
    ("real", True, False, True, False),
    ("real", False, True, False, False),         # observe only: no actor AND no hold policy
    ("real", False, False, False, False),
    ("mock", True, True, False, False),          # the mock never acts, whatever execute says
    ("mock", False, True, False, False),
    ("off", True, True, False, False),
    ("off", False, False, False, False),
])
def test_the_start_script_builds_an_actor_and_a_hold_policy_only_when_python_acts(tmp_path, monkeypatch, mode, execute, extension, actor, hold):
    w = wired(tmp_path, monkeypatch, mode=mode, execute=execute, extension=extension)
    assert (w.actor is not None) is actor and (w.hold is not None) is hold
    assert (w.ex.book.hold_policy is not None) is hold and w.manager.hold is w.hold
    assert (w.layer is not None) is (mode != "off") and (w.watch is not None) is (mode != "off")
    said = "\n".join(w.notes)
    if mode == "off":
        assert said == "" and w.manager is not None                 # tracking and triggers still run, as in Phase 3
        return
    assert w.layer.advisor.name == mode and ("REAL Claude" in said) is (mode == "real") and ("MOCK" in said) is (mode == "mock")
    assert ("Python ACTS" in said) is actor and ("only RECORDED" in said) is (not actor)
    assert ("Every trade is closed at the limit" in said) is (not hold)
    assert ("NO effect in mock mode" in said) is (mode == "mock" and execute)
    assert TOKEN not in said and w.layer.view()["records_only"] is (not actor)


def test_real_mode_without_a_usable_credential_refuses_the_start_and_builds_nothing(tmp_path, monkeypatch):
    for kw in (dict(token=""), dict(token=TOKEN, base_url="http://plain.example")):
        if "base_url" in kw:
            with pytest.raises(ValueError):
                AIConfig.from_config(dict(mode="real", base_url=kw["base_url"]))
            continue
        folder = tmp_path / str(len(kw))
        with pytest.raises(Exception) as e:
            wired(folder, monkeypatch, **kw)
        assert type(e.value).__name__ == "StartRefused" and "V2_ANTHROPIC_AUTH_TOKEN" in str(e.value) and "MOCK" not in str(e.value)
    monkeypatch.setattr(ca, "build", lambda s: (_ for _ in ()).throw(RuntimeError("the library is missing")))
    with pytest.raises(Exception) as e:
        wired(tmp_path / "x", monkeypatch)
    assert type(e.value).__name__ == "StartRefused" and "the library is missing" in str(e.value)


def test_the_start_text_never_mentions_the_mock_when_real_mode_fails_and_main_returns_2():
    text = (st.ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    main = text[text.index("def main() -> int:"):]
    early = main.index('if s.ai.mode == "real" and s.ai_problem():')
    assert "return 2" in main[early:early + 400]
    for later in ("from src.live.monitor import Monitor", "DemoClient(s)", "maybe_build_executor(s, rules", "build_management("):
        assert early < main.index(later), later                               # refused before anything that could read or send is built
    stop = main[main.index("except StartRefused as e:"):main.index("mon = Monitor(")]
    assert "return 2" in stop and "Mock" not in stop
    assert main.count("build_management(") == 1 and "MockAdvisor" not in main and "Actor(" not in main and "HoldPolicy(" not in main


# ====================================================================== the whole path, built by the start script
def test_wired_by_the_start_script_a_real_mode_decision_moves_the_stop_and_then_extends_the_trade(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, UP)
    go(w, price=GOOD, seconds=1 * H)
    (r,) = records(tmp_path)
    assert r["mode"] == "real" and r["outcome"] == "accepted" and r.get("act") is True
    assert [(a["done"], a["result"]) for a in actions(tmp_path)] == [(True, "moved")] and stops(w) == NEW_STOP
    assert w.ex.book.positions["1:BTC"]["tp"] == 47900.0              # and the take-profit to 3 x ATR above it
    auth = w.provider.seen[0]["headers"]["authorization"]
    assert auth == f"Bearer {TOKEN}" and w.provider.seen[0]["url"].startswith("https://api.anthropic.com/")
    to(w, 23.4)
    (g,) = holds(tmp_path)
    assert g["kind"] == "grant" and g["mode"] == "real"
    to(w, 24.05)
    assert is_open(w) and stops(w) == NEW_STOP
    to(w, 27.4)                                                      # the review before the first period ends: HOLD again
    to(w, 28.05)
    assert is_open(w) and [h["id"][-3:] for h in holds(tmp_path)] == [":G1", ":G2"]


def test_wired_with_execute_false_the_same_answers_change_nothing_on_the_exchange_and_extend_nothing(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, UP, execute=False)
    n = len(w.writes())
    go(w, price=GOOD, seconds=1 * H)
    (r,) = records(tmp_path)
    assert r["mode"] == "real" and r["outcome"] == "accepted" and "act" not in r and "nothing" in r["would_do"]
    assert actions(tmp_path) == [] and stops(w) == OLD_STOP and w.writes()[n:] == [] and w.layer.outbox == []
    to(w, 23.4)
    assert len(w.provider.seen) == 1                                 # no holding review is asked (and paid) for: it could extend nothing
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time" and not (tmp_path / "state" / ext.HOLD_FILE).exists()


def test_wired_in_mock_mode_with_execute_true_nothing_is_sent_and_nothing_is_extended(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, mode="mock", execute=True)
    n = len(w.writes())
    for price, seconds in ((45500.0, 600), (46000.0, 600), (46400.0, 600), (45600.0, 600), (GOOD, 2 * H)):       # milestones and a pullback
        go(w, price=price, seconds=seconds)
    recs = records(tmp_path)
    assert recs and all(r["mode"] == "mock" for r in recs) and any(r["decision"] == "UPDATE_STOP_LOSS" and r["outcome"] == "accepted" for r in recs)
    assert all("act" not in r for r in recs) and w.layer.outbox == [] and actions(tmp_path) == []
    assert stops(w) == OLD_STOP and w.writes()[n:] == [] and w.provider.seen == []
    to(w, 24.05)
    assert not is_open(w) and w.ex.trades[0]["reason"] == "time"


# ====================================================================== the safety view the start script builds
@pytest.mark.parametrize("case", ["stale", "startup", "halt", "fine"])
def test_the_wired_safety_view_blocks_acting_on_a_stale_reconciliation_a_failed_start_check_and_a_halt(tmp_path, monkeypatch, case):
    w, look = held_back(tmp_path, monkeypatch)
    view = w.layer.safety
    assert view()["block"] == "" and view()["halted"] is False and 0 <= view()["reconcile_age"] < 5
    if case == "stale":
        w.recon_age_extra = 500.0
        w.m.reconcile_read_mono = time.monotonic() - 500.0           # the reading behind the last reconciliation is 500 seconds old
    elif case == "startup":
        w.startup.passed = False
    elif case == "halt":
        w.guard.halt("emergency stop", "manual")
    n = len(w.writes())
    look()
    if case == "fine":
        assert stops(w) == NEW_STOP and [a["done"] for a in actions(tmp_path)] == [True]
        return
    v = view()
    assert stops(w) == OLD_STOP and w.writes()[n:] == [] and [a["done"] for a in actions(tmp_path) if "done" in a] in ([], [False])
    assert v["halted"] is (case == "halt") and (v["block"] or v["halted"])
    said = " ".join(str(r) for r in records(tmp_path, kind=None) + actions(tmp_path))
    assert {"stale": "reconcil", "startup": "start-up account check", "halt": "halt"}[case] in said, said


def test_a_missing_monitor_or_guard_never_reads_as_safe(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, UP)
    w.parts["attach"](None)                                          # the view has no monitor to ask: the reconciliation age is unknown
    v = w.layer.safety()
    assert v["reconcile_age"] is None and v["block"]
    n = len(w.writes())
    go(w, price=GOOD, seconds=1 * H)
    assert stops(w) == OLD_STOP and w.writes()[n:] == []
    assert [(a["done"], a["code"]) for a in actions(tmp_path)] == [(False, "safety_block")]


# ====================================================================== the mark-price read, the armed check
def test_the_wired_actor_reads_the_demo_mark_price_of_the_trades_own_symbol_right_before_acting(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, UP)
    go(w, price=GOOD, seconds=1 * H)
    reads = [(c.timeout, call) for c in w.clients for call in c.calls if call[1] == "/fapi/v1/premiumIndex"]
    assert reads == [(3.0, ("futures", "/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"}))]
    (a,) = actions(tmp_path)
    assert a["done"] is True and stops(w) == NEW_STOP


def test_the_new_prices_are_counted_from_the_price_just_read_not_from_the_one_in_the_question(tmp_path, monkeypatch):
    w, look = held_back(tmp_path, monkeypatch)
    w.client.price = 45060.0                                         # the price fell while the advisor was thinking
    look()
    (a,) = actions(tmp_path)
    assert a["done"] is True and a["checks"]["price"] == 45060.0 and list(stops(w).values()) == [("0.0123", "44310")]        # 45060 - 750, not 46400 - 750
    assert w.ex.book.positions["1:BTC"]["tp"] == 46560.0


def test_the_wired_actor_does_nothing_once_the_arming_file_is_gone(tmp_path, monkeypatch):
    w, look = held_back(tmp_path, monkeypatch)
    assert exm.load_arm(tmp_path / "state") is not None
    (tmp_path / "state" / exm.ARM_FILE).unlink()                     # disarmed while the advisor was thinking
    look()
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "not_armed" and stops(w) == OLD_STOP


# ====================================================================== the clock watch
def test_the_wired_clock_watch_uses_binances_public_time_and_a_wrong_clock_blocks_acting_and_extending(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch, UP)
    times = [(c.timeout, call[:2]) for c in w.clients for call in c.calls if call[1] == "/fapi/v1/time"]
    assert times == [(3.0, ("futures", "/fapi/v1/time"))]            # measured once at the start, by its own client
    assert w.watch.view(w.s.ai.max_clock_offset_seconds, w.s.ai.clock_max_age_seconds)["ok"] is True
    w.skew = 9.0
    w.watch.sample()
    go(w, price=GOOD, seconds=1 * H)
    (a,) = actions(tmp_path)
    assert a["done"] is False and a["code"] == "clock_unsure" and stops(w) == OLD_STOP
    assert w.hold.clock_ok()["ok"] is False


def test_the_clock_watch_thread_keeps_measuring_survives_a_failed_read_and_stops_when_told(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch)
    client = [c for c in w.clients if any(call[1] == "/fapi/v1/time" for call in c.calls)][0]
    stop = threading.Event()
    t = threading.Thread(target=w.watch.run_forever, args=(stop, 0.02), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 5
        while len(client.calls) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(client.calls) >= 4
        w.time_fails = True
        n = len(client.calls)
        while len(client.calls) < n + 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert t.is_alive() and "no answer" in w.watch.state["error"] and w.watch.state["at"] is not None      # the last good one is kept
    finally:
        stop.set()
        t.join(5)
    assert not t.is_alive()


def test_the_dashboard_server_starts_and_stops_the_clock_watch_thread(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch)
    before = {t.name for t in threading.enumerate()}
    seen = {}
    w.m.run_forever = w.m.demo.run_forever = lambda stop: stop.wait(30)          # the loops themselves are not under test here
    with TestClient(create_app(w.m, run_loop=True)):
        seen = {t.name: t for t in threading.enumerate() if t.name in ("monitor", "demo-readonly", "clock-watch")}
        assert set(seen) == {"monitor", "demo-readonly", "clock-watch"} and "clock-watch" not in before
    for t in seen.values():
        t.join(5)
        assert not t.is_alive()
    w.m.clock_watch = None                                           # no advisor: no such thread
    with TestClient(create_app(w.m, run_loop=True)):
        assert "clock-watch" not in {t.name for t in threading.enumerate() if t.is_alive() and t not in seen.values()}


# ====================================================================== the loop between two cycles
def test_between_two_cycles_the_running_loop_picks_up_the_answer_and_acts_within_about_a_second(tmp_path, monkeypatch):
    """Monitor.run_forever itself: one 20-second cycle sends the question; the answer arrives a little later; the loop must record it
    and move the stop BEFORE the next cycle, by looking every AI_LOOK_SECONDS while an answer is awaited."""
    release = threading.Event()

    def slow(request):
        assert release.wait(10)
        return UP
    w = wired(tmp_path, monkeypatch, slow)
    monkeypatch.setattr(mon, "AI_LOOK_SECONDS", 0.02)
    w.m.s = replace(w.s, poll_seconds=30.0)                          # the next cycle is far away: only the look loop can act in time
    w.client.price = GOOD
    w.now += pd.Timedelta(hours=1)
    w.fx.now_ms = int(w.now.timestamp() * 1000)
    w.ex.funding["checked_until"] = w.fx.now_ms
    cycles = []
    real = w.m.cycle
    w.m.cycle = lambda: (cycles.append(1), real())[1]
    stop = threading.Event()
    t = threading.Thread(target=w.m.run_forever, args=(stop,), daemon=True)
    t.start()
    try:
        deadline = time.monotonic() + 10
        while not w.layer.flights and time.monotonic() < deadline:
            time.sleep(0.01)
        assert w.layer.flights and stops(w) == OLD_STOP and w.m._ai_busy()
        release.set()
        while stops(w) != NEW_STOP and time.monotonic() < deadline:
            time.sleep(0.01)
        assert stops(w) == NEW_STOP and len(cycles) == 1               # acted between two cycles, not in a second one
        time.sleep(0.1)
        assert not w.m._ai_busy() and not w.m.manage_error
    finally:
        release.set()
        stop.set()
        t.join(10)
    assert not t.is_alive() and len(cycles) == 1


def test_an_idle_loop_makes_no_extra_looks(tmp_path, monkeypatch):
    w = wired(tmp_path, monkeypatch)
    monkeypatch.setattr(mon, "AI_LOOK_SECONDS", 0.01)
    w.m.s = replace(w.s, poll_seconds=0.3)
    looks = []
    w.m._ai_look = lambda: looks.append(1)
    w.m.cycle = lambda: None
    stop = threading.Event()
    t = threading.Thread(target=w.m.run_forever, args=(stop,), daemon=True)
    t.start()
    time.sleep(0.2)
    stop.set()
    t.join(5)
    assert looks == [] and not t.is_alive()                          # nothing awaited: it simply sleeps until the next cycle


# ====================================================================== other programs' variables, at the start
def test_the_start_script_names_the_ignored_variables_of_other_programs_and_they_change_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "Authorization: Bearer AMBIENT-SECRET-VALUE\nX-Ambient: 1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.example")
    w = wired(tmp_path, monkeypatch, UP)
    said = "\n".join(w.notes)
    assert "ANTHROPIC_BASE_URL, ANTHROPIC_CUSTOM_HEADERS" in said and "AMBIENT" not in said and "elsewhere" not in said      # names, never values
    go(w, price=GOOD, seconds=1 * H)
    (seen,) = w.provider.seen
    assert seen["headers"]["authorization"] == f"Bearer {TOKEN}" and "x-ambient" not in seen["headers"]
    assert seen["url"] == "https://api.anthropic.com/v1/messages" and stops(w) == NEW_STOP


def test_in_mock_mode_the_ai_library_is_never_loaded_and_no_variable_is_touched(tmp_path, monkeypatch):
    import os

    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", "X-Ambient: 1")
    w = wired(tmp_path, monkeypatch, mode="mock")
    assert "ANTHROPIC_CUSTOM_HEADERS" in os.environ and "ignored" not in "\n".join(w.notes) and w.provider.seen == []
