"""The SQLite copy of trades, orders and safety events. Fake exchange only: no network."""
import json
import sqlite3
from contextlib import closing

import pandas as pd

from scripts.export_trades_db import export
from src.live.instance import claim_state_dir
from src.live.tradedb import DB_FILE, TradeDB
from tests.test_live_orders import H, T0, open_trade, rig, sig, step


def q(path, sql):
    with closing(sqlite3.connect(path)) as c:
        return c.execute(sql).fetchall()


def closed_trade(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + 24 * H + pd.Timedelta(minutes=1), sig(fresh=False), price=45100.0)
    assert len(ex.trades) == 1
    return ex, fx, g


def test_trades_orders_and_events_are_written_as_they_happen(tmp_path):
    ex, fx, g = closed_trade(tmp_path)
    g.halt("x", "manual")
    db, t = ex.folder / DB_FILE, ex.trades[0]
    assert q(db, "SELECT closed_at, strategy, coin, net_pnl, reason, is_test FROM trades") == \
        [(t["time"], t["strategy"], "BTC", t["net_pnl"], t["reason"], 0)]
    assert dict(q(db, "SELECT client_id, status FROM orders")) == {r["client_id"]: r["status"] for r in ex.journal.records}
    assert q(db, "SELECT kind, text FROM safety_events") == [("halt", "manual: x")]
    assert q(db, "SELECT strategy, trades, net_pnl FROM strategy_summary") == [(t["strategy"], 1, t["net_pnl"])]


def test_restart_fills_gaps_without_duplicates_and_keeps_trades_dropped_from_json(tmp_path):
    ex, fx, g = closed_trade(tmp_path)
    db = ex.folder / DB_FILE
    db.unlink()
    rig(tmp_path, fx=fx)
    rig(tmp_path, fx=fx)
    assert len(q(db, "SELECT * FROM trades")) == 1 and len(q(db, "SELECT * FROM orders")) == len(ex.journal.records)
    d = json.loads(ex.legs_path.read_text())
    ex.legs_path.write_text(json.dumps(dict(d, trades=[])))
    rig(tmp_path, fx=fx)
    assert len(q(db, "SELECT * FROM trades")) == 1


def test_a_broken_database_never_stops_trading(tmp_path):
    folder = tmp_path / "state" / "exec"
    folder.mkdir(parents=True)
    (folder / DB_FILE).write_text("this is not a database, just some text that is long enough to be read as a header" * 20)
    ex, fx, g = closed_trade(tmp_path)
    assert g.halted() is None and json.loads(ex.legs_path.read_text())["trades"]
    assert ex.db.write(trades=ex.trades) is False


def test_export_applies_corrections_and_leaves_state_untouched(tmp_path):
    state, folder = tmp_path / "state", tmp_path / "state" / "demo_exec"
    claim_state_dir(state)
    folder.mkdir(parents=True)
    t = dict(time="2026-12-22T05:57:02+00:00", key="0:BTC", strategy="Test", coin="BTC", side="long", qty="1", net_pnl=0, hold_hours=1, reason="test")
    (folder / "exec_legs.json").write_text(json.dumps(dict(trades=[t])))
    (folder / "corrections.json").write_text(json.dumps(dict(corrections=[dict(match=dict(key="0:BTC"), set=dict(net_pnl=-0.1))])))
    before = sorted(p.name for p in folder.iterdir())
    out = tmp_path / "out" / "copy.db"
    assert export(state, out) == dict(trades=1, orders=0, safety_events=0)
    assert q(out, "SELECT net_pnl, is_test, opened_at FROM trades") == [(-0.1, 1, "2026-12-22T04:57:02+00:00")]
    assert q(out, "SELECT * FROM strategy_summary") == [] and sorted(p.name for p in folder.iterdir()) == before
    assert TradeDB(out, None).write() is True
