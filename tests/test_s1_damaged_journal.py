"""A damaged order journal is never replaced by an empty one while trading goes on. Fake exchange, no network."""
import json

import pandas as pd
import pytest

from src.live import instance as inst
from src.live.fsutil import set_aside
from src.live.tradedb import DB_FILE
from tests.test_live_orders import H, T0, open_trade, rig, sig, step
from tests.test_v2_separation import EMPTY, reading

M = pd.Timedelta(minutes=1)
DAMAGE = {"half": "{ broken", "empty": "", "list": "[]", "record without id": '{"records": [{"kind": "entry"}]}'}


def restarted(tmp_path, fx, damage="{ broken", database=True):
    folder = tmp_path / "state" / "exec"
    (folder / "exec_journal.json").write_text(damage)
    if not database:
        (folder / DB_FILE).unlink()
    return rig(tmp_path, fx=fx)


@pytest.mark.parametrize("damage", DAMAGE.values(), ids=DAMAGE)
def test_the_journal_is_put_back_from_the_database_and_entries_are_halted(tmp_path, damage):
    ex, fx, g = open_trade(tmp_path)
    before = {r["client_id"]: r["status"] for r in ex.journal.records}
    ex2, _, g2 = restarted(tmp_path, fx, damage)
    assert g2.halted()["source"] == "system" and "journal damaged" in g2.halted()["reason"]
    assert ex2.journal.damaged.read_text() == damage                                   # the damaged file is kept
    assert {r["client_id"]: r["status"] for r in ex2.journal.records} == before
    n = len(fx.writes())
    step(ex2, T0 + H, sig(coin="ETH", sid=2), coin="ETH", price=3000.0)                # a new signal: nothing is opened
    assert len(fx.writes()) == n and list(ex2.legs) == ["1:BTC"]


def test_without_the_database_the_ids_come_from_the_legs_file(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ids = ex.legs["1:BTC"]["ids"]
    ex2, _, g2 = restarted(tmp_path, fx, database=False)
    assert {ids["E"], ids["S"]} == {r["client_id"] for r in ex2.journal.records} and g2.halted()
    rec = ex2.reconcile_and_repair(fx.state(), T0 + M)                                 # our own stop is recognised, so it is not "somebody else's order"
    assert rec.ok and ex2.legs["1:BTC"]["state"] == "OPEN"


def test_the_trade_is_still_closed_on_time_and_the_same_entry_is_never_sent_twice(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex2, _, g2 = restarted(tmp_path, fx)
    ex2.book.positions.clear(), ex2.book.processed.clear(), ex2.book._processed_set.clear()
    ex2.reconcile_and_repair(fx.state(), T0 + M)
    step(ex2, T0 + 24 * H + M, sig(fresh=False), price=45100.0)
    assert not fx.positions and len(ex2.trades) == 1
    g2.resume()
    n = len(fx.writes())
    ex2.book._processed_set.clear()
    step(ex2, T0, sig())                                                               # the very same entry signal again
    assert len(fx.writes()) == n


def test_a_journal_that_lost_the_entry_of_an_open_trade_counts_as_damaged(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex.journal.path.unlink()                                                           # gone, not unreadable: there is no file to keep
    ex2, _, g2 = rig(tmp_path, fx=fx)
    assert "it did not know E-1-BTC" in g2.halted()["reason"] and len(ex2.journal.records) == 2
    assert g2.resume() and rig(tmp_path, fx=fx)[2].halted() is None                    # put back once: the next start is a normal one


def test_an_entry_with_an_unknown_outcome_is_looked_up_after_the_damage(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    d = json.loads(ex.legs_path.read_text())
    leg = d["legs"]["1:BTC"]
    leg.update(state="UNKNOWN"), [leg.pop(k, None) for k in ("qty", "entry_price", "sl_price")]
    ex.legs_path.write_text(json.dumps(d))
    ex2, _, _ = restarted(tmp_path, fx, database=False)
    assert ex2.journal.get(leg["ids"]["E"])["status"] == "UNKNOWN"
    ex2.resolve_unfinished_orders(T0 + M)
    assert ex2.legs["1:BTC"]["state"] == "OPEN" and ex2.legs["1:BTC"]["sl_price"]


def test_every_damaged_copy_is_kept(tmp_path):
    p = tmp_path / "exec_journal.json"
    names = []
    for i in range(3):
        p.write_text(f"damage {i}")
        names.append(set_aside(p).name)
    assert names == ["exec_journal.damaged", "exec_journal.damaged-2", "exec_journal.damaged-3"]
    assert [(tmp_path / n).read_text() for n in names] == ["damage 0", "damage 1", "damage 2"]


@pytest.mark.parametrize("name", ["exec_journal.json", "exec_legs.json"])
@pytest.mark.parametrize("readable", [True, False])
def test_the_start_is_refused_with_the_file_untouched_also_when_binance_cannot_be_read(tmp_path, name, readable):
    """Before: with an unreadable account the check answered "ask again", the executor was built, and the damaged journal was quietly replaced."""
    ex, fx, g = open_trade(tmp_path, folder="state/demo_exec")
    p = tmp_path / "state" / "demo_exec" / name
    p.write_text("{ broken")
    r = inst.StartupCheck(tmp_path / "state").check(reading(fx) if readable else dict(EMPTY, ok=False, error="timed out"))
    assert r.status == "refused" and name in r.text and "backups" in r.text and p.read_text() == "{ broken"
