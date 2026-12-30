"""close-all: a person's command to close every open trade of Version 2. Fake exchange, no network.

The rules these tests hold it to:
  * new trades are halted first, and the halt stays;
  * each trade is closed for its own recorded quantity, also when several strategies share one Binance position;
  * nothing Version 2 has no record of is touched: it is listed;
  * a coin and side that holds something unexplained is not closed by the program: it is listed for a person;
  * "done" is said only after the account was read again and nothing of ours is left; a partial fill or a Binance error is not "done";
  * running it twice sends nothing twice;
  * with execution off, without the typed words, or with an unreadable account, nothing is sent.
"""
import json
from pathlib import Path

import pandas as pd
import pytest

from src.live import close_all as ca
from src.live import executor as exm
from src.live import instance as inst
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_exit_recovery import POS, SEC, T4
from tests.test_live_orders import ALGO, ORDER, T0, open_trade, rig, sig
from tests.test_s1_limited_start import BOTH, BTC, ETH, PROD, UNKNOWN_ETH_ORDER, World
from tests.test_v2_database_isolation import script
from tests.test_v2_separation import reading

M = pd.Timedelta(minutes=1)
ROOT = Path(__file__).resolve().parents[1]
PX = {"BTC": 45000.0, "ETH": 3000.0}
THEIRS = ("ETHUSDT", "SHORT")                                   # a position somebody else holds on the same demo account


def world(tmp_path):
    """Version 2 holds three trades: strategies 1 and 2 share one BTC long position, strategy 3 holds ETH long."""
    ex, fx, g = rig(tmp_path, folder="state/demo_exec", symbols=BOTH)
    ex.step(T0, [sig(sid=1), sig(sid=2, w=0.5), sig(coin="ETH", sid=3, atr=30.0)], PX, {}, prices_ok=True)
    assert sorted(ex.legs) == ["1:BTC", "2:BTC", "3:ETH"] and not g.halted()
    return ex, fx, g


def somebody_elses(fx):
    fx.positions[THEIRS] = 0.5
    fx.algos["web_77"] = dict(symbol="ETHUSDT", positionSide="SHORT", algoStatus="NEW", quantity="0.5", triggerPrice="3300", algoId=77)


def writes(fx, since=0):
    return [(m, p, q) for m, p, q in fx.requests[since:] if m in ("POST", "DELETE")]


def sold(fx):
    """What our exit orders really sold, by trade: {'1BTCUSDT': quantity}."""
    out = {}
    for cid, o in fx.orders.items():
        if cid.startswith("X"):
            k = cid.split("-")[1] + next(q["symbol"] for m, p, q in fx.requests if q.get("newClientOrderId") == cid)
            out[k] = round(out.get(k, 0.0) + float(o["executedQty"]), 8)
    return out


# ====================================================================== what it closes, and what it never touches
def test_every_trade_is_closed_for_its_own_quantity_and_nothing_else_on_the_account_is_touched(tmp_path):
    ex, fx, g = world(tmp_path)
    own = {k.replace(":", "") + "USDT": float(v["qty"]) for k, v in ex.legs.items()}
    somebody_elses(fx)
    n = len(fx.requests)
    ca.step(ex, g, T0 + M, PX)
    assert sold(fx) == pytest.approx(own)                                                            # each its own quantity, of the shared position too
    assert all((q.get("clientAlgoId") or q.get("newClientOrderId")).endswith("-V2") for _, _, q in writes(fx, n))        # only orders of our own
    assert fx.positions == {THEIRS: 0.5} and fx.algos["web_77"]["algoStatus"] == "NEW"               # theirs: exactly as it was
    assert not ex.legs and [t["reason"] for t in ex.trades] == ["manual"] * 3 and not ex.book.positions
    assert g.halted()["source"] == "manual" and "close-all" in g.halted()["reason"]
    rep = ca.survey(ex, reading(fx))
    assert rep["status"] == "done" and rep["text"].startswith("DONE") and not rep["left"] and not rep["our_orders"]
    assert len(rep["not_ours"]) == 2 and any("ETHUSDT SHORT" in x for x in rep["not_ours"]) and any("web_77" in x for x in rep["not_ours"])
    assert "Not Version 2's" in "\n".join(ca.lines(rep))


def test_new_trades_are_halted_before_the_first_order_is_sent(tmp_path):
    ex, fx, g = world(tmp_path)
    seen = []
    fx.before = lambda req: seen.append(bool(g.halted()))
    ca.step(ex, g, T0 + M, PX)
    assert seen and all(seen)
    assert not ex.legs and g.halted()["source"] == "manual"


def test_a_coin_and_side_that_holds_something_unexplained_is_not_closed_and_is_listed_for_a_person(tmp_path):
    ex, fx, g = world(tmp_path)
    fx.positions[BTC] = round(fx.positions[BTC] + 0.01, 8)                                           # more BTC long than our two trades own
    ex.frozen_sides = {BTC}                                                                          # (what the start-up check then sets)
    n = len(fx.requests)
    ca.step(ex, g, T0 + M, PX)
    assert sorted(ex.legs) == ["1:BTC", "2:BTC"] and all(g_["state"] == "OPEN" and g_["protect"]["S"] == "NEW" for g_ in ex.legs.values())
    assert writes(fx, n) and all(q["symbol"] == "ETHUSDT" for _, _, q in writes(fx, n))               # the ETH trade is closed, BTC is not touched
    rep = ca.survey(ex, reading(fx))
    assert rep["status"] == "working" and [m["key"] for m in rep["left_alone"]] == ["1:BTC", "2:BTC"] and not rep["left"]
    assert not rep["our_orders"]                                                                     # their two stops stay, and are not called leftovers
    assert any("BTCUSDT LONG" in x for x in rep["not_ours"])
    text = "\n".join(ca.lines(rep))
    assert text.startswith("NOT DONE") and text.count("   NOT closed: ") == 2 and "a person must close them" in text and "stop-loss on Binance protects it" in text


# ====================================================================== not done until Binance shows it
def test_an_exit_that_fills_only_in_part_is_not_done_the_rest_is_closed_later_and_never_more_than_the_trade(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    qty = float(ex.legs["1:BTC"]["qty"])
    fx.exit_partial = 0.5
    ca.step(ex, g, T4, PX)
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "CLOSING" and 0 < fx.positions[POS] < qty
    rep = ca.survey(ex, reading(fx))
    assert rep["status"] == "working" and rep["left"][0]["key"] == "1:BTC" and rep["left"][0]["state"] == "CLOSING" and "still closing" in "\n".join(ca.lines(rep))
    ca.step(ex, g, T4 + SEC(16), PX)                                                                 # the executor's own retry time
    assert not fx.positions and not ex.legs and sold(fx) == pytest.approx({"1BTCUSDT": qty})
    assert ca.survey(ex, reading(fx))["status"] == "done"


def test_a_binance_error_is_not_done_the_trade_keeps_a_stop_and_the_next_pass_closes_it(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    qty = float(ex.legs["1:BTC"]["qty"])
    fx.reject_exit_count = 1
    ca.step(ex, g, T4, PX)
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "CLOSING" and fx.positions[POS] == pytest.approx(qty) and leg["protect"]["S"] == "NEW"       # refused: protected again
    assert ca.survey(ex, reading(fx))["status"] == "working"
    ca.step(ex, g, T4 + SEC(16), PX)
    assert not fx.positions and not ex.legs and ca.survey(ex, reading(fx))["status"] == "done"


def test_it_is_not_called_done_when_the_account_cannot_be_read_or_the_reading_is_older_than_the_last_order(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ca.step(ex, g, T4, PX)
    assert not ex.legs
    rep = ca.survey(ex, dict(ok=False, error="timed out"))
    assert rep["status"] == "unknown" and rep["text"].startswith("NOT CONFIRMED") and "timed out" in rep["text"]
    rep = ca.survey(ex, reading(fx, read_started=ex.last_write - 1))
    assert rep["status"] == "unknown" and "older than the last order" in rep["text"]
    assert ca.survey(ex, reading(fx, read_started=ex.last_write + exm.SETTLE_SECONDS + 1))["status"] == "done"


def test_an_order_of_ours_that_is_still_on_binance_means_not_done(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ca.step(ex, g, T4, PX)
    fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] = "NEW"                                          # as if its cancel had been lost
    rep = ca.survey(ex, reading(fx))
    assert rep["status"] == "working" and "S-1-BTC-L-26122210-V2" in rep["our_orders"][0] and not rep["not_ours"]


def test_running_it_twice_sends_nothing_twice(tmp_path):
    ex, fx, g = world(tmp_path)
    fx.reject_exit_count = 1                                                                         # one of the three exits is refused once
    ca.step(ex, g, T0 + M, PX)
    assert len(ex.legs) == 1
    n = len(writes(fx))
    ca.step(ex, g, T0 + M + SEC(2), PX)                                                              # again at once: inside the retry time
    assert len(writes(fx)) == n
    ca.step(ex, g, T0 + M + SEC(20), PX)
    assert not ex.legs and not {k: v for k, v in fx.positions.items() if v}
    n = len(fx.requests)
    ca.step(ex, g, T0 + 5 * M, PX)                                                                   # everything is closed: nothing at all is sent
    assert not writes(fx, n) and ca.survey(ex, reading(fx))["status"] == "done" and len(ex.trades) == 3


def test_only_the_close_all_command_uses_the_books_close_by_a_person_and_it_never_uses_the_ai_exit():
    src = ROOT / "src" / "live"
    assert sorted(f.name for f in src.glob("*.py") if "close_by_person(" in f.read_text(encoding="utf-8")) == ["book.py", "close_all.py"]
    text = (src / "close_all.py").read_text(encoding="utf-8")
    assert "close_by_decision" not in text and "replace_stop" not in text and "ai_actions" not in text


# ====================================================================== the request file
def test_the_request_is_written_once_kept_while_it_is_worked_on_and_ends_by_itself(tmp_path):
    ex, fx, g = world(tmp_path)
    state = tmp_path / "state"
    assert ca.read(state) is None and ca.active(state) is None
    a = ca.ask(state, T0)
    assert ca.ask(state, T0 + M)["id"] == a["id"] and a["status"] == "requested"                     # asking twice asks once
    r = ca.answer(state, a, dict(status="unknown", text="x"), T0 + M)
    assert r["status"] == "working" and ca.active(state)["passes"] == 1
    r = ca.answer(state, r, dict(status="working", text="x"), T0 + pd.Timedelta(minutes=ca.ACTIVE_MINUTES))
    assert r["status"] == "not_done" and ca.active(state) is None and r["finished_at"]                # its time is over: it stops acting
    b = ca.ask(state, T0 + 20 * M)
    assert b["id"] != a["id"] and ca.withdraw(state, "test")["status"] == "withdrawn" and ca.active(state) is None and ca.withdraw(state, "again") is None
    (state / ca.REQUEST_FILE).write_text("{ broken")
    assert ca.read(state) is None and ca.active(state) is None                                       # a damaged request closes nothing
    (state / ca.REQUEST_FILE).write_text(json.dumps(dict(status="go", id="1")))
    assert ca.active(state) is None


def test_the_request_file_is_only_ever_written_inside_version_2s_own_folder(tmp_path):
    (tmp_path / "v1" / "demo_exec").mkdir(parents=True)
    with pytest.raises(inst.NotOurState):
        ca.ask(tmp_path / "v1", T0)
    assert not (tmp_path / "v1" / ca.REQUEST_FILE).exists()


# ====================================================================== a running Version 2 does the work at its next cycle
def test_a_running_bot_halts_closes_everything_and_answers_done(tmp_path):
    w = World(tmp_path, eth_trade=True)
    w.m.clock = lambda: T0 + 5 * M
    assert w.cycle(T0 + M).status == "ok" and len(w.ex.legs) == 2
    w.m._close_all_tick(T0 + M)
    assert len(w.ex.legs) == 2 and not w.g.halted()                                                  # no request: nothing happens
    req = ca.ask(tmp_path / "state", T0 + M)
    w.cycle(T0 + 2 * M)
    w.m._close_all_tick(T0 + 2 * M)
    r = ca.read(tmp_path / "state")
    assert r["id"] == req["id"] and r["status"] == "done" and r["report"]["text"].startswith("DONE") and r["finished_at"]
    assert not w.ex.legs and not w.fx.positions and w.g.halted()["source"] == "manual"
    row = next(c for c in w.m.build_snapshot()["connections"] if c["name"] == "Close-all")
    assert row["status"] == "connected" and "DONE" in row["detail"]
    n = len(w.fx.requests)
    w.m._close_all_tick(T0 + 3 * M)                                                                  # finished: not acted on again
    assert len(w.fx.requests) == n


def test_a_running_bot_leaves_a_frozen_side_alone_says_so_and_the_request_ends_as_not_done(tmp_path):
    w = World(tmp_path, eth_trade=True)
    w.acct.add = UNKNOWN_ETH_ORDER                                                                   # an order on ETH long that V2 never placed
    w.m.clock = lambda: T0 + 5 * M
    assert w.cycle(T0 + M).status == "limited"
    ca.ask(tmp_path / "state", T0 + M)
    w.m._close_all_tick(T0 + 2 * M)
    r = ca.read(tmp_path / "state")
    assert r["status"] == "working" and sorted(w.ex.legs) == ["2:ETH"] and w.ex.legs["2:ETH"]["state"] == "OPEN"
    assert [m["key"] for m in r["report"]["left_alone"]] == ["2:ETH"] and any("web_1" in x for x in r["report"]["not_ours"])
    assert next(c for c in w.m.build_snapshot()["connections"] if c["name"] == "Close-all")["status"] == "partial"
    w.m._close_all_tick(T0 + pd.Timedelta(minutes=ca.ACTIVE_MINUTES + 2))
    assert ca.read(tmp_path / "state")["status"] == "not_done" and w.ex.legs["2:ETH"]["state"] == "OPEN"
    w.m.clock = lambda: T0 + pd.Timedelta(minutes=30)
    row = next(c for c in w.m.build_snapshot()["connections"] if c["name"] == "Close-all")
    assert row["status"] == "blocked" and "NOT DONE" in row["detail"]


def test_a_bot_with_execution_off_halts_sends_nothing_and_says_what_is_open(tmp_path):
    ex, fx, g = open_trade(tmp_path, folder="state/demo_exec")
    n = len(fx.requests)
    m = Monitor(settings(execution_mode="off", state_dir=tmp_path / "state"), feed=_NoFeed(), safety=g)
    ca.ask(tmp_path / "state", T0)
    m._close_all_tick(T0 + M)
    r = ca.read(tmp_path / "state")
    assert r["status"] == "blocked" and "execution mode is 'off'" in r["report"]["text"] and r["report"]["open_on_record"] == ["Trend following BTC long"]
    assert g.halted() and len(fx.requests) == n and "open on record: Trend following BTC long" in "\n".join(ca.lines(r["report"]))


def test_a_bot_whose_start_up_check_refused_sends_nothing(tmp_path):
    w = World(tmp_path)
    w.acct.ok = False
    assert w.cycle(T0 + M).status == "unreadable"
    n = len(w.fx.requests)
    ca.ask(tmp_path / "state", T0 + M)
    w.m._close_all_tick(T0 + 2 * M)
    r = ca.read(tmp_path / "state")
    assert r["status"] == "blocked" and "start-up check" in r["report"]["text"] and len(w.fx.requests) == n and w.g.halted()


# ====================================================================== the command
class Cmd:
    """scripts/emergency_stop.py close-all, with the fake exchange behind it and no running bot (unless `bot` is given)."""

    def __init__(self, tmp_path, monkeypatch, ex, fx, g, bot=None, mode="demo"):
        self.m, self.fx, self.ex, self.g, self.pauses = script("emergency_stop", monkeypatch), fx, ex, g, 0
        self.s = settings(execution_mode=mode, state_dir=tmp_path / "state")
        self.read_ok = True
        monkeypatch.setattr(self.m, "bot_answers", lambda s: bot is not None)
        monkeypatch.setattr(self.m, "build", lambda s, g_: (ex, self.reader))
        monkeypatch.setattr(self.m, "pause", self.pause)
        monkeypatch.setattr(exm, "SETTLE_SECONDS", 0.0)
        self.bot = bot

    def reader(self):
        return reading(self.fx) if self.read_ok else dict(ok=False, error="timed out")

    def pause(self, seconds):
        self.pauses += 1
        if self.bot is not None:
            self.bot(self.pauses)

    def run(self, *argv, typed=None):
        return self.m.close_all(self.s, self.g, list(argv), ask=lambda prompt: typed if typed is not None else "")


def test_the_command_without_the_typed_words_halts_nothing_and_sends_nothing(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g), len(fx.requests)
    for typed in ("", "yes", "close all", "CLOSE"):
        assert c.run(typed=typed) == 1
    assert c.run("--confirm", "CLOSEALL") == 1 and c.run("--confirm") == 1
    out = capsys.readouterr().out
    assert "Not confirmed. Nothing was halted and nothing was sent." in out and "Open trades on record: 3" in out
    assert not g.halted() and len(fx.requests) == n and len(ex.legs) == 3 and ca.read(tmp_path / "state") is None


def test_the_command_with_execution_off_sends_nothing_and_says_what_is_open(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g, mode="off"), len(fx.requests)
    assert c.run("--confirm", ca.PHRASE) == 2
    out = capsys.readouterr().out
    assert "NOTHING WAS SENT. Execution mode is 'off'" in out and out.count("open on record:") == 3 and "a person's decision" in out
    assert not g.halted() and len(fx.requests) == n and len(ex.legs) == 3


def test_the_command_closes_everything_itself_says_done_only_then_and_a_second_run_sends_nothing(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    somebody_elses(fx)
    c = Cmd(tmp_path, monkeypatch, ex, fx, g)
    assert c.run(typed=ca.PHRASE) == 0
    out = capsys.readouterr().out
    assert "this command does the work itself" in out and "New trades are halted." in out and "DONE: Version 2 has no open trade" in out
    assert "Not Version 2's" in out and "ETHUSDT SHORT" in out and "web_77" in out
    assert not ex.legs and fx.positions == {THEIRS: 0.5} and fx.algos["web_77"]["algoStatus"] == "NEW" and g.halted()["source"] == "manual"
    assert ca.read(tmp_path / "state")["status"] == "done"
    n = len(writes(fx))
    assert c.run("--confirm", ca.PHRASE) == 0 and len(writes(fx)) == n and "DONE" in capsys.readouterr().out


def test_the_command_cancels_a_stop_of_ours_that_no_trade_needs_before_it_says_done(tmp_path, monkeypatch, capsys):
    ex, fx, g = open_trade(tmp_path, folder="state/demo_exec")
    first, route, once = ex.legs["1:BTC"]["ids"]["S"], fx._route, []

    def keeps_the_stop(m, p, q):                                                                     # Binance said "cancelled", and after the exit the stop is on its list again
        resp = route(m, p, q)
        if (m, p) == ("POST", ORDER) and not once:
            once.append(1)
            fx.algos[first]["algoStatus"] = "NEW"
        return resp

    monkeypatch.setattr(fx, "_route", keeps_the_stop)
    c = Cmd(tmp_path, monkeypatch, ex, fx, g)
    assert c.run(typed=ca.PHRASE) == 0
    out = capsys.readouterr().out
    assert "1 order(s) of Version 2 still on Binance that no open trade needs" in out and "(looking again)" in out and "\nDONE: " in out
    assert fx.algos[first]["algoStatus"] == "CANCELED" and not ex.legs and not fx.positions and c.pauses == 2


def test_the_command_does_not_close_a_frozen_side_and_ends_with_not_done(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    fx.positions[BTC] = round(fx.positions[BTC] + 0.01, 8)                                           # somebody added to the BTC long position
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g), len(fx.requests)
    assert c.run(typed=ca.PHRASE) == 1
    out = capsys.readouterr().out
    assert sorted(ex.legs) == ["1:BTC", "2:BTC"] and all(q["symbol"] == "ETHUSDT" for _, _, q in writes(fx, n)) and writes(fx, n)
    assert out.count("   NOT closed: ") == 2 and "Not Version 2's" in out and "BTCUSDT LONG" in out and "\nDONE: " not in out and "(looking again)" not in out and c.pauses == 1
    assert ca.read(tmp_path / "state")["status"] == "working" and g.halted()


def test_the_command_with_an_unreadable_account_sends_nothing_and_says_so(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g), len(fx.requests)
    c.read_ok = False
    assert c.run(typed=ca.PHRASE) == 2
    out = capsys.readouterr().out
    assert "NOTHING WAS SENT: the demo account could not be read" in out and out.count("open on record:") == 3
    assert len(fx.requests) == n and len(ex.legs) == 3 and g.halted()                                # halted all the same


def test_the_command_hands_the_work_to_a_running_bot_and_reports_what_the_bot_found(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, eth_trade=True)
    assert w.cycle(T0 + M).status == "ok"

    def bot(i):                                                                                      # the bot's next cycle, while the command waits
        w.cycle(T0 + (1 + i) * M)
        w.m._close_all_tick(T0 + (1 + i) * M)

    c = Cmd(tmp_path, monkeypatch, None, w.fx, w.g, bot=bot)
    assert c.run(typed=ca.PHRASE) == 0
    out = capsys.readouterr().out
    assert "it does the work at its next cycle" in out and "Handed to the running Version 2" in out and "DONE" in out
    assert not w.ex.legs and not w.fx.positions and c.pauses == 1


def test_the_command_says_not_confirmed_when_the_running_bot_does_not_answer(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    c, n = Cmd(tmp_path, monkeypatch, ex, fx, g, bot=lambda i: None), len(fx.requests)
    assert c.run("--confirm", ca.PHRASE, "--wait", "0") == 1
    out = capsys.readouterr().out
    assert "did not answer within 0 seconds. Nothing is known to be closed." in out and "DONE" not in out
    assert len(fx.requests) == n and ca.active(tmp_path / "state")["status"] == "requested" and g.halted()
    assert c.run("--withdraw") == 0 and ca.active(tmp_path / "state") is None and "was ended" in capsys.readouterr().out


def test_resume_ends_a_close_all_that_is_not_finished(tmp_path, monkeypatch, capsys):
    ex, fx, g = world(tmp_path)
    ca.ask(tmp_path / "state", T0)
    monkeypatch.setenv("V2_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("V2_BINANCE_TRADING_MODE", "demo")
    m = script("emergency_stop", monkeypatch)
    assert m.main(["status"]) == 0 and "last close-all: requested" in capsys.readouterr().out
    assert m.main(["resume", "--yes"]) == 0
    assert "it was ended by this resume" in capsys.readouterr().out and ca.active(tmp_path / "state") is None and ca.read(tmp_path / "state")["status"] == "withdrawn"
