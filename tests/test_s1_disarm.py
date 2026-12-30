"""Disarming blocks NEW trades only: a trade that is open keeps its stop-loss and is managed and closed. Fake exchange, no network."""
import json

import httpx
import pandas as pd
import pytest

from src.live import executor as exm
from src.live import orders as od
from src.live.monitor import Monitor
from src.live.safety import SafetyGuard
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_orders import H, RULES, T0, arm, open_trade, rig, sig, step
from tests.test_v2_database_isolation import script

M = pd.Timedelta(minutes=1)


def unarm(tmp_path, how):
    state = tmp_path / "state"
    if how == "disarmed":
        assert exm.disarm(state)
    elif how == "damaged file":
        (state / exm.ARM_FILE).write_text("{ broken")
    else:
        arm(tmp_path, symbols=("ETHUSDT",))
    return state


WAYS = ["disarmed", "damaged file", "symbol taken off the list"]


@pytest.mark.parametrize("how", WAYS)
def test_an_open_trade_is_closed_by_its_signal_and_no_new_one_is_opened(tmp_path, how):
    ex, fx, g = open_trade(tmp_path)
    unarm(tmp_path, how)
    n = len(fx.writes())
    step(ex, T0 + H, sig(sid=2))
    assert len(fx.writes()) == n and list(ex.legs) == ["1:BTC"]                        # no new trade
    step(ex, T0 + 4 * H, sig(w=0.0))
    assert not fx.positions and not ex.legs and len(ex.trades) == 1 and g.halted() is None
    assert not [a for a in fx.algos.values() if a["algoStatus"] == "NEW"]


@pytest.mark.parametrize("how", WAYS)
def test_after_a_restart_the_24_hour_close_still_happens(tmp_path, how):
    ex, fx, g = open_trade(tmp_path, folder="state/demo_exec")
    state = unarm(tmp_path, how)
    s = settings(execution_mode="demo", state_dir=state)
    ex2 = exm.maybe_build_executor(s, RULES, SafetyGuard(state), transport=httpx.MockTransport(fx.handler))
    assert ex2 is not None and "1:BTC" in ex2.legs
    assert ex2.reconcile_and_repair(fx.state(), T0 + M).ok
    step(ex2, T0 + 24 * H, sig(fresh=False), price=45100.0)
    assert not fx.positions and len(ex2.trades) == 1 and ex2.trades[0]["reason"] == "time"
    rebuilt = exm.maybe_build_executor(s, RULES, None)                                 # nothing left to manage
    assert (rebuilt is None) == (how != "symbol taken off the list")


def test_disarmed_between_the_fill_and_the_stop_the_stop_is_still_placed(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.before = lambda req: exm.disarm(tmp_path / "state")                             # at the very moment the entry reaches the exchange
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["protect"] == dict(S="NEW") and g.halted() is None and ex.reconcile_and_repair(fx.state(), T0 + M).ok


def test_a_missing_stop_is_put_back_while_disarmed(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    exm.disarm(tmp_path / "state")
    fx.algos[ex.legs["1:BTC"]["ids"]["S"]]["algoStatus"] = "CANCELED"
    ex.reconcile_and_repair(fx.state(), T0 + M)
    assert [a["quantity"] for a in fx.algos.values() if a["algoStatus"] == "NEW"] == [ex.legs["1:BTC"]["qty"]]


def test_while_disarmed_only_orders_of_recorded_trades_pass_the_gate(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    leg = ex.legs["1:BTC"]
    leg["exit_orders"].append(dict(xid=leg["ids"]["X"], status="SENT", executed="0", order_id=None))
    exit_ = dict(symbol="BTCUSDT", side="SELL", positionSide="LONG", quantity=leg["qty"], newClientOrderId=leg["ids"]["X"])
    stop = dict(symbol="BTCUSDT", side="SELL", positionSide="LONG", quantity=leg["qty"], clientAlgoId=leg["ids"]["S"])
    cancel = dict(symbol="BTCUSDT", clientAlgoId=leg["ids"]["S"])
    other = "9-BTC-L-26122210-V2"
    bad = [("exit", dict(exit_, newClientOrderId="X-" + other)), ("exit", dict(exit_, quantity="1")), ("exit", dict(exit_, positionSide="SHORT")),
           ("exit", dict(exit_, symbol="ETHUSDT")), ("stop", dict(stop, clientAlgoId="S-" + other)), ("stop", dict(stop, quantity="1")),
           ("cancel", dict(cancel, clientAlgoId="S-" + other)), ("entry", dict(exit_, newClientOrderId="E-" + other))]
    exm.disarm(tmp_path / "state")
    for kind, params in (("exit", exit_), ("stop", stop), ("cancel", cancel)):
        ex.gate(kind, params)
    for kind, params in bad:
        with pytest.raises(od.ExecutionDisabled):
            ex.gate(kind, params)
    leg["state"] = "CLOSED"
    (tmp_path / "state" / "V2_INSTANCE.json").unlink()                                 # the first-start check stays above everything
    with pytest.raises(od.ExecutionDisabled, match="first-start"):
        ex.gate("exit", exit_)


def test_execution_off_sends_nothing_and_says_that_an_open_trade_is_not_managed(tmp_path):
    ex, fx, g = open_trade(tmp_path, folder="state/demo_exec")
    s = settings(execution_mode="off", state_dir=tmp_path / "state")
    assert exm.maybe_build_executor(s, RULES, None) is None
    row = next(c for c in Monitor(s, feed=_NoFeed()).build_snapshot()["connections"] if c["name"] == "Open demo trades")
    assert row["status"] == "blocked" and "Trend following BTC long" in row["detail"] and "NOT MANAGED" in row["detail"]
    ex.legs.clear(), ex._save()
    assert not [c for c in Monitor(s, feed=_NoFeed()).build_snapshot()["connections"] if c["name"] == "Open demo trades"]


def test_the_dashboard_says_not_armed(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = Monitor(settings(execution_mode="demo", state_dir=tmp_path / "state"), feed=_NoFeed(), executor=ex, safety=g)
    names = lambda: [c["name"] for c in m.build_snapshot()["connections"]]   # noqa: E731
    assert "Arming" not in names()
    exm.disarm(tmp_path / "state")
    assert "Arming" in names()


def test_records_that_cannot_be_read_count_as_an_open_trade(tmp_path):
    (tmp_path / "exec_legs.json").write_text("{ broken")
    assert "cannot be read" in exm.unfinished_trades(tmp_path)[0] and exm.unfinished_trades(tmp_path / "none") == []


def test_the_disarm_command_names_the_trades_that_stay_open(tmp_path, monkeypatch, capsys):
    open_trade(tmp_path, folder="state/demo_exec")
    monkeypatch.setenv("V2_STATE_DIR", str(tmp_path / "state"))
    m = script("arm_execution", monkeypatch)
    assert m.main(["disarm"]) == 0 and exm.load_arm(tmp_path / "state") is None
    out = capsys.readouterr().out
    assert "1 trade(s) still open: Trend following BTC long" in out and "keeps managing" in out
    assert json.loads((tmp_path / "state" / "demo_exec" / "exec_legs.json").read_text())["legs"]
