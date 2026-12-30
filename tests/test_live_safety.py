"""Emergency stop, daily loss protection and restart-recovery checks. Nothing here sends orders; nothing touches the network."""
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pandas as pd
import pytest

from src.live import demo as dm
from src.live import safety as sf
from src.live.monitor import Monitor
from tests.test_live_demo import FUT_OK, SPOT_OK, _NoFeed, settings

ROOT = Path(sf.__file__).resolve().parents[2]


class Clock:
    def __init__(self, t="2026-12-22 08:00"):
        self.t = pd.Timestamp.now(tz="UTC") if t == "now" else pd.Timestamp(t, tz="UTC")

    def __call__(self):
        return self.t

    def add(self, **kw):
        self.t += pd.Timedelta(**kw)


def guard(tmp_path, clock=None, **kw):
    return sf.SafetyGuard(tmp_path, clock=clock or Clock(), **kw)


# ------------------------------------------------------------------ halt file
def test_halt_is_persistent_keeps_the_first_reason_and_needs_a_deliberate_resume(tmp_path):
    g = guard(tmp_path)
    assert g.halted() is None
    assert g.halt("first reason", "manual") is True and g.halt("second reason", "auto") is False
    g2 = guard(tmp_path)                                               # "restart": a new object, same folder
    assert g2.halted()["reason"] == "first reason" and g2.halted()["source"] == "manual"
    assert g2.resume("test") is True and guard(tmp_path).halted() is None
    assert g2.resume("test") is False                                  # nothing left to clear


def test_unreadable_halt_file_counts_as_halted(tmp_path):
    (tmp_path / sf.HALT_FILE).write_text("{ not json")
    assert guard(tmp_path).halted()["source"] == "system"


def test_halt_events_are_logged(tmp_path):
    g = guard(tmp_path)
    g.halt("x", "manual")
    g.resume("manual")
    ev = json.loads((tmp_path / sf.EVENT_FILE).read_text())
    assert [e["kind"] for e in ev] == ["halt", "resume"]


# ------------------------------------------------------------------ daily loss limit (2%)
def test_daily_loss_limit_halts_at_two_percent_not_before(tmp_path):
    g = guard(tmp_path, loss_limit=0.02)
    g.check_equity(5000.0)                                             # first reading of the day = baseline
    g.check_equity(4905.1)                                             # -1.898%
    assert g.halted() is None and g.loss_today == pytest.approx(0.01898, abs=1e-5)
    g.check_equity(4900.0)                                             # -2.000%
    assert g.halted() and g.halted()["source"] == "loss-limit" and "2%" in g.halted()["reason"]


def test_profit_never_halts_and_gain_then_drop_is_measured_from_the_start_of_day(tmp_path):
    g = guard(tmp_path)
    g.check_equity(5000.0); g.check_equity(5400.0); g.check_equity(5000.0)
    assert g.halted() is None                                          # back to the start is a 0% loss, not a 7% one


def test_new_utc_day_takes_a_new_baseline(tmp_path):
    c = Clock("2026-12-22 23:00")
    g = guard(tmp_path, clock=c)
    g.check_equity(5000.0); g.check_equity(4950.0)
    c.add(hours=2)                                                     # next UTC day
    g.check_equity(4950.0)
    assert g.loss_today == 0 and g.halted() is None
    assert json.loads((tmp_path / sf.STATE_FILE).read_text())["start_equity"] == 4950.0


def test_baseline_survives_a_restart_and_a_resume(tmp_path):
    c = Clock()
    guard(tmp_path, clock=c).check_equity(5000.0)
    g = guard(tmp_path, clock=c)
    g.check_equity(4890.0)                                             # -2.2% measured against the saved baseline
    assert g.halted()
    g.resume()
    g.check_equity(4890.0)                                             # the same baseline: the day's loss is still over the limit
    assert g.halted()["source"] == "loss-limit" and g.loss_today == pytest.approx(0.022)


@pytest.mark.parametrize("eq", [None, 0, 0.0, -5])
def test_empty_or_unknown_equity_is_ignored(tmp_path, eq):
    g = guard(tmp_path)
    g.check_equity(eq)
    assert g.halted() is None and g.loss_today is None


def test_other_automatic_halts(tmp_path):
    c = Clock()
    g = guard(tmp_path / "m", clock=c)
    g.check_margin(300.0, 5000.0)                                      # 6%: fine
    assert g.halted() is None
    g.check_margin(200.0, 5000.0)                                      # 4% < 5%
    assert g.halted()["source"] == "margin"

    g = guard(tmp_path / "c", clock=c, max_disconnect_s=600)
    g.check_connection(c().timestamp() - 300)
    assert g.halted() is None
    g.check_connection(c().timestamp() - 700)
    assert g.halted()["source"] == "connection"
    g = guard(tmp_path / "c2", clock=c)                                # never connected since the app started
    c.add(minutes=11)
    g.check_connection(None)
    assert g.halted()["source"] == "connection"

    g = guard(tmp_path / "e", max_order_errors=3)
    g.record_order_result(False); g.record_order_result(False); g.record_order_result(True); g.record_order_result(False)
    assert g.halted() is None                                          # a success resets the streak
    g.record_order_result(False); g.record_order_result(False)
    assert g.halted()["source"] == "order-errors"


# ------------------------------------------------------------------ reconciliation (restart recovery)
def leg(sym="BTCUSDT", side="LONG", qty="0.0123", k=1):
    ids = {t: f"{t}-{k}-BTC-L-26122208-V2" for t in "ESX"}
    return dict(symbol=sym, pside=side, qty=qty, ids=ids)


def exchange(positions=None, algo=(), orders=()):
    return dict(positions=positions or {}, algo=[dict(clientAlgoId=a, symbol="BTCUSDT") for a in algo],
                open_orders=[dict(clientOrderId=o, symbol="BTCUSDT") for o in orders])


def kinds(r):
    return sorted(f.kind for f in r.findings)


def test_live_comparison_matching_state_is_clean():
    lg = {"1:BTC": leg()}
    r = sf.reconcile(lg, exchange({("BTCUSDT", "LONG"): 0.0123}, algo=[lg["1:BTC"]["ids"]["S"]]), True)
    assert r.ok and not r.halt and r.findings == []


def test_hedge_legs_of_several_strategies_are_summed_per_symbol_and_side():
    lg = {"2:BTC": leg(k=2), "3:BTC": leg(qty="0.0050", k=3), "9:BTC": leg(side="SHORT", qty="0.002", k=9)}
    algo = [g["ids"]["S"] for g in lg.values()]
    r = sf.reconcile(lg, exchange({("BTCUSDT", "LONG"): 0.0173, ("BTCUSDT", "SHORT"): 0.002}, algo=algo), True)
    assert r.ok


def test_position_we_did_not_open_halts_and_is_never_auto_closed():
    r = sf.reconcile({}, exchange({("ETHUSDT", "LONG"): 1.0}), True)
    f = r.findings[0]
    assert kinds(r) == ["orphan_position"] and r.halt and "never auto-closed" in f.action


def test_quantity_mismatch_halts():
    r = sf.reconcile({"1:BTC": leg()}, exchange({("BTCUSDT", "LONG"): 0.02}, algo=[]), True)
    assert "quantity_mismatch" in kinds(r) and r.halt


def test_position_gone_from_exchange_is_a_warning_with_a_plan_to_record_the_exit():
    r = sf.reconcile({"1:BTC": leg()}, exchange({}), True)
    assert kinds(r) == ["missing_position"] and not r.halt and not r.ok and "record the exit" in r.findings[0].action


def test_a_missing_stop_is_found_and_a_replacement_is_planned():
    lg = {"1:BTC": leg()}
    r = sf.reconcile(lg, exchange({("BTCUSDT", "LONG"): 0.0123}, algo=[]), True)
    assert kinds(r) == ["missing_protection"] and "stop-loss" in r.findings[0].text and r.findings[0].data == {"leg": "1:BTC"}
    r = sf.reconcile(lg, exchange({("BTCUSDT", "LONG"): 0.0123}, algo=["T-1-BTC-L-26122208-V2", lg["1:BTC"]["ids"]["S"]]), True)
    assert kinds(r) == ["foreign_orders"] and r.halt                    # Version 2 never makes a take-profit: that one is not ours


def test_stray_protective_order_of_ours_is_flagged_and_a_foreign_order_halts_but_is_never_touched():
    r = sf.reconcile({}, exchange({}, algo=["S-9-ADA-L-26122201-V2", "my-own-stop"], orders=[]), True)
    assert kinds(r) == ["foreign_orders", "orphan_protection"] and r.halt
    f = next(f for f in r.findings if f.kind == "foreign_orders")
    assert f.severity == "halt" and "my-own-stop" in f.text and "never cancelled" in f.action
    assert not sf.reconcile({}, exchange({}, algo=["S-9-ADA-L-26122201-V2"]), True).halt                    # our own leftover: a warning, as before


def test_dry_run_expects_nothing_on_the_exchange_and_does_not_compare_hypothetical_legs():
    lg = {"1:BTC": leg()}                                              # hypothetical, never sent
    assert sf.reconcile(lg, exchange({}), False).findings == [] and sf.reconcile(lg, exchange({}), False).ok
    r = sf.reconcile(lg, exchange({("SOLUSDT", "LONG"): 3.0}, algo=["S-1-BTC-L-26122208-V2"]), False)
    assert kinds(r) == ["unexpected_order", "unexpected_position"] and not r.halt     # reported, but no halt in dry run


def test_parse_exchange_state_is_tolerant_and_flatten_plan_is_plan_only_for_our_orders():
    pr = [dict(symbol="BTCUSDT", positionSide="LONG", positionAmt="0.0123"), dict(symbol="BTCUSDT", positionSide="SHORT", positionAmt="0"),
          dict(symbol="ETHUSDT", positionSide="SHORT", positionAmt="-0.5"), dict(symbol="X", positionAmt="oops")]
    ex = sf.parse_exchange_state(pr, [dict(clientAlgoId="S-1-BTC-L-26122208-V2", symbol="BTCUSDT"), dict(clientAlgoId="mine", symbol="BTCUSDT")],
                                 [dict(clientOrderId="E-1", symbol="BTCUSDT")])
    assert ex["positions"] == {("BTCUSDT", "LONG"): 0.0123, ("ETHUSDT", "SHORT"): 0.5}
    plan = sf.flatten_plan(ex)
    assert plan == [dict(action="cancel_conditional", symbol="BTCUSDT", clientAlgoId="S-1-BTC-L-26122208-V2"),
                    dict(action="close_position_market", symbol="BTCUSDT", side="SELL", positionSide="LONG", quantity=0.0123),
                    dict(action="close_position_market", symbol="ETHUSDT", side="BUY", positionSide="SHORT", quantity=0.5)]


# ------------------------------------------------------------------ wiring: demo account -> safety -> monitor -> dashboard
def handler_factory(futures_balance, positions=(), algo=(), orders=()):
    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if req.method != "GET":
            raise AssertionError("only GET is allowed")
        if req.url.host == "demo-api.binance.com":
            return httpx.Response(200, json=SPOT_OK)
        return httpx.Response(200, json={"/fapi/v3/balance": futures_balance, "/fapi/v3/positionRisk": list(positions),
                                         "/fapi/v1/openAlgoOrders": list(algo), "/fapi/v1/openOrders": list(orders)}[p])
    return handler


def bal(wallet, avail=None, upnl=0.0):
    return [dict(asset="USDT", balance=str(wallet), availableBalance=str(wallet if avail is None else avail), crossUnPnl=str(upnl))]


def rig(tmp_path, balance, **kw):
    from src.live.execution import DryRunExecutor, SymbolRules  # noqa: F401
    from src.config import ExecConfig
    acct = dm.DemoAccount(settings(), transport=httpx.MockTransport(handler_factory(balance, **kw)), read_exchange=True)
    acct.refresh()
    clock = Clock("now")                                              # the demo account stamps real time
    g = sf.SafetyGuard(tmp_path, clock=clock)
    dry = DryRunExecutor(tmp_path / "dry", ExecConfig(), {}, 0.0, 5000.0)
    m = Monitor(settings(state_dir=tmp_path / "paper"), feed=_NoFeed(), demo=acct, dryrun=dry, safety=g)
    return m, g, acct


def test_demo_account_reads_positions_and_orders_only_when_asked_and_with_gets_only(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000), positions=[dict(symbol="BTCUSDT", positionSide="LONG", positionAmt="0.01")])
    ex = acct.state()["exchange"]
    assert ex["ok"] and ex["positions"] == {("BTCUSDT", "LONG"): 0.01}
    plain = dm.DemoAccount(settings(), transport=httpx.MockTransport(handler_factory(bal(5000))))
    plain.refresh()
    assert plain.state()["exchange"] is None


def test_monitor_halts_on_a_two_percent_loss_and_shows_it_on_the_dashboard(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000))
    m._safety_tick()
    assert g.halted() is None
    acct._client._http = httpx.Client(transport=httpx.MockTransport(handler_factory(bal(4800, upnl=-10))))     # equity 4790: -4.2%
    acct.refresh()
    m._safety_tick()
    snap = m.build_snapshot()
    assert g.halted()["source"] == "loss-limit"
    assert snap["safety"]["halted"]["source"] == "loss-limit" and snap["safety"]["loss_limit_pct"] == 2.0
    row = next(c for c in snap["connections"] if c["name"] == "Safety checks")
    assert row["status"] == "blocked" and "HALTED" in row["detail"]


def test_monitor_reports_clean_recovery_check_and_halts_nothing_for_an_empty_exchange(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000))
    m._safety_tick()
    snap = m.build_snapshot()
    assert g.halted() is None and snap["safety"]["reconcile"]["ok"] is True and snap["safety"]["halted"] is None
    assert next(c for c in snap["connections"] if c["name"] == "Safety checks")["status"] == "connected"


def test_unexpected_exchange_position_is_shown_as_a_warning_in_dry_run(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000), positions=[dict(symbol="SOLUSDT", positionSide="LONG", positionAmt="3")])
    m._safety_tick()
    snap = m.build_snapshot()
    assert snap["safety"]["reconcile"]["ok"] is False and g.halted() is None
    assert next(c for c in snap["connections"] if c["name"] == "Safety checks")["status"] == "partial"


def test_low_free_margin_halts(tmp_path):
    m, g, acct = rig(tmp_path, bal(5000, avail=100))
    m._safety_tick()
    assert g.halted()["source"] == "margin"


def test_a_failing_check_halts_visibly_instead_of_stopping_the_loop(tmp_path, monkeypatch):
    m, g, acct = rig(tmp_path, bal(5000))
    monkeypatch.setattr(g, "check_equity", lambda e: 1 / 0)
    m._safety_tick()
    assert g.halted()["source"] == "system"


def test_halted_means_no_new_entries_but_open_positions_keep_their_exits(tmp_path):
    import dataclasses
    from src.config import ExecConfig
    from src.live.book import Signal
    from src.live.execution import DryRunExecutor, SymbolRules
    from decimal import Decimal
    rules = {"BTCUSDT": SymbolRules("BTCUSDT", Decimal("0.1"), Decimal("0.0001"), Decimal("0.0001"), Decimal("50"))}
    d = DryRunExecutor(tmp_path, ExecConfig(), rules, 0.0, 5000.0)
    T0 = pd.Timestamp("2026-12-22 08:20", tz="UTC")
    s = Signal(1, "Trend following", "1d", T0 - pd.Timedelta(days=1), {"BTC": 1.0}, {"BTC": 500.0})
    d.step(T0, [s], {"BTC": 45000.0}, {}, prices_ok=True)                           # open position, journaled
    halted = [dataclasses.replace(s, fresh=False)]                                  # what the monitor passes while halted
    d.step(T0 + pd.Timedelta(minutes=5), halted, {"BTC": 43000.0}, {}, prices_ok=True)    # stop-loss still works
    assert not d.book.positions and d.book.closed[-1]["reason"] == "sl"
    n = len(d.journal.records)
    d.step(T0 + pd.Timedelta(hours=2), halted, {"BTC": 45000.0}, {}, prices_ok=True)      # new hour: still no entry while halted
    assert len(d.journal.records) == n and not d.book.positions
    d.step(T0 + pd.Timedelta(hours=2, minutes=1), [dataclasses.replace(s, fresh=True)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert len(d.book.positions) == 1                                               # after resume entries work again


def test_snapshot_without_safety_is_unchanged():
    snap = Monitor(settings(), feed=_NoFeed()).build_snapshot()
    assert snap["safety"] is None and len(snap["connections"]) == 2


# ------------------------------------------------------------------ the command-line emergency stop
def cli(tmp_path, *args):
    import os
    env = dict(os.environ, V2_STATE_DIR=str(tmp_path), V2_BINANCE_TRADING_MODE="demo")
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "emergency_stop.py"), *args], capture_output=True, text=True, env=env,
                          timeout=60, cwd=str(ROOT))


def test_cli_halt_status_and_resume(tmp_path):
    assert "not halted" in cli(tmp_path, "status").stdout
    r = cli(tmp_path, "halt", "testing", "the", "stop")
    assert r.returncode == 0 and (tmp_path / sf.HALT_FILE).exists()
    assert "HALTED" in cli(tmp_path, "status").stdout and "testing the stop" in cli(tmp_path, "status").stdout
    r = cli(tmp_path, "resume")
    assert r.returncode == 1 and (tmp_path / sf.HALT_FILE).exists()                 # needs --yes
    r = cli(tmp_path, "resume", "--yes")
    assert r.returncode == 0 and not (tmp_path / sf.HALT_FILE).exists()
    assert "not halted" in cli(tmp_path, "status").stdout


def test_the_safety_module_cannot_send_anything():
    import inspect
    src = inspect.getsource(sf)
    for bad in ("httpx", "requests", "ccxt", "socket", "urllib", ".post(", "POST"):
        assert bad not in src
    for name in ("scripts/emergency_stop.py", "src/live/close_all.py"):          # close-all has no order code of its own: it uses the executor and its gates
        text = (ROOT / name).read_text(encoding="utf-8")
        for bad in ("httpx", "requests.", ".post(", ".request(", "POST", "DELETE", "/fapi/v1/order", "OrderClient"):
            assert bad not in text, f"{name}: {bad}"


# ---------------------------------------------------------------- multi-asset account: only the USDT settlement balance counts
def multi(usdt=9999.6, usdt_avail=None, upnl=0.0, usdc=10000.0, btc=0.02):
    return [dict(asset="BTC", balance=str(btc), availableBalance=str(btc), crossUnPnl="0"),
            dict(asset="USDC", balance=str(usdc), availableBalance=str(usdc), crossUnPnl="0"),
            dict(asset="USDT", balance=str(usdt), availableBalance=str(usdt if usdt_avail is None else usdt_avail), crossUnPnl=str(upnl))]


def test_equity_available_and_unrealized_use_usdt_only_and_others_are_listed_separately():
    acct = dm.DemoAccount(settings(), transport=httpx.MockTransport(handler_factory(multi())))
    acct.refresh()
    f = acct.state()["futures"]
    assert f["settle_asset"] == "USDT"
    assert f["equity"] == pytest.approx(9999.6) and f["available"] == pytest.approx(9999.6) and f["unrealized_total"] == 0
    assert sorted(a["asset"] for a in f["other_assets"]) == ["BTC", "USDC"]
    assert dm.usdt_numbers(f) == (pytest.approx(9999.6), pytest.approx(9999.6), 0.0)


def test_usdt_numbers_none_when_read_failed_and_zero_when_no_usdt_row():
    assert dm.usdt_numbers(None) is None and dm.usdt_numbers(dict(ok=False)) is None
    assert dm.usdt_numbers(dict(ok=True, balances=[dict(asset="USDC", wallet=10000.0, available=10000.0, unrealized=0.0)])) == (0.0, 0.0, 0.0)


def test_other_assets_do_not_move_equity_or_trigger_the_loss_limit(tmp_path):
    m, g, acct = rig(tmp_path, multi())
    m._safety_tick()
    assert g.halted() is None and g.view()["start_equity"] == pytest.approx(9999.6)       # not 20,000
    # USDC and BTC balances change a lot; USDT is unchanged: nothing happens
    acct._client._http = httpx.Client(transport=httpx.MockTransport(handler_factory(multi(usdc=0.0, btc=0.0))))
    acct.refresh()
    m._safety_tick()
    assert g.halted() is None and g.loss_today == pytest.approx(0.0)


def test_two_percent_limit_is_measured_on_usdt_equity_only(tmp_path):
    m, g, acct = rig(tmp_path, multi())
    m._safety_tick()
    limit_usdt = 9999.6 * 0.02                                                              # 199.99, not 400 (2% of 20,000)
    acct._client._http = httpx.Client(transport=httpx.MockTransport(handler_factory(multi(usdt=9999.6 - limit_usdt + 1))))   # -1.98%
    acct.refresh()
    m._safety_tick()
    assert g.halted() is None and g.loss_today == pytest.approx(0.0198, abs=1e-4)
    acct._client._http = httpx.Client(transport=httpx.MockTransport(handler_factory(multi(usdt=9999.6 - limit_usdt - 1))))   # -2.02%
    acct.refresh()
    m._safety_tick()
    assert g.halted()["source"] == "loss-limit" and "9,999.60" in g.halted()["reason"]


def test_margin_check_ignores_other_assets_available_balance(tmp_path):
    m, g, acct = rig(tmp_path, multi(usdt_avail=100.0))        # USDT free margin 1%; USDC/BTC would hide it if summed
    m._safety_tick()
    assert g.halted()["source"] == "margin"


def test_demo_dashboard_pnl_is_zero_with_usdc_and_btc_present_and_lists_them_separately(tmp_path):
    from src.live import executor as ex
    m, g, acct = rig(tmp_path, multi())
    ex.write_arm(m.s.state_dir, ex.ArmState(symbols=["BTCUSDT"], max_order_notional=1100, max_total_notional=9999.6,
                                            baseline_equity=9999.6, capital_per_strategy=1111.07,
                                            armed_at="2026-12-22T00:00:00+00:00"))
    class _E:
        trades = []
        def effective_trades(self): return []
        def recent_trades(self): return []
        def open_rows(self, px): return []
    m.executor = _E()
    acct_view = m._demo_trading_view({})["account"]
    assert acct_view["balance"] == pytest.approx(9999.6) and acct_view["pnl_total"] == pytest.approx(0.0)
    assert acct_view["start_balance"] == pytest.approx(9999.6)
    demo = m._demo_view()["futures"]
    assert {a["asset"] for a in demo["other_assets"]} == {"BTC", "USDC"} and demo["equity"] == pytest.approx(9999.6)


# ------------------------------------------------------------------ halts that clear themselves
def rec_at(c, findings=()):
    return sf.Reconciliation(findings=list(findings), mode="live comparison", checked_at=c().isoformat())


BAD = sf.Finding("quantity_mismatch", "halt", "BTCUSDT LONG: expected 1, exchange has 2")


def test_reconciliation_halt_clears_after_three_clean_checks_and_two_minutes(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    g.check_reconciliation(rec_at(c, [BAD]))
    assert g.halted()["source"] == "reconcile"
    for _ in range(3):                                                 # 3 clean checks, but only 60 s after the halt
        c.add(seconds=20)
        r = rec_at(c)
        g.check_reconciliation(r); g.check_reconciliation(r)           # reported twice: counts once
    assert g.halted()
    c.add(seconds=60)
    g.check_reconciliation(rec_at(c))
    assert g.halted() is None
    assert json.loads((tmp_path / sf.EVENT_FILE).read_text())[-1]["text"].startswith("auto:")


def test_a_new_mismatch_restarts_the_count(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    g.check_reconciliation(rec_at(c, [BAD]))
    for findings in ([], [], [BAD], [], []):
        c.add(minutes=1)
        g.check_reconciliation(rec_at(c, findings))
    assert g.halted()
    c.add(minutes=1)
    g.check_reconciliation(rec_at(c))
    assert g.halted() is None


def test_auto_resume_keeps_the_daily_loss_baseline(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    g.check_equity(5000.0)
    g.check_reconciliation(rec_at(c, [BAD]))
    for _ in range(3):
        c.add(minutes=1)
        g.check_reconciliation(rec_at(c))
    assert g.halted() is None
    g.check_equity(4900.0)                                             # -2% from the start of the day still halts
    assert g.halted()["source"] == "loss-limit"


@pytest.mark.parametrize("source", ["manual", "loss-limit", "margin", "order-errors", "unknown-order", "exit-failed", "system"])
def test_other_halts_never_clear_themselves(tmp_path, source):
    c = Clock()
    g = guard(tmp_path, clock=c)
    g.halt("x", source)
    for _ in range(10):
        c.add(minutes=1)
        g.check_reconciliation(rec_at(c))
        g.check_connection(c().timestamp())
    assert g.halted()["source"] == source


def test_reconciliation_halt_stays_while_a_position_needs_attention(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c)
    g.check_reconciliation(rec_at(c, [BAD]))
    (tmp_path / sf.ALERT_FILE).write_text(json.dumps({"1:BTC": dict(text="exit failed", time=None)}))
    for _ in range(5):
        c.add(minutes=1)
        g.check_reconciliation(rec_at(c))
    assert g.halted()


def test_connection_halt_clears_after_two_minutes_reachable(tmp_path):
    c = Clock()
    g = guard(tmp_path, clock=c, max_disconnect_s=600)
    g.check_connection(c().timestamp() - 700)
    assert g.halted()["source"] == "connection"
    c.add(seconds=30)
    g.check_connection(c().timestamp() - 400)                          # still not reachable
    c.add(seconds=30)
    g.check_connection(c().timestamp() - 5)                            # reachable again
    c.add(seconds=60)
    g.check_connection(c().timestamp() - 5)
    assert g.halted()
    c.add(seconds=60)
    g.check_connection(c().timestamp() - 5)
    assert g.halted() is None
