"""Version 2 has its own database, records and backups. It never reads, writes, replaces or deletes Version 1's. No network."""
import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pandas as pd
import pytest

from scripts import export_trades_db as exporter
from src.live import backup as bk
from src.live import instance as inst
from src.live import settings as st
from src.live import tradedb as tdb
from src.live.tradedb import DB_FILE, SCHEMA, NotOurDatabase, TradeDB, owner
from tests.test_live_orders import H, T0, rig, sig, step

ROOT = Path(__file__).resolve().parents[1]


def sha(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def picture(folder):
    """Every file below a folder with its content and time: equal pictures = nothing was written, added or removed."""
    return {p.relative_to(folder).as_posix(): (sha(p), p.stat().st_mtime_ns) for p in sorted(Path(folder).rglob("*")) if p.is_file()}


def database(path, ending="", mark=0, schema=SCHEMA):
    """An SQLite file like Version 1 writes it: same tables, ids without the "-V2" ending, no mark in the header."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as c, c:
        c.executescript(schema + f"PRAGMA application_id = {mark};")
        if schema is SCHEMA:
            for i in range(3):
                c.execute("INSERT INTO orders (client_id, raw_json) VALUES (?, '{}')", (f"E-{i}-BTC-L-26122805{ending}",))
                c.execute("INSERT INTO trades (closed_at, position_key, trade_id, is_test, raw_json) VALUES (?, ?, ?, 0, '{}')",
                          (f"2026-12-2{i}", f"{i}:BTC", f"E-{i}-BTC-L-26122805{ending}"))
    return path


def v2_state(tmp_path):
    state = tmp_path / "state_v2"
    inst.claim_state_dir(state)
    return state


# ====================================================================== identity
def test_a_new_database_carries_version_2s_mark(tmp_path):
    state = v2_state(tmp_path)
    db = TradeDB(state / "demo_exec" / DB_FILE, state)
    assert owner(db.path) == "new" and db.write() and owner(db.path) == "v2" and db.problem is None
    assert db.write(events=[dict(time="t", kind="halt", text="x")]) and db.counts() == dict(trades=0, orders=0, safety_events=1)


@pytest.mark.parametrize("make", [
    lambda p: database(p),                                                             # Version 1's own database, copied or configured by mistake
    lambda p: database(p, ending="-V2", mark=77),                                      # another program's mark
    lambda p: database(p, schema="CREATE TABLE notes (a);"),                           # some other SQLite file
    lambda p: database(p, schema=""),                                                  # an SQLite file without tables
    lambda p: (p.parent.mkdir(parents=True), p.write_text("no database at all" * 40))])
def test_a_database_that_is_not_ours_is_refused_and_left_byte_for_byte(tmp_path, make):
    state = v2_state(tmp_path)
    p = state / "demo_exec" / DB_FILE
    make(p)
    before, db = picture(state), TradeDB(p, state)
    for _ in range(3):
        assert db.write(events=[dict(time="t", kind="halt", text="x")]) is False
    assert "NotOurDatabase" in db.problem and picture(state) == before
    for f in (db.counts, lambda: db.backup(tmp_path / "copy.db")):
        with pytest.raises(NotOurDatabase):
            f()
    assert picture(state) == before and not (tmp_path / "copy.db").exists()


def test_one_foreign_order_is_enough_to_refuse_an_unmarked_database(tmp_path):
    state = v2_state(tmp_path)
    p = database(state / "demo_exec" / DB_FILE, ending="-V2")
    with closing(sqlite3.connect(p)) as c, c:
        c.execute("INSERT INTO orders (client_id, raw_json) VALUES ('E-3-BTC-L-26122805', '{}')")
    before = sha(p)
    assert TradeDB(p, state).write() is False and sha(p) == before


def test_version_2s_own_database_from_before_the_mark_is_kept_with_every_row(tmp_path):
    state = v2_state(tmp_path)
    p = database(state / "demo_exec_p2_test" / DB_FILE, ending="-V2")
    assert owner(p) == "unmarked"
    db = TradeDB(p, state)
    assert db.write() and owner(p) == "v2" and db.counts() == dict(trades=3, orders=3, safety_events=0)


# ====================================================================== place
def test_a_database_outside_the_state_folder_is_never_even_looked_at(tmp_path, monkeypatch):
    state, v1 = v2_state(tmp_path), tmp_path / "strategy_plan"
    p = database(v1 / "state" / "demo_exec" / DB_FILE)
    before = picture(v1)
    monkeypatch.setattr(tdb, "owner", lambda path: pytest.fail("the file was looked at"))
    monkeypatch.setattr(tdb.sqlite3, "connect", lambda *a, **k: pytest.fail("the file was opened"))
    db = TradeDB(p, state)
    assert db.write() is False and "outside Version 2's state folder" in db.problem and picture(v1) == before


def test_a_state_folder_without_version_2s_marker_is_refused(tmp_path):
    p = database(tmp_path / "state" / "demo_exec" / DB_FILE)
    before = picture(tmp_path)
    assert TradeDB(p, tmp_path / "state").write() is False and picture(tmp_path) == before


def test_a_link_that_leads_out_of_the_state_folder_is_refused(tmp_path):
    state, v1 = v2_state(tmp_path), tmp_path / "v1_exec"
    database(v1 / DB_FILE)
    before = picture(v1)
    try:
        os.symlink(v1, state / "demo_exec", target_is_directory=True)
    except OSError:                                                                    # Windows without the right to make symlinks: a junction
        import _winapi
        _winapi.CreateJunction(str(v1), str(state / "demo_exec"))
    db = TradeDB(state / "demo_exec" / DB_FILE, state)
    assert db.write() is False and "outside" in db.problem and picture(v1) == before


def test_the_executor_keeps_trading_and_shows_the_problem_when_the_database_is_refused(tmp_path):
    v1 = database(tmp_path / "state" / "exec" / DB_FILE)
    before = sha(v1)
    ex, fx, g = rig(tmp_path)
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["state"] == "OPEN" and g.halted() is None
    assert sha(v1) == before and "NotOurDatabase" in ex.summary()["database_problem"]


# ====================================================================== backups
def test_one_backup_a_day_that_later_writes_do_not_change(tmp_path):
    ex, fx, g = rig(tmp_path)
    step(ex, T0, sig())
    folder = tmp_path / "state" / "backups"
    assert [p.name for p in folder.iterdir()] == [f"{T0:%Y-%m-%d}"]
    first = picture(folder)
    copy = folder / f"{T0:%Y-%m-%d}" / "exec"
    assert owner(copy / DB_FILE) == "v2"
    step(ex, T0 + H, sig(fresh=False))
    rig(tmp_path, fx=fx)[0].step(T0 + 2 * H, [sig(fresh=False)], {"BTC": 45000.0}, {})    # a restart on the same day
    assert picture(folder) == first
    step(ex, T0 + 24 * H, sig(fresh=False), price=45100.0)
    day2 = folder / f"{T0 + 24 * H:%Y-%m-%d}" / "exec"
    assert TradeDB(day2 / DB_FILE, tmp_path / "state").counts()["orders"] == 2             # the entry and its stop, as they were before that day's work
    assert "1:BTC" in json.loads((day2 / "exec_legs.json").read_text())["legs"]
    assert {k: v for k, v in picture(folder).items() if k in first} == first


def test_a_failed_backup_leaves_no_half_copy_and_does_not_stop_trading(tmp_path, monkeypatch):
    monkeypatch.setattr(bk, "replace_with_retry", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    ex, fx, g = rig(tmp_path)
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["state"] == "OPEN" and g.halted() is None
    assert not (tmp_path / "state" / "backups" / f"{T0:%Y-%m-%d}" / "exec").exists()
    monkeypatch.undo()
    assert bk.daily_backup(tmp_path / "state", ex.folder, T0) is not None                  # tried again: the unfinished copy is not in the way


# ====================================================================== the scripts
def test_export_never_replaces_a_file_that_is_not_an_earlier_export(tmp_path, monkeypatch):
    state = v2_state(tmp_path)
    TradeDB(state / "demo_exec" / DB_FILE, state).write(events=[dict(time="t", kind="halt", text="x")])
    v1 = database(tmp_path / "strategy_plan" / "exports" / DB_FILE)
    mine = tmp_path / "exports"
    monkeypatch.setattr(exporter, "EXPORTS", mine)
    copy_of_v1 = database(mine / DB_FILE)
    before = picture(tmp_path)
    for target in (v1, copy_of_v1):
        with pytest.raises(NotOurDatabase, match="left as it is|left as it was"):
            exporter.export(state, target)
    assert picture(tmp_path) == before
    for _ in range(2):                                                                 # the second time replaces its own earlier export
        assert exporter.export(state, mine / "trades_v2.db")["safety_events"] == 1


def script(name, monkeypatch):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)                       # no test may pick up the real keys
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_no_script_reads_or_changes_version_1s_state_folder(tmp_path, monkeypatch, capsys):
    v1 = tmp_path / "state"
    database(v1 / "demo_exec" / DB_FILE)
    (v1 / "ARMED.json").write_text('{"symbols": ["BTCUSDT"]}')
    (v1 / "demo_exec" / "exec_legs.json").write_text('{"trades": [{"secret": "v1 record"}]}')
    before = picture(v1)
    monkeypatch.setenv("V2_STATE_DIR", str(v1))
    assert [script("arm_execution", monkeypatch).main([c]) for c in ("status", "disarm")] == [2, 2]
    assert script("emergency_stop", monkeypatch).main(["halt"]) == 2
    with pytest.raises(inst.NotOurState):
        exporter.export(v1, tmp_path / "out.db")
    with pytest.raises(SystemExit, match="STOPPED"):
        script("trade_report", monkeypatch).main()
    assert picture(v1) == before and not (tmp_path / "out.db").exists() and "v1 record" not in capsys.readouterr().out


def test_only_one_module_can_open_an_sqlite_file():
    users = sorted(p.relative_to(ROOT).as_posix() for d in ("src", "scripts") for p in (ROOT / d).rglob("*.py") if "sqlite3" in p.read_text(encoding="utf-8"))
    assert users == ["src/live/tradedb.py"]


# ====================================================================== the whole bot, traced
def test_a_running_bot_touches_nothing_of_version_1(tmp_path):
    v1 = tmp_path / "v1"
    database(v1 / "state" / "demo_exec" / DB_FILE), database(v1 / "exports" / DB_FILE)
    (v1 / ".env").write_text("EXECUTION_MODE=demo\n")
    before = picture(v1)
    r = subprocess.run([sys.executable, str(ROOT / "tests" / "trace_file_access.py"), str(tmp_path)], capture_output=True, text=True, cwd=ROOT, timeout=300)
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out["touched"] == [] and picture(v1) == before
    assert out["control"] >= 1                                                         # the trace does notice a look at Version 1's file
    assert out["trades"] == 1 and out["report_rows"] == 1 and out["databases"]
    v2 = os.path.normcase(str((tmp_path / "v2").resolve())).replace("\\", "/")
    assert all(v2 in os.path.normcase(d).replace("\\", "/") for d in out["databases"])
    assert any(b.endswith("/exec/trades.db") for b in out["backups"])


def test_timestamps_of_backups_use_utc_days(tmp_path):
    ex, _, _ = rig(tmp_path)
    late = pd.Timestamp("2026-12-30T23:30:00-05:00")
    assert bk.daily_backup(tmp_path / "state", ex.folder, late).parent.name == "2026-12-31"
