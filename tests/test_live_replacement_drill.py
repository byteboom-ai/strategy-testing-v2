"""Replacement-protection drill, tested against the stateful fake exchange. Nothing here touches the network."""
import json
from decimal import Decimal

import httpx
import pandas as pd

from src.live import replacement_drill as rp
from src.live.safety import SafetyGuard
from tests.test_live_demo import settings
from tests.test_live_orders import ALGO, RULES, T0, FakeExchange, arm

NOOP = lambda s: None  # noqa: E731


class RealisticFake(FakeExchange):
    """Binance-like rule for stops: a sell stop whose trigger is not below the current price is refused (-2021) -
    or, with wrong_stop_fires, accepted and fired at once."""

    def __init__(self):
        super().__init__()
        self.wrong_stop_fires = False
        self.refuse_all_algo = False

    def _route(self, method, path, q):
        if (method, path) == ("POST", ALGO):
            if self.refuse_all_algo:
                return httpx.Response(400, json=dict(code=-2021, msg="refused (scripted)"))
            if q["type"] == "STOP_MARKET" and float(q["triggerPrice"]) >= self.price[q["symbol"]]:
                if not self.wrong_stop_fires:
                    return httpx.Response(400, json=dict(code=-2021, msg="Order would immediately trigger."))
                r = super()._route(method, path, q)
                self.trigger(q["clientAlgoId"])
                return r
        return super()._route(method, path, q)


def world(tmp_path, fx=None):
    fx = fx or RealisticFake()
    arm(tmp_path, max_order=100.0, max_total=100.0)
    state = tmp_path / "state"
    s = settings(execution_mode="demo", state_dir=state)
    (state / "demo_exec").mkdir(parents=True, exist_ok=True)
    (state / "live_state.json").write_text(json.dumps({"paper": "book"}))
    (state / "demo_exec" / "exec_legs.json").write_text(json.dumps({"legs": {}, "trades": [{"key": "0:BTC", "net_pnl": -0.1}]}))
    (state / "demo_exec" / "exec_journal.json").write_text(json.dumps({"records": ["incident"]}))
    prod = SafetyGuard(state)
    guard = rp.make_guard(s)
    tape = rp.Tape()
    tr = httpx.MockTransport(fx.handler)
    ex = rp.build(s, RULES, guard, tape, transport=tr, sleep=NOOP)
    d = rp.ReplacementDrill(ex, guard, tape, s, RULES, transport=tr, sleep=NOOP, say=lambda *a: None)
    return fx, s, prod, guard, tape, ex, d


def failed(d):
    return [(c["step"], c["name"], c["detail"]) for c in d.checks if not c["ok"]]


def run(tmp_path, fx=None):
    fx, s, prod, guard, tape, ex, d = world(tmp_path, fx)
    out = d.run(45000.0, 45900.0, T0)
    return fx, s, prod, guard, tape, ex, d, out


# ---------------------------------------------------------------------- plan / pre-flight
def test_plan_gives_exact_quantity_notional_and_prices_and_sends_nothing(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    pl = rp.plan(ex, 45000.0)
    assert pl["qty"] == "0.0014" and pl["half_qty"] == "0.0007" and pl["notional"] == 63.0
    assert pl["sl"] == 44325.0 and pl["tp"] == 46350.0 and pl["wrong_side_stop"] == 45900.0
    assert fx.writes() == [] and tape.writes == []


def test_preflight_clean_account_passes(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert rp.preflight(ex, guard, prod, T0) == []


def test_preflight_refuses_open_position_orders_halts_leftover_leg_and_reused_entry_id(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    fx.positions[("BTCUSDT", "LONG")] = 0.001
    fx.algos["S-1-BTC-L-26122210"] = dict(symbol="BTCUSDT", positionSide="LONG", algoId=1, algoStatus="NEW", triggerPrice="1", type="STOP_MARKET", quantity="1")
    prod.halt("some halt")
    guard.halt("old drill halt")
    guard.critical("98:BTC", "old alert")
    p = rp.preflight(ex, guard, prod, T0)
    assert any("not flat" in x for x in p) and any("conditional" in x for x in p) and any("production trading is halted" in x for x in p)
    assert any("own guard is halted" in x for x in p) and any("uncleared alert" in x for x in p)
    fx.positions.clear(), fx.algos.clear()
    prod.resume(), guard.resume(), guard.clear_critical("98:BTC")
    assert d.open(45000.0, T0)
    assert any("a drill leg already exists" in x for x in rp.preflight(ex, guard, prod, T0))


def test_preflight_refuses_an_entry_id_already_used_in_the_same_clock_hour(tmp_path):
    fx, s, prod, guard, tape, ex, d, out = run(tmp_path)               # a finished run leaves its journal behind
    assert out["ok"]
    fresh = rp.build(s, RULES, guard, rp.Tape(), transport=httpx.MockTransport(fx.handler), sleep=NOOP)
    assert any("already used in this clock hour" in x for x in rp.preflight(fresh, guard, prod, T0))
    assert rp.preflight(fresh, guard, prod, T0 + pd.Timedelta(hours=1)) == []


# ---------------------------------------------------------------------- the full run, every step
def test_full_run_passes_every_check_and_ends_flat(tmp_path):
    fx, s, prod, guard, tape, ex, d, out = run(tmp_path)
    assert out["ok"], failed(d)
    assert fx.positions == {} and [a for a in fx.algos.values() if a["algoStatus"] == "NEW"] == []
    assert out["final"] == dict(open_positions=[], open_orders=0, conditional_orders=0)
    assert rp.KEY not in ex.legs and ex.trades[-1]["key"] == rp.KEY
    assert {c["step"] for c in d.checks} >= {"open", "replace", "reconcile", "resize", "failure", "close", "final"}


def test_replacement_orders_have_fresh_ids_and_match_the_position_quantity(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0)
    old = dict(d.result["original_ids"])
    assert d.replace_full(), failed(d)
    leg = d.leg
    new = {w: leg["ids"][w] for w in "ST"}
    assert new["S"] == "S1-98-BTC-L-26122210" and new["T"] == "T1-98-BTC-L-26122210"
    assert [fx.algos[c]["algoStatus"] for c in old.values()] == ["CANCELED", "CANCELED"]
    assert [fx.algos[c]["algoStatus"] for c in new.values()] == ["NEW", "NEW"]
    assert all(Decimal(fx.algos[c]["quantity"]) == Decimal("0.0014") for c in new.values())
    assert set(old.values()) <= set(leg["old_ids"])
    assert not {"entry", "exit"} & set(tape.kinds_since(0)[3:])        # after the opening orders only cancels and protection


def test_reconciliation_recognises_new_ids_and_ignores_old_cancelled_ones(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0)
    old = dict(d.result["original_ids"])
    assert d.replace_full()
    before = len(fx.requests)
    assert d.reconcile_fresh("reconcile", "t", old), failed(d)
    assert [r for r in fx.requests[before:] if r[0] != "GET"] == []
    assert not guard.halted()


def test_reconciliation_flags_an_old_id_that_is_still_active_on_the_exchange(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0)
    old = dict(d.result["original_ids"])
    assert d.replace_full()
    fx.algos[old["S"]]["algoStatus"] = "NEW"                            # pretend Binance still lists the old stop
    assert d.reconcile_fresh("reconcile", "t", old) is False
    assert any("orphan" in c["detail"] or "belongs to no open leg" in c["detail"] for c in d.checks if not c["ok"])


def test_smaller_size_replacement_replaces_the_wrong_sized_orders_and_full_size_comes_back(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0) and d.replace_full()
    assert d.resize(), failed(d)
    leg = d.leg
    assert leg["protect_gen"] == {"S": 3, "T": 3} and leg["ids"]["S"].startswith("S3-")
    live = {c: a for c, a in fx.algos.items() if a["algoStatus"] == "NEW"}
    assert sorted(live) == sorted([leg["ids"]["S"], leg["ids"]["T"]])
    assert all(Decimal(a["quantity"]) == Decimal("0.0014") for a in live.values())
    halves = [a for a in fx.algos.values() if Decimal(a["quantity"]) == Decimal("0.0007")]
    assert len(halves) == 2 and all(a["algoStatus"] == "CANCELED" for a in halves)


def test_failed_replacement_raises_critical_alert_halts_sends_no_market_order_and_recovers(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0) and d.replace_full()
    market_before = len(fx.posts())
    assert d.failure(45900.0), failed(d)
    assert len(fx.posts()) == market_before                              # no market order in the failure step
    assert guard.halted()["source"] == "exit-failed"
    assert "PROTECTION COULD NOT BE RESTORED" in guard.alerts()["98:BTC"]["text"]
    assert d.leg["fails"] == 1 and d.leg["state"] == "CLOSING"
    assert [a["algoStatus"] for c, a in fx.algos.items() if a["type"] == "STOP_MARKET" and c.startswith("S") and a["algoStatus"] == "NEW"]
    assert fx.positions == {("BTCUSDT", "LONG"): 0.0014}                 # still open and protected again


def test_wrong_side_stop_accepted_and_fired_ends_cleanly_through_the_protection_fired_path(tmp_path):
    fx = RealisticFake()
    fx.wrong_stop_fires = True
    fx2, s, prod, guard, tape, ex, d, out = run(tmp_path, fx)
    assert d.fired and out["final"] == dict(open_positions=[], open_orders=0, conditional_orders=0)
    assert rp.KEY not in ex.legs and ex.trades[-1]["closed_by"] == "exchange order"
    assert not [x for x in failed(d)], failed(d)


def test_when_every_replacement_is_refused_the_cleanup_still_closes_the_position_with_a_market_exit(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0)
    fx.refuse_all_algo = True
    ok = d.replace_full()
    assert ok is False and ex.legs[rp.KEY]["protect"] == dict(S="MISSING", T="MISSING")
    assert d.close(T0 + pd.Timedelta(minutes=5))
    assert fx.positions == {} and rp.KEY not in ex.legs
    assert [w for w in fx.writes() if w[2] in ("BUY", "SELL")] == [("POST", "/fapi/v1/order", "BUY"), ("POST", "/fapi/v1/order", "SELL")]


def test_an_error_in_the_middle_still_closes_the_position_and_checks_flat(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)

    def boom(*a, **k):
        raise RuntimeError("simulated crash")
    d.replace_full = boom
    out = d.run(45000.0, 45900.0, T0)
    assert out["ok"] is False and fx.positions == {} and out["final"]["open_positions"] == []
    assert any(c["step"] == "run" and not c["ok"] for c in d.checks)


def test_interrupt_closes_the_position_then_reraises(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)

    def stop(*a, **k):
        raise KeyboardInterrupt()
    d.resize = stop
    try:
        d.run(45000.0, 45900.0, T0)
        raised = False
    except KeyboardInterrupt:
        raised = True
    assert raised and fx.positions == {} and not [a for a in fx.algos.values() if a["algoStatus"] == "NEW"]


# ---------------------------------------------------------------------- isolation and safety
def test_steps_two_to_five_can_never_send_a_market_order(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    assert d.open(45000.0, T0)
    tape.allowed = rp.PROTECTION_ONLY
    leg = d.leg
    for kind in ("entry", "exit"):
        try:
            ex.client.gate(kind, dict(symbol="BTCUSDT"))
            sent = True
        except Exception:  # noqa: BLE001
            sent = False
        assert not sent
    assert [k for k, _ in tape.refused] == ["entry", "exit"] and leg["state"] == "OPEN"


def test_drill_uses_its_own_id_folder_and_guard_and_leaves_every_production_file_untouched(tmp_path):
    fx, s, prod, guard, tape, ex, d = world(tmp_path)
    before = rp.protected_files(s.state_dir)
    out = d.run(45000.0, 45900.0, T0)
    assert out["ok"], failed(d)
    assert rp.protected_files(s.state_dir) == before
    assert not (s.state_dir / "HALT.json").exists() and not (s.state_dir / "safety_alerts.json").exists()
    assert all(r["client_id"].split("-")[1] in ("98",) or r["client_id"].startswith("CANCEL-") for r in ex.journal.records)
    assert (rp.drill_folder(s.state_dir) / "exec_legs.json").exists()
    assert ex.book.positions == {}
    assert guard.halted() is None and guard.alerts() == {}                   # drill guard cleared again at the end (evidence kept in result)
    ev = out["failure_evidence"]                                              # the alert/halt seen in step 5 are kept as evidence
    assert "PROTECTION COULD NOT BE RESTORED" in ev["alert"] and ev["halt"]["source"] == "exit-failed"
    assert out["cleanup_guard"]["halt"] is not None


def test_only_approved_request_shapes_are_sent(tmp_path):
    fx, s, prod, guard, tape, ex, d, out = run(tmp_path)
    assert out["ok"], failed(d)
    kinds = {w for w in out["writes"]}
    assert kinds <= {"entry", "exit", "stop", "take_profit", "cancel"}
    assert out["writes"].count("entry") == 1 and out["writes"].count("exit") == 1          # exactly two market orders in the whole drill
