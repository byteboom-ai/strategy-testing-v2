"""One program at a time on the trade records, an account check that goes on while the bot runs, and a close-all that keeps at it.
Fake exchange, no network.

  * RUNNING.json: the program that works on the trade records says so and renews it every cycle. A second start, and close-all doing
    the work itself, do not begin while that note is fresh (three minutes). A bot whose note was written over sends nothing more.
  * While running: something on the account that Version 2 cannot match to its records, shown by two readings in a row, is handled like
    a limited start: no new trades until a person resumes, and its coin and side are not touched.
  * close-all without a running bot keeps trying for about ten minutes instead of one.
"""
import json
import time
from pathlib import Path

import pandas as pd
import pytest

from src.live import close_all as ca
from src.live import instance as inst
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_orders import H, T0, sig
from tests.test_s1_close_all import Cmd, world, writes
from tests.test_s1_limited_start import BTC, ETH, FRESH_ETH, UNKNOWN_ETH_ORDER, World
from tests.test_v2_database_isolation import script
from tests.test_v2_separation import EMPTY, reading

M = pd.Timedelta(minutes=1)
ROOT = Path(__file__).resolve().parents[1]


def note(state):
    return json.loads((state / inst.RUN_FILE).read_text())


# ====================================================================== the note
def test_the_note_says_who_works_on_the_records_and_counts_for_three_minutes(tmp_path):
    assert inst.runner(tmp_path) is None and inst.other_runner(tmp_path, "me") is None
    inst.mark_running(tmp_path, "bot", "me", now=1000.0)
    m = inst.runner(tmp_path)
    assert m["token"] == "me" and m["role"] == "bot" and m["beat"] == 1000.0 and isinstance(m["pid"], int)
    assert inst.other_runner(tmp_path, "me", now=1010.0) is None                                    # its own note is not "another program"
    assert inst.other_runner(tmp_path, "you", now=1010.0)["age"] == 10.0
    assert inst.other_runner(tmp_path, "you", now=1000.0 + inst.RUN_STALE_S - 1) is not None
    assert inst.other_runner(tmp_path, "you", now=1000.0 + inst.RUN_STALE_S) is None                # older than that: ended or hanging
    assert inst.other_runner(tmp_path, "you", now=900.0)["age"] == 0.0                              # a clock set back errs toward "somebody is there"
    assert inst.RUN_STALE_S == 180.0 and not list(tmp_path.glob("*.tmp"))


def test_only_its_own_note_is_taken_away(tmp_path):
    inst.mark_running(tmp_path, "bot", "me")
    inst.clear_running(tmp_path, "you")
    assert inst.runner(tmp_path)["token"] == "me"
    inst.clear_running(tmp_path, "me")
    assert inst.runner(tmp_path) is None
    inst.clear_running(tmp_path, "me")                                                              # nothing there: no error


def test_a_note_that_cannot_be_read_counts_as_somebodys(tmp_path):
    (tmp_path / inst.RUN_FILE).write_text("{half a no")
    m = inst.other_runner(tmp_path, "me")
    assert m is not None and m["role"] == "unknown" and m["age"] < 60
    (tmp_path / inst.RUN_FILE).write_text('{"token": "x"}')                                         # no time in it
    assert inst.other_runner(tmp_path, "me") is not None


def test_two_tokens_are_never_the_same():
    assert len({inst.new_run_token() for _ in range(200)}) == 200


# ====================================================================== a second start
def test_a_second_start_is_refused_while_another_program_reported_in_the_last_three_minutes(tmp_path, monkeypatch):
    rl = script("run_live", monkeypatch)
    assert rl.running_elsewhere(tmp_path) == ""                                                     # no note: start
    inst.mark_running(tmp_path, "close-all", "other", now=time.time() - 30)
    why = rl.running_elsewhere(tmp_path)
    assert "another Version 2 program (close-all, process" in why and "30 seconds ago" in why and "--take-over" in why and "Nothing was sent" in why
    assert "in 150 seconds" in why
    said = []
    assert rl.running_elsewhere(tmp_path, take_over=True, say=said.append) == "" and "Started anyway because of --take-over" in said[0]
    inst.mark_running(tmp_path, "bot", "other", now=time.time() - inst.RUN_STALE_S - 5)
    assert rl.running_elsewhere(tmp_path) == ""                                                     # an old note: that program has ended


def test_the_start_script_writes_its_note_only_after_every_check_and_takes_it_away_at_the_end():
    t = (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    main = t[t.index("def main() -> int:"):]
    assert main.index("running_elsewhere(s.state_dir, args.take_over)") < main.index("startup.check(") < main.index('mark_running(s.state_dir, "bot", token)')
    assert main.index("claim_state_dir(s.state_dir)") < main.index("running_elsewhere(")              # (a new folder is marked as Version 2's first)
    assert main.index('mark_running(s.state_dir, "bot", token)') < main.index("mon = Monitor(") and "run_token=token" in main
    assert "finally:\n        clear_running(s.state_dir, token)" in main and "token = None if args.once else new_run_token()" in main


# ====================================================================== the running bot
def bot(tmp_path, token="bot-1"):
    w = World(tmp_path)
    w.m.run_token = token
    return w


def test_a_monitor_without_a_token_keeps_no_note(tmp_path):
    w = World(tmp_path)
    assert w.m._owner() and w.m._owner() and not (tmp_path / "state" / inst.RUN_FILE).exists() and not w.m.displaced


def test_the_bot_renews_its_note_every_cycle(tmp_path):
    w = bot(tmp_path)
    assert w.m._owner()
    first = note(tmp_path / "state")
    assert first["token"] == "bot-1" and first["role"] == "bot" and first["instance"] == "v2"
    time.sleep(0.02)
    assert w.m._owner() and note(tmp_path / "state")["beat"] > first["beat"]


def test_a_bot_takes_over_an_old_note_at_its_first_cycle(tmp_path):
    w = bot(tmp_path)
    inst.mark_running(tmp_path / "state", "bot", "an earlier run", now=time.time() - 3600)
    assert w.m._owner() and note(tmp_path / "state")["token"] == "bot-1" and not w.m.displaced


def test_a_bot_whose_note_was_written_over_sends_nothing_more(tmp_path):
    w = bot(tmp_path)
    w.cycle(T0 + H, sig(fresh=False))
    assert w.m._owner()
    inst.mark_running(tmp_path / "state", "close-all", "the command")                               # the command began: this bot had given no sign
    n = len(w.fx.requests)
    assert not w.m._owner() and "another Version 2 program (close-all, process" in w.m.displaced and "stop it and start it again" in w.m.displaced
    assert note(tmp_path / "state")["token"] == "the command"                                       # the other program's note is left alone
    w.ex.legs["1:BTC"]["uncovered_since"] = time.time() - 30
    assert not w.m._watch_busy()
    w.m._watch_look()
    w.m._ai_act(T0 + 2 * H)
    assert len(w.fx.requests) == n
    snap = w.m.build_snapshot()
    row = next(c for c in snap["connections"] if c["name"] == "Trade records")
    assert row["status"] == "blocked" and "no orders of any kind" in row["detail"] and "took over the trade records" in snap["error"]
    assert any(e["kind"] == "displaced" for e in json.loads((tmp_path / "state" / "safety_events.json").read_text()))
    inst.clear_running(tmp_path / "state", "the command")                                           # the command has ended
    assert not w.m._owner() and not (tmp_path / "state" / inst.RUN_FILE).exists()                   # still stopped: its memory is older than the records


def test_the_cycle_asks_whether_it_still_owns_the_records_before_the_executor_and_before_close_all():
    t = (ROOT / "src" / "live" / "monitor.py").read_text(encoding="utf-8")
    cyc = t[t.index("    def cycle(self) -> None:"):t.index("    def snapshot(self) -> dict:")]
    assert cyc.index("if self._owner():") < cyc.index("self._executor_cycle(now, sigs, px, ok)") < cyc.index("self._owner() and self._close_all_tick(now)")
    assert cyc.count("_executor_cycle(") == 1 and cyc.count("_close_all_tick(") == 1
    look = t[t.index("    def _watch_look(self) -> None:"):t.index("    def reconcile_age(self)")]
    assert "if self._owner() and self._startup_ok():" in look


def test_a_note_that_cannot_be_written_does_not_stop_the_bot(tmp_path, monkeypatch):
    w = bot(tmp_path)
    monkeypatch.setattr(inst, "mark_running", lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    assert w.m._owner() and not w.m.displaced


# ====================================================================== close-all and the note
def test_close_all_hands_the_work_to_a_bot_that_reported_although_its_dashboard_does_not_answer(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g), len(fx.requests)
    inst.mark_running(tmp_path / "state", "bot", "the bot", now=time.time() - 40)
    assert c.run("--confirm", ca.PHRASE, "--wait", "0") == 1
    out = capsys.readouterr().out
    assert "reported in the last three minutes: it does the work at its next cycle" in out and "Handed to the running Version 2" in out
    assert len(fx.requests) == n and len(ex.legs) == 3 and g.halted() and ca.active(tmp_path / "state") is not None
    assert note(tmp_path / "state")["token"] == "the bot"


def test_close_all_does_not_work_beside_another_close_all(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g), len(fx.requests)
    inst.mark_running(tmp_path / "state", "close-all", "the first one", now=time.time() - 5)
    assert c.run("--confirm", ca.PHRASE) == 1
    out = capsys.readouterr().out
    assert "NOTHING WAS SENT: another Version 2 program (close-all, process" in out and "New trades stay halted" in out
    assert len(fx.requests) == n and len(ex.legs) == 3 and g.halted()["source"] == "manual"
    assert note(tmp_path / "state")["token"] == "the first one"


def test_close_all_works_when_the_last_note_is_old_and_leaves_none_behind(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    seen = []
    c = Cmd(tmp_path, monkeypatch, ex, fx, g, bot=None)
    c.bot = lambda i: seen.append(note(tmp_path / "state"))                                         # what the note says while the command works
    inst.mark_running(tmp_path / "state", "bot", "a bot that crashed", now=time.time() - 600)
    assert c.run("--confirm", ca.PHRASE) == 0 and "DONE" in capsys.readouterr().out
    assert seen and all(m["role"] == "close-all" and m["token"] != "a bot that crashed" for m in seen)
    assert not ex.legs and not (tmp_path / "state" / inst.RUN_FILE).exists()


def test_close_all_stops_when_another_program_writes_its_note_over_it(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    fx.reject_exit = True                                                                           # so that the work is not done at once
    c = Cmd(tmp_path, monkeypatch, ex, fx, g, bot=None)
    counts = []

    def meanwhile(i):
        if i == 2:
            inst.mark_running(tmp_path / "state", "bot", "started with --take-over")
            counts.append(len(fx.requests))

    c.bot = meanwhile
    assert c.run("--confirm", ca.PHRASE) == 1
    out = capsys.readouterr().out
    assert "STOPPED: another Version 2 program has taken over the trade records" in out and len(fx.requests) == counts[0]
    assert note(tmp_path / "state")["token"] == "started with --take-over" and c.pauses == 2       # the other program's note stays


def test_close_all_takes_its_note_away_also_when_it_fails(tmp_path, monkeypatch):
    ex, fx, g = world(tmp_path)
    c = Cmd(tmp_path, monkeypatch, ex, fx, g)
    monkeypatch.setattr(ca, "step", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("bug")))
    with pytest.raises(RuntimeError):
        c.run("--confirm", ca.PHRASE)
    assert not (tmp_path / "state" / inst.RUN_FILE).exists()


# ====================================================================== close-all keeps at it
def test_close_all_without_a_bot_keeps_trying_for_minutes_until_binance_takes_the_exits(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    fx.reject_exit = True
    c = Cmd(tmp_path, monkeypatch, ex, fx, g, bot=None)
    start = pd.Timestamp.now(tz="UTC")
    monkeypatch.setattr(c.m, "clock", lambda: start + pd.Timedelta(seconds=6 * c.pauses))           # every look is six seconds after the last

    def binance_recovers(i):
        if i == 40:                                                                                 # four minutes of refusals
            fx.reject_exit = False

    c.bot = binance_recovers
    assert c.run("--confirm", ca.PHRASE) == 0
    out = capsys.readouterr().out
    assert "DONE: Version 2 has no open trade" in out and not ex.legs and not fx.positions and 40 < c.pauses <= c.m.PASSES
    assert ca.read(tmp_path / "state")["status"] == "done" and c.m.PASSES == 100


def test_close_all_gives_up_after_its_passes_and_says_what_is_left(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    fx.reject_exit = True
    c = Cmd(tmp_path, monkeypatch, ex, fx, g)
    start = pd.Timestamp.now(tz="UTC")
    monkeypatch.setattr(c.m, "clock", lambda: start + pd.Timedelta(seconds=6 * c.pauses))
    assert c.run("--confirm", ca.PHRASE) == 1 and c.pauses == 100
    out = capsys.readouterr().out
    assert "DONE: Version 2 has no open trade" not in out and "NOT DONE: 3 trade(s)" in out and "stays on record as 'closing'" in out and len(ex.legs) == 3
    assert sum(1 for m, p, q in writes(fx) if m == "POST" and q.get("newClientOrderId", "").startswith("X")) < 60      # retried with pauses, not at every look


# ====================================================================== the account check while running
def passed(tmp_path):
    w = World(tmp_path, eth_trade=True)
    assert w.cycle(T0 + H, sig(fresh=False), sig(coin="ETH", sid=2, atr=30.0, fresh=False)).status == "ok" and not w.g.halted()
    return w


HOLD = (sig(fresh=False), sig(coin="ETH", sid=2, atr=30.0, fresh=False))


def test_something_unexplained_that_two_readings_show_freezes_its_side_and_halts_new_trades(tmp_path):
    w = passed(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER                                                                  # somebody places an order on ETH long by hand
    assert w.cycle(T0 + H + M, *HOLD).status == "ok" and not w.ex.frozen_sides                      # one reading proves nothing
    r = w.cycle(T0 + H + 2 * M, *HOLD)
    assert r.status == "limited" and r.frozen == {ETH} and w.startup.midrun and "found while running" in r.text and "web_1" in r.text
    h = w.g.halted()
    assert h["source"] == "startup" and h["reason"].startswith("account check: ") and w.ex.frozen_sides == {ETH}
    assert "the account check found things" in w.ex.entry_block
    row = next(c for c in w.m.build_snapshot()["connections"] if c["name"] == "Version 2 start-up check")
    assert row["status"] == "partial" and "ETHUSDT LONG" in row["detail"]


def test_the_frozen_side_is_not_touched_and_the_other_trade_is_closed_as_usual(tmp_path):
    w = passed(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    w.cycle(T0 + H + M, *HOLD)
    w.cycle(T0 + H + 2 * M, *HOLD)
    n = len(w.fx.requests)
    w.cycle(T0 + 24 * H + M, *HOLD)                                                                 # the time limit of both trades
    assert BTC not in w.fx.positions and w.ex.trades[-1]["reason"] == "time" and w.fx.positions[ETH] > 0
    assert w.ex.legs["2:ETH"]["state"] == "OPEN" and w.stops() == ["ETHUSDT"]                       # its stop on Binance still protects it
    assert not [q for m, p, q in w.fx.requests[n:] if m in ("POST", "DELETE") and q.get("symbol") == "ETHUSDT"]


def test_no_new_trade_is_opened_after_the_finding_also_when_a_person_resumes_while_the_cause_is_there(tmp_path):
    w = passed(tmp_path)
    w.acct.add = dict(open_orders=[dict(clientOrderId="web_9", symbol="XRPUSDT", positionSide="LONG")])
    w.cycle(T0 + H + M, *HOLD)
    w.cycle(T0 + H + 2 * M, *HOLD)
    w.g.resume()
    before = dict(w.fx.positions)
    w.cycle(T0 + 2 * H, *HOLD, sig(t=T0 + 2 * H, **FRESH_ETH))
    assert w.fx.positions == before and w.g.halted()["source"] == "startup"                         # halted again at once, and the entry is blocked


def test_when_the_unexplained_thing_is_gone_the_check_is_ok_again_and_the_halt_waits_for_a_person(tmp_path):
    w = passed(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    w.cycle(T0 + H + M, *HOLD)
    w.cycle(T0 + H + 2 * M, *HOLD)
    w.acct.add = {}
    r = w.cycle(T0 + H + 3 * M, *HOLD)
    assert r.status == "ok" and "are gone; new trades stay halted until a person resumes" in r.text and not w.ex.frozen_sides
    for i in range(8):
        w.cycle(T0 + H + (4 + i) * M, *HOLD)
    assert w.g.halted()["source"] == "startup"                                                      # no clean comparison clears it
    w.g.resume()
    w.acct.add = UNKNOWN_ETH_ORDER                                                                  # and it is found again when it comes back
    w.cycle(T0 + 2 * H, *HOLD)
    assert w.cycle(T0 + 2 * H + M, *HOLD).status == "limited"


def test_something_that_one_reading_shows_and_the_next_does_not_changes_nothing(tmp_path):
    w = passed(tmp_path)
    for i in range(6):                                                                              # there, gone, there, gone ...
        w.acct.add = UNKNOWN_ETH_ORDER if i % 2 == 0 else {}
        assert w.cycle(T0 + H + (1 + i) * M, *HOLD).status == "ok"
    assert not w.startup.midrun and not w.ex.frozen_sides and (w.g.halted() or {}).get("source") != "startup"


def test_a_reading_older_than_our_own_last_order_is_not_used_for_the_check(tmp_path):
    w = passed(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    w.acct.read_started = 1.0                                                                       # taken long before our last order
    w.ex.last_write = time.time()
    for i in range(3):
        assert w.cycle(T0 + H + (1 + i) * M, *HOLD).status == "ok"
    assert w.startup._doubt is None


# ---------------------------------------------------------------------- the check itself
def started(tmp_path):
    """A state folder whose first start passed on an empty account, and nothing of Version 2 open."""
    st = inst.StartupCheck(tmp_path)
    assert st.check(dict(EMPTY)).status == "ok"
    return st


def strange(stamp=None, **kw):
    e = dict(EMPTY, positions={ETH: 1.0}, **kw)
    return e if stamp is None else dict(e, read_started=stamp)


def test_the_same_reading_twice_is_not_two_readings(tmp_path):
    st = started(tmp_path)
    assert st.recheck(strange(10.0)).status == "ok" and st.recheck(strange(10.0)).status == "ok" and st.recheck(strange(10.0)).status == "ok"
    r = st.recheck(strange(40.0))
    assert r.status == "limited" and r.frozen == {ETH}


def test_two_readings_that_show_different_things_are_not_a_finding_yet(tmp_path):
    st = started(tmp_path)
    assert st.recheck(strange(10.0)).status == "ok"
    assert st.recheck(dict(EMPTY, positions={BTC: 1.0}, read_started=40.0)).status == "ok"          # another side: counted from here
    assert st.recheck(dict(EMPTY, positions={BTC: 2.0}, read_started=70.0)).frozen == {BTC}         # the same side again, whatever its size


def test_with_nothing_of_its_own_open_the_running_bot_is_limited_not_stopped(tmp_path):
    st = started(tmp_path)
    st.recheck(strange())
    assert st.recheck(strange()).status == "limited" and st.manages and not st.passed
    assert st.check(strange()).status == "limited"                                                  # (a start would refuse here; a running bot keeps looking)
    assert st.check(dict(EMPTY)).status == "ok" and st.midrun
    assert inst.StartupCheck(tmp_path).check(strange()).status == "refused"                         # the next start is as strict as before


def test_an_order_that_names_no_coin_freezes_every_side_while_running(tmp_path):
    w = World(tmp_path, eth_trade=True)
    st = inst.StartupCheck(tmp_path / "state")
    assert st.check(reading(w.fx)).status == "ok"
    odd = dict(reading(w.fx), open_orders=[dict(clientOrderId="x", symbol=None)])
    st.recheck(odd)
    r = st.recheck(odd)
    assert r.status == "limited" and r.frozen == {BTC, ETH}


def test_before_the_start_has_passed_the_running_check_does_nothing(tmp_path):
    st = inst.StartupCheck(tmp_path)
    assert st.recheck(strange()).status == "unreadable" and st.recheck(strange()).status == "unreadable" and not st.midrun
    w = World(tmp_path / "w")
    st = inst.StartupCheck(tmp_path / "w" / "state")
    lim = st.check(dict(reading(w.fx), **UNKNOWN_ETH_ORDER))
    assert lim.status == "limited" and st.recheck(strange()) is lim and not st.midrun


def test_a_failed_reading_and_unreadable_records_decide_nothing(tmp_path):
    w = World(tmp_path)
    st = inst.StartupCheck(tmp_path / "state")
    assert st.check(reading(w.fx)).status == "ok"
    bad = dict(reading(w.fx), **UNKNOWN_ETH_ORDER)
    st.recheck(bad)
    assert st.recheck(dict(bad, ok=False)).status == "ok" and st.recheck(None).status == "ok"
    legs = tmp_path / "state" / "demo_exec" / "exec_legs.json"
    text = legs.read_text()
    legs.write_text("{half")
    assert st.recheck(bad).status == "ok" and st.recheck(bad).status == "ok"                        # (the executor has its own handling of damaged records)
    legs.write_text(text)
    assert st.recheck(bad).status == "limited"                                                      # the earlier sighting still counts


def test_our_own_trades_and_orders_are_never_a_finding(tmp_path):
    w = passed(tmp_path)
    for i in range(5):
        assert w.cycle(T0 + H + (1 + i) * M, *HOLD).status == "ok"
    w.fx.positions[BTC] = 0.004                                                                     # LESS than recorded is not "unexplained" (a stop may have fired)
    for i in range(3):
        assert w.cycle(T0 + 2 * H + i * M, *HOLD).status == "ok"
    assert not w.startup.midrun
