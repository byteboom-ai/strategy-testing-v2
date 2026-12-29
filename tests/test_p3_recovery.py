"""Phase 3 records after a crash, a damaged file or a lost file. What can be proven is restored; what cannot is labelled, never invented."""
import json

import pandas as pd
import pytest

from src.live import tracking as tk
from src.live import triggers as tg
from tests.p3_helpers import FILL, H, MIN, SEC, T1, TID, Minutes, manager, minutes, px, records, reasons, trade


class Crash(BaseException):
    """The program ends at this very moment."""


def state(tmp_path):
    return tmp_path / "state"


def look(m, now, price, t=None):
    m.step(now, [t or trade(sl=90.0)], px(price), True, None)
    return m.store.trades[TID]


def ids(tmp_path):
    return [r["id"].split(":", 1)[1] for r in records(tmp_path)]


def die_at(monkeypatch, name, nth=1, after=False):
    """End the program at the nth call of Store.<name> (after=True: that call still completes). A dead program writes nothing more:
    from then on every save and every log line fails too, until undo() starts 'a new program'."""
    real, n, dead = {k: getattr(tk.Store, k) for k in ("save", "append")}, [0], []

    def wrap(k):
        def f(self, *a, **kw):
            if dead:
                raise Crash
            n[0] += k == name
            if k == name and n[0] == nth and not after:
                dead.append(1)
                raise Crash
            out = real[k](self, *a, **kw)
            if k == name and n[0] == nth and after:
                dead.append(1)
                raise Crash
            return out
        return f
    for k in real:
        monkeypatch.setattr(tk.Store, k, wrap(k))
    return lambda: [monkeypatch.setattr(tk.Store, k, v) for k, v in real.items()]


# ====================================================================== a crash between the three steps of a milestone
@pytest.mark.parametrize("where, after", [("save", False), ("save", True), ("append", False), ("append", True)],
                         ids=["before step 1", "after step 1", "before the log line", "after the log line"])
def test_a_crash_at_any_step_of_a_milestone_gives_exactly_one_record(tmp_path, monkeypatch, where, after):
    m = manager(tmp_path)
    look(m, T1, 100.2)
    undo = die_at(monkeypatch, where, after=after)
    with pytest.raises(Crash):
        look(m, T1 + 20 * SEC, 101.2)
    undo()
    m2 = manager(tmp_path)                                  # the program starts again; the price has fallen back under +1%
    look(m2, T1 + 40 * SEC, 100.5)
    saved = not (where == "save" and not after)             # died before anything reached the disk: that one sighting is gone (no candle here to show it)
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == (["M1"] if saved else [])
    assert reasons(tmp_path) == ([["M1"]] if saved else [])
    look(m2, T1 + 60 * SEC, 101.3)
    look(m2, T1 + 80 * SEC, 101.3)
    assert [r["milestone"] for r in records(tmp_path, "milestone")] == ["M1"] and reasons(tmp_path) == [["M1"]]
    assert m2.store.trades[TID]["milestones"]["M1"]["state"] == "logged" and not m2.store.trades[TID]["pending"]


def test_a_sighting_lost_in_a_crash_is_found_again_by_the_minute_candle_as_possible(tmp_path, monkeypatch):
    f = Minutes(minutes({FILL.floor("1min") + MIN: (101.25, 100.1)}))
    m = manager(tmp_path, f)
    look(m, T1, 100.2)
    undo = die_at(monkeypatch, "save")
    with pytest.raises(Crash):
        look(m, T1 + 20 * SEC, 101.2)
    undo()
    look(manager(tmp_path, f), FILL.floor("1min") + 2 * MIN + SEC, 100.5)
    (r,) = records(tmp_path, "milestone")
    assert r["milestone"] == "M1" and r["evidence"] == "possible" and "price" not in r


def test_the_log_refuses_a_second_record_with_the_same_id(tmp_path):
    s = tk.Store(state(tmp_path))
    assert s.append(dict(id="a:M1", kind="milestone", n=1)) is True and s.append(dict(id="a:M1", kind="milestone", n=2)) is False
    assert tk.Store(state(tmp_path)).append(dict(id="a:M1", kind="milestone", n=3)) is False          # also after a restart
    assert [(r["id"], r["n"]) for r in records(tmp_path)] == [("a:M1", 1)]


def test_a_crash_right_after_a_trigger_was_written_does_not_write_it_twice(tmp_path, monkeypatch):
    m = manager(tmp_path)
    look(m, T1, 100.2)
    undo = die_at(monkeypatch, "append", nth=2, after=True)           # 1st line: the milestone, 2nd line: the trigger; then the state is never saved
    with pytest.raises(Crash):
        look(m, T1 + 20 * SEC, 101.2)
    undo()
    m2 = manager(tmp_path)
    st = look(m2, T1 + 40 * SEC, 101.2)
    assert ids(tmp_path) == ["M1", "T1"] and st["seq"] == 2 and st["pending"] == [] and st["last_trigger_at"] == (T1 + 20 * SEC).isoformat()
    look(m2, T1 + 2 * MIN, 102.2)                                     # inside the cooldown that the written trigger started
    look(m2, T1 + 16 * MIN, 102.2)
    assert ids(tmp_path) == ["M1", "T1", "M2", "T2"]


def test_a_restart_changes_nothing(tmp_path):
    m = manager(tmp_path, cooldown_minutes=0)
    look(m, T1, 101.2)
    look(m, T1 + 20 * SEC, 100.0)
    before, files = json.loads((state(tmp_path) / tk.STATE_FILE).read_text()), len(records(tmp_path))
    m2 = manager(tmp_path, cooldown_minutes=0)
    assert m2.warnings == [] and m2.store.trades == before["trades"] and not m2.store.state_lost and not m2.store.log_missing
    st = look(m2, T1 + 40 * SEC, 100.0)
    assert len(records(tmp_path)) == files and st["best_observed"] == 101.2 and st["rebuilt"] is False


# ====================================================================== manage.json damaged or missing
@pytest.mark.parametrize("damage", ["half", "garbage", "missing", "wrong shape"])
def test_manage_json_damaged_the_backup_is_used_and_the_log_fills_the_gap(tmp_path, damage):
    m = manager(tmp_path)
    look(m, T1, 100.2)
    look(m, T1 + 20 * SEC, 101.2)                                     # M1 + trigger 1. The backup is one save older than the main file
    p = state(tmp_path) / tk.STATE_FILE
    good = p.read_bytes()
    if damage == "missing":
        p.unlink()
    else:
        p.write_bytes({"half": good[: len(good) // 2], "garbage": b"\x00\xff not json", "wrong shape": b'{"trades": [1, 2]}'}[damage])
    m2 = manager(tmp_path)
    assert not m2.store.state_lost and any("backup" in w for w in m2.warnings)
    assert (damage == "missing") or (state(tmp_path) / (tk.STATE_FILE + ".damaged")).exists()          # the damaged file is kept, not thrown away
    st = m2.store.trades[TID]
    assert st["milestones"]["M1"]["state"] == "logged" and st["seq"] == 2 and st["pending"] == []       # taken from the log, not guessed
    look(m2, T1 + 40 * SEC, 101.3)
    look(m2, T1 + 16 * MIN, 101.3)
    assert ids(tmp_path) == ["M1", "T1"] and st["rebuilt"] is False


def test_manage_json_and_backup_gone_log_intact_milestones_are_restored_exactly_the_best_price_is_approximate(tmp_path):
    f = Minutes(minutes({FILL.floor("1min") + k * MIN: (100.0 + 0.5 * k, 99.9 + 0.5 * k) for k in range(1, 6)}))      # up to 102.5 in the candles
    m = manager(tmp_path, f)
    look(m, T1, 100.2)
    look(m, T1 + 20 * SEC, 101.2)
    for n in (tk.STATE_FILE, tk.BACKUP_FILE):
        (state(tmp_path) / n).unlink()
    later = FILL + 30 * MIN
    m2 = manager(tmp_path, f)
    assert m2.store.state_lost and not m2.store.log_missing
    st = look(m2, later, 100.8)
    assert st["rebuilt"] is True and st["unknown_history"] is False and any("rebuilt" in w for w in m2.warnings)
    assert st["milestones"]["M1"] == dict(evidence="observed", at=(T1 + 20 * SEC).isoformat(), price=101.2, profit=pytest.approx(0.012), state="logged")
    assert st["best_observed"] == 100.8 and st["max_profit_observed"] == pytest.approx(0.008)          # only what was watched since the restart
    assert st["candle_extreme"] == 102.5                                                               # the rest comes from candles and says so
    new = records(tmp_path, "milestone")[1]
    assert new["milestone"] == "M2" and new["evidence"] == "possible" and "label" not in new          # the log is intact: this one was truly never recorded
    assert ids(tmp_path) == ["M1", "T1", "M2", "T2"] and reasons(tmp_path)[1] == ["M2"]                # M1 was in trigger 1: it is not sent again
    g = records(tmp_path, "trigger")[1]
    assert g["picture"]["rebuilt"] is True and g["picture"]["observed"]["watched_since"] == later.isoformat() and g["picture"]["label"] is None


def test_state_lost_and_a_logged_milestone_that_no_trigger_carried_is_queued_again(tmp_path):
    m = manager(tmp_path)
    look(m, T1, 101.2)                                                # M1 + trigger 1
    look(m, T1 + 2 * MIN, 102.2)                                      # M2 logged, waiting for the cooldown
    for n in (tk.STATE_FILE, tk.BACKUP_FILE):
        (state(tmp_path) / n).unlink()
    m2 = manager(tmp_path)
    look(m2, T1 + 20 * MIN, 101.0)
    assert ids(tmp_path) == ["M1", "T1", "M2", "T2"] and reasons(tmp_path) == [["M1"], ["M2"]]         # delayed, not dropped, not doubled


# ====================================================================== triggers.jsonl damaged or missing
def test_a_half_written_last_line_is_skipped_kept_and_written_after(tmp_path):
    m = manager(tmp_path, cooldown_minutes=0)
    look(m, T1, 101.2)
    p = state(tmp_path) / tk.LOG_FILE
    whole = p.read_bytes()
    assert whole.count(b"\n") == 2
    torn = whole[: whole.rindex(b'{"id"') + 40]                       # the trigger line stops in the middle, without a line end
    p.write_bytes(torn)
    m2 = manager(tmp_path, cooldown_minutes=0)
    assert any("cannot be read" in w and "skipped" in w for w in m2.warnings) and not m2.store.log_missing
    assert (state(tmp_path) / tk.DAMAGED_FILE).read_bytes().strip() == torn.split(b"\n")[1]
    look(m2, T1 + 20 * SEC, 102.2)
    raw = p.read_bytes()
    assert raw.startswith(torn + b"\n") and ids(tmp_path) == ["M1", "M2", "T2"]      # the broken line is still there; new lines start on their own line
    manager(tmp_path)                                                 # reading it a second time does not copy the broken line again
    assert (state(tmp_path) / tk.DAMAGED_FILE).read_bytes().count(b"\n") == 1


def test_a_lost_trigger_line_is_not_reinvented(tmp_path):
    m = manager(tmp_path, cooldown_minutes=0)
    look(m, T1, 101.2)
    p = state(tmp_path) / tk.LOG_FILE
    p.write_bytes(p.read_bytes().split(b"\n")[0] + b"\n" + b'{"id": "x", "kind": "trig')          # trigger 1 is unreadable; manage.json says it was written
    m2 = manager(tmp_path, cooldown_minutes=0)
    st = look(m2, T1 + 20 * SEC, 101.3)
    assert st["seq"] == 2 and ids(tmp_path) == ["M1"]


def test_log_missing_state_intact_milestones_are_not_logged_again(tmp_path):
    m = manager(tmp_path, cooldown_minutes=0)
    look(m, T1, 101.2)
    (state(tmp_path) / tk.LOG_FILE).unlink()
    m2 = manager(tmp_path, cooldown_minutes=0)
    assert m2.store.log_missing and not m2.store.state_lost
    st = look(m2, T1 + 20 * SEC, 102.2)
    assert ids(tmp_path) == ["M2", "T2"] and st["unknown_history"] is False and "label" not in records(tmp_path, "milestone")[0]
    assert st["milestones"]["M1"]["state"] == "logged"                # the old history is gone from the log and is not written a second time


# ====================================================================== both files gone
def lost_both(tmp_path, d=1, price_now=None, rows=None):
    f = Minutes(minutes(rows if rows is not None else {FILL.floor("1min") + k * MIN: (100.0 + d * 0.7 * k + 0.05, 100.0 + d * 0.7 * k - 0.05) for k in range(1, 4)}))
    m = manager(tmp_path, f, cooldown_minutes=0)
    m.step(FILL + 3 * H, [trade(d, sl=100 * (1 - d * 0.1))], px(100.0 * (1 + d * 0.004) if price_now is None else price_now), True, None)
    return m, m.store.trades[TID]


@pytest.mark.parametrize("d", [1, -1], ids=["long", "short"])
def test_both_files_gone_possibly_reached_milestones_are_evaluated_once_more_and_labelled(tmp_path, d):
    m, st = lost_both(tmp_path, d)                                    # candles since the fill touched +2.15%
    assert m.store.state_lost and m.store.log_missing and st["unknown_history"] is True and st["rebuilt"] is True
    ms = records(tmp_path, "milestone")
    assert [r["milestone"] for r in ms] == ["M1", "M2"] and all(r["evidence"] == "possible" and r["label"] == tg.RECOVERED for r in ms)
    assert all("price" not in r and "profit" not in r and r["candle"]["time"] < st["first_seen"] for r in ms)
    (note,) = records(tmp_path, "note")
    assert note["label"] == tg.RECOVERED and "Exactly-once cannot be promised" in note["text"]
    assert any("Exactly-once cannot be promised" in w for w in m.warnings) and m.view()["warnings"]
    (g,) = records(tmp_path, "trigger")
    assert [r["label"] for r in g["reasons"]] == [tg.RECOVERED] * 2 and g["picture"]["label"] == tg.RECOVERED
    assert g["picture"]["observed"]["max_profit"] == pytest.approx(0.004) and g["picture"]["observed"]["watched_since"] == st["first_seen"]
    m.step(FILL + 3 * H + 20 * SEC, [trade(d, sl=100 * (1 - d * 0.1))], px(100.0 * (1 + d * 0.004)), True, None)
    assert len(records(tmp_path)) == 4                                # once more means once


def test_recovered_possible_milestones_are_never_upgraded_without_an_observed_price(tmp_path):
    m, st = lost_both(tmp_path)
    t = trade(sl=90.0)
    m.step(FILL + 3 * H + 20 * SEC, [t], px(100.9), True, None)       # below +1%: nothing observed there
    m2 = manager(tmp_path, cooldown_minutes=0)                        # and a restart later
    m2.step(FILL + 3 * H + 40 * SEC, [t], px(100.9), True, None)
    st = m2.store.trades[TID]
    assert all(v["evidence"] == "possible" and v["label"] == tg.RECOVERED and "observed_later" not in v for v in st["milestones"].values())
    m2.step(FILL + 3 * H + 60 * SEC, [t], px(101.4), True, None)      # now +1.4% is really seen
    assert st["milestones"]["M1"]["evidence"] == "possible" and st["milestones"]["M1"]["label"] == tg.RECOVERED       # still what it was ...
    assert st["milestones"]["M1"]["observed_later"]["price"] == 101.4 and "observed_later" not in st["milestones"]["M2"]   # ... with the sighting beside it
    assert [r["evidence"] for r in records(tmp_path, "milestone")] == ["possible", "possible"]


def test_both_files_gone_a_profit_seen_right_now_is_observed_but_still_labelled(tmp_path):
    m, st = lost_both(tmp_path, price_now=103.2, rows={})             # no candle shows anything; the price itself is at +3.2% now
    ms = records(tmp_path, "milestone")
    assert [r["milestone"] for r in ms] == ["M1", "M2", "M3"] and all(r["evidence"] == "observed" and r["label"] == tg.RECOVERED and r["price"] == 103.2 for r in ms)


def test_both_files_gone_old_moves_are_not_reported_as_fresh_events(tmp_path):
    rows = {FILL.floor("1min") + MIN: (104.0, 103.9), FILL.floor("1min") + 2 * MIN: (100.1, 91.0)}     # +4%, then nearly the stop, hours ago
    m, st = lost_both(tmp_path, rows=rows)
    kinds = [r["type"] for g in records(tmp_path, "trigger") for r in g["reasons"]]
    assert kinds == ["milestone"] * 3 and st["candle_extreme"] == 104.0


def test_a_new_trade_on_a_first_ever_start_is_simply_new(tmp_path):
    m = manager(tmp_path)
    st = look(m, T1, 100.2)
    assert m.store.state_lost and m.store.log_missing and st["rebuilt"] is False and st["unknown_history"] is False and m.warnings == []
    assert records(tmp_path) == []


def test_missing_candle_history_is_said_not_hidden(tmp_path):
    late = FILL + 2 * H
    f = Minutes(minutes({late - 3 * MIN: (100.2, 100.0), late - 2 * MIN: (100.3, 100.1)}))            # Binance only has the last minutes
    m = manager(tmp_path, f)
    m.step(late, [trade()], px(100.2), True, None)
    st = m.store.trades[TID]
    assert st["candle_gap"] is True and any("candles are missing" in w and "unknown" in w for w in m.warnings)
    m.step(late + 16 * MIN, [trade()], px(101.2), True, None)
    assert records(tmp_path, "trigger")[-1]["picture"]["possible"]["history_incomplete"] is True


def test_saving_keeps_a_backup_and_never_leaves_half_a_file(tmp_path, monkeypatch):
    m = manager(tmp_path)
    look(m, T1, 100.2)
    look(m, T1 + 20 * SEC, 100.4)
    main, bak = state(tmp_path) / tk.STATE_FILE, state(tmp_path) / tk.BACKUP_FILE
    assert json.loads(main.read_text())["trades"][TID]["best_observed"] == 100.4 and json.loads(bak.read_text())["trades"][TID]["best_observed"] == 100.2
    monkeypatch.setattr(tk.json, "dump", lambda *a, **k: (_ for _ in ()).throw(Crash()))               # dies while writing the temporary file
    with pytest.raises(Crash):
        look(m, T1 + 40 * SEC, 100.6)
    assert json.loads(main.read_text())["trades"][TID]["best_observed"] == 100.4                       # the real file was never touched
