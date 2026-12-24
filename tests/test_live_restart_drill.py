"""Restart-recovery drill, tested against the stateful fake exchange. Nothing here touches the network."""
import json
from pathlib import Path

import httpx
import pandas as pd

from src.live import restart_drill as rd
from src.live.safety import SafetyGuard
from tests.test_live_demo import settings
from tests.test_live_orders import ALGO, ORDER, RULES, T0, FakeExchange, arm

NOOP = lambda s: None  # noqa: E731


def world(tmp_path, fx=None):
    fx = fx or FakeExchange()
    arm(tmp_path)
    state = tmp_path / "state"
    s = settings(execution_mode="demo", state_dir=state)
    (state / "demo_exec").mkdir(parents=True, exist_ok=True)
    # things the drill must never touch
    (state / "live_state.json").write_text(json.dumps({"paper": "book", "positions": {}}))
    (state / "demo_exec" / "exec_legs.json").write_text(json.dumps({"legs": {}, "trades": [{"key": "0:BTC", "net_pnl": -0.1}]}))
    (state / "demo_exec" / "exec_journal.json").write_text(json.dumps({"records": ["incident"]}))
    guard = SafetyGuard(state)
    tr = httpx.MockTransport(fx.handler)
    return fx, s, guard, tr


def opened(tmp_path, fx=None):
    fx, s, guard, tr = world(tmp_path, fx)
    ex, _ = rd.build(s, RULES, guard, transport=tr, sleep=NOOP)
    out = rd.open_phase(ex, guard, 45000.0, T0, NOOP, say=lambda *a: None)
    return fx, s, guard, tr, ex, out


def recover(s, guard, tr):
    return rd.recover_phase(s, RULES, guard, T0 + pd.Timedelta(minutes=3), transport=tr, sleep=NOOP, say=lambda *a: None)


def failed(out):
    return [c["name"] for r in out["rounds"] for c in r["checks"] if not c["ok"]]


def test_open_phase_places_one_small_position_with_both_protective_orders_and_leaves_it_open(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    assert out["opened"] and out["verify"]["ok"] and not out.get("aborted")
    assert fx.positions == {("BTCUSDT", "LONG"): 0.0014}
    assert sorted(a["type"] for a in fx.algos.values()) == ["STOP_MARKET", "TAKE_PROFIT_MARKET"]
    assert all(a["algoStatus"] == "NEW" for a in fx.algos.values())
    assert rd.DRILL_KEY in ex.legs and ex.legs[rd.DRILL_KEY]["state"] == "OPEN"        # nothing closes it: the program just ends
    assert ex.legs[rd.DRILL_KEY]["manual"] is True and ex.book.positions == {}          # outside the strategy Book
    assert [r[2] for r in fx.writes()] == ["BUY", "STOP_MARKET", "TAKE_PROFIT_MARKET"]


def test_drill_uses_its_own_folder_and_ids_never_the_strategy_records(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    drill = tmp_path / "state" / rd.DRILL_FOLDER
    assert (drill / "exec_legs.json").exists() and (drill / "exec_journal.json").exists()
    assert json.loads((tmp_path / "state" / "demo_exec" / "exec_legs.json").read_text())["legs"] == {}
    assert all(r["client_id"].split("-")[1] == "99" for r in ex.journal.records)       # ids carry strategy id 99: no clash with real ones
    assert ex.legs[rd.DRILL_KEY]["ids"]["E"].startswith("E-99-BTC-L-")


def test_restart_recovery_finds_position_and_both_protective_orders_twice_with_every_check_passing(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    sent_before = list(fx.requests)
    res = recover(s, guard, tr)
    assert res["ok"], failed(res)
    assert len(res["rounds"]) == 2 and all(len(r["checks"]) >= 12 for r in res["rounds"])
    assert not guard.halted()
    new = [r for r in fx.requests[len(sent_before):] if r[0] != "GET"]
    assert new == []                                                                    # recovery sent NOTHING
    assert fx.positions == {("BTCUSDT", "LONG"): 0.0014}                                # still one position, same size
    assert sorted(a["type"] for a in fx.algos.values() if a["algoStatus"] == "NEW") == ["STOP_MARKET", "TAKE_PROFIT_MARKET"]
    assert len(fx.algos) == 2                                                           # no duplicate protective orders


def test_recovery_leaves_paper_state_strategy_records_and_incident_records_byte_identical(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    before = rd.protected_files(s.state_dir)
    assert before["live_state.json"] != "absent" and before["demo_exec/exec_legs.json"] != "absent"
    assert recover(s, guard, tr)["ok"]
    assert rd.protected_files(s.state_dir) == before
    assert before == out["protected_files"]


def test_recovery_does_not_put_the_manual_position_into_the_strategy_book(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    assert recover(s, guard, tr)["ok"]
    ex2, _ = rd.build(s, RULES, guard, write_blocked=True, transport=tr, sleep=NOOP)
    assert ex2.book.positions == {} and rd.DRILL_KEY in ex2.legs
    assert not (tmp_path / "state" / "demo_exec" / "exec_book.json").exists()


def test_recovery_phase_cannot_send_any_order_even_if_it_wanted_to(tmp_path):
    """A missing take-profit would normally be re-created; in the drill that write is blocked, reported, and the drill FAILS loudly."""
    fx, s, guard, tr, ex, out = opened(tmp_path)
    tp = next(c for c, a in fx.algos.items() if a["type"] == "TAKE_PROFIT_MARKET")
    fx.algos[tp]["algoStatus"] = "CANCELED"                                             # something removed it while the program was down
    n = len(fx.writes())
    res = recover(s, guard, tr)
    assert not res["ok"]
    assert len(fx.writes()) == n                                                        # still nothing was sent
    assert any("NO order" in x for x in failed(res)) or any("stop-loss and one take-profit" in x for x in failed(res))
    assert res["rounds"][0]["attempts"]                                                 # the blocked attempt is on record


def test_recovery_flags_a_position_that_vanished_or_a_foreign_extra_position(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    fx.positions[("BTCUSDT", "LONG")] = 0.0028                                          # exchange now shows double the recorded size
    assert not recover(s, guard, tr)["ok"]
    fx2, s2, guard2, tr2, ex2, out2 = opened(tmp_path / "b")
    fx2.positions.clear()                                                               # position gone
    assert not recover(s2, guard2, tr2)["ok"]


def test_same_entry_signal_after_restart_is_adopted_not_sent_again(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    ex2, att = rd.build(s, RULES, guard, write_blocked=True, transport=tr, sleep=NOOP)
    n = len(fx.writes())
    assert ex2.open_leg(dict(ex2.legs[rd.DRILL_KEY]["book_pos"]), T0 + H5) is True
    assert len(ex2.legs) == 1 and len(fx.writes()) == n and att == []


H5 = pd.Timedelta(minutes=5)


def test_preflight_refuses_when_the_account_is_not_clean_or_halted_or_a_drill_leg_exists(tmp_path):
    fx, s, guard, tr = world(tmp_path)
    ex, _ = rd.build(s, RULES, guard, transport=tr, sleep=NOOP)
    assert rd.preflight(ex, guard) == []
    fx.positions[("ETHUSDT", "LONG")] = 1.0
    assert any("not flat" in p for p in rd.preflight(ex, guard))
    fx.positions.clear()
    guard.halt("test", "manual")
    assert any("halted" in p for p in rd.preflight(ex, guard))


def test_close_phase_cancels_protection_closes_and_leaves_everything_flat_in_its_own_records(tmp_path):
    fx, s, guard, tr, ex, out = opened(tmp_path)
    assert recover(s, guard, tr)["ok"]
    ex2, _ = rd.build(s, RULES, guard, transport=tr, sleep=NOOP)                        # a third fresh process
    res = rd.close_phase(ex2, T0 + pd.Timedelta(minutes=6), say=lambda *a: None)
    assert res["closed"] and res["trade"]["pnl_source"] == "fills"
    assert fx.positions == {} and all(a["algoStatus"] == "CANCELED" for a in fx.algos.values())
    assert json.loads((tmp_path / "state" / "demo_exec" / "exec_legs.json").read_text())["trades"][0]["key"] == "0:BTC"   # incident record untouched
    assert len(json.loads((tmp_path / "state" / "demo_exec" / "exec_legs.json").read_text())["trades"]) == 1
    assert not guard.halted()


def test_close_phase_with_no_record_does_nothing(tmp_path):
    fx, s, guard, tr = world(tmp_path)
    ex, _ = rd.build(s, RULES, guard, transport=tr, sleep=NOOP)
    assert rd.close_phase(ex, T0, say=lambda *a: None)["had_leg"] is False
    assert fx.writes() == []


def test_unconfirmed_protection_in_the_drill_means_emergency_close_and_halt(tmp_path):
    fx = FakeExchange()
    fx.reject_algo = {"TAKE_PROFIT_MARKET"}
    fx, s, guard, tr, ex, out = opened(tmp_path, fx)
    assert not out["opened"] or out.get("aborted")
    assert fx.positions == {} and guard.halted()


def test_drill_module_and_script_touch_no_strategy_code_and_default_to_plan_only():
    root = Path(__file__).resolve().parents[1]
    mod = (root / "src" / "live" / "restart_drill.py").read_text()
    imports = [ln for ln in mod.splitlines() if ln.startswith(("import ", "from "))]
    assert not [ln for ln in imports if any(b in ln for b in ("strateg", ".book", "engine", "backtest", "httpx", "requests", "signals"))], imports
    script = (root / "scripts" / "restart_drill.py").read_text()
    assert 'cmd = argv[0] if argv else "plan"' in script
    assert "--yes-place-demo-order" in script and "write_blocked=(read_only or cmd == \"recover\")" in script
