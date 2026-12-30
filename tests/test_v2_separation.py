"""Phase 0: Version 2 keeps its settings, files, orders, account and prices apart from Version 1. No network."""
import json
import logging
import os

import httpx
import pandas as pd
import pytest

from src.live import demo as dm
from src.live import executor as exm
from src.live import instance as inst
from src.live import orders as od
from src.live import safety as sf
from src.live import settings as st
from src.live import venue as vn
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_orders import H, T0, open_trade, rig, sig

M = pd.Timedelta(minutes=1)
EMPTY = dict(ok=True, error="", account="acct-1", positions={}, algo=[], open_orders=[])


def reading(fx=None, **kw):
    return dict(EMPTY, **(fx.state() if fx else {}), **kw)


# ====================================================================== settings
@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for k in list(os.environ):
        if k.startswith("V2_") or k in ("BINANCE_DEMO_API_KEY", "BINANCE_DEMO_API_SECRET", "EXECUTION_MODE", "LIVE_PORT", "STRAT_STATE_DIR"):
            monkeypatch.delenv(k)
    monkeypatch.setattr(st, "ROOT", tmp_path)
    return monkeypatch


def test_version_1_settings_are_never_picked_up(clean_env, tmp_path):
    for k, v in dict(BINANCE_DEMO_API_KEY="v1-key", BINANCE_DEMO_API_SECRET="v1-secret", BINANCE_TRADING_MODE="demo", EXECUTION_MODE="demo",
                     LIVE_PORT="8765", STRAT_STATE_DIR=str(tmp_path / "state")).items():
        clean_env.setenv(k, v)
    (tmp_path / ".env").write_text("BINANCE_DEMO_API_KEY=v1-file-key\nV2_BINANCE_DEMO_API_KEY=wrong-file\nEXECUTION_MODE=demo\n")
    s = st.LiveSettings.from_env()
    assert not s.keys_configured and s.execution_mode == "off" and s.binance_trading_mode == ""
    assert s.port == 8766 and s.state_dir == tmp_path / "state_v2"


def test_v1_names_inside_the_v2_file_are_ignored_and_reported_without_their_values(clean_env, tmp_path, caplog):
    (tmp_path / ".env.v2").write_text("BINANCE_DEMO_API_KEY=pasted-secret-value\nV2_EXECUTION_MODE=dryrun\n")
    with caplog.at_level(logging.WARNING):
        s = st.LiveSettings.from_env()
    os.environ.pop("V2_EXECUTION_MODE", None)
    assert not s.keys_configured and s.execution_mode == "dryrun" and "BINANCE_DEMO_API_KEY" not in os.environ
    assert "BINANCE_DEMO_API_KEY" in caplog.text and "pasted-secret-value" not in caplog.text


def test_config_file_then_environment_wins(clean_env, tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "v2.toml").write_text('[dashboard]\nport = 9001\n[bot]\ndaily_loss_limit = 0.01\nenter_existing_signals = false\n[state]\ndir = "other"\n')
    s = st.LiveSettings.from_env()
    assert (s.port, s.loss_limit, s.enter_existing_signals, s.state_dir) == (9001, 0.01, False, tmp_path / "other")
    clean_env.setenv("V2_PORT", "9002")
    assert st.LiveSettings.from_env().port == 9002


def test_version_1s_dashboard_port_is_refused(clean_env):
    clean_env.setenv("V2_PORT", "8765")
    with pytest.raises(ValueError, match="Version 1"):
        st.LiveSettings.from_env()


def test_the_shipped_config_matches_the_built_in_defaults():
    from pathlib import Path
    cfg = st.load_config(Path(__file__).resolve().parents[1] / "config" / "v2.toml")
    d = st.LiveSettings()
    assert cfg["dashboard"] == dict(host=d.host, port=d.port) and cfg["state"]["dir"] == st.DEFAULT_STATE_DIR
    assert cfg["bot"] == dict(poll_seconds=d.poll_seconds, reference_capital=d.reference_capital, enter_existing_signals=d.enter_existing_signals,
                              daily_loss_limit=d.loss_limit, dryrun_assumed_equity=d.dryrun_assumed_equity)


# ====================================================================== the state folder
def test_a_new_folder_is_marked_and_reused(tmp_path):
    d = tmp_path / "state_v2"
    m = inst.claim_state_dir(d)
    assert m["instance"] == "v2" and m["first_start"] is None and not inst.initialized(d)
    assert inst.claim_state_dir(d) == m


def test_version_1s_state_folder_is_refused_and_left_untouched(tmp_path):
    (tmp_path / "ARMED.json").write_text("{}")
    with pytest.raises(inst.NotOurState):
        inst.claim_state_dir(tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["ARMED.json"]


@pytest.mark.parametrize("text", ["", "{half", "[]", '{"instance": "v1"}'])
def test_a_damaged_or_foreign_marker_is_never_taken_for_a_first_start(tmp_path, text):
    (tmp_path / inst.MARKER_FILE).write_text(text)
    c = inst.StartupCheck(tmp_path)
    assert c.check(EMPTY).status == "refused" and not inst.initialized(tmp_path)
    assert (tmp_path / inst.MARKER_FILE).read_text() == text


# ====================================================================== first start ever
def test_first_start_on_an_empty_account_passes_and_is_saved(tmp_path):
    r = inst.StartupCheck(tmp_path).check(EMPTY)
    assert (r.status, r.first) == ("ok", True) and inst.initialized(tmp_path)
    assert json.loads((tmp_path / inst.MARKER_FILE).read_text())["first_start"]["account"] == "acct-1"
    r = inst.StartupCheck(tmp_path).check(EMPTY)                                     # the next start is a restart, not a first start
    assert (r.status, r.first) == ("ok", False)


@pytest.mark.parametrize("found", [dict(positions={("BTCUSDT", "LONG"): 0.01}), dict(algo=[dict(clientAlgoId="S-3-BTC-L-26122805", symbol="BTCUSDT")]),
                                   dict(open_orders=[dict(clientOrderId="web_abc", symbol="ETHUSDT")])])
def test_first_start_refuses_an_account_that_is_not_empty(tmp_path, found):
    c = inst.StartupCheck(tmp_path)
    r = c.check(dict(EMPTY, **found))
    assert r.status == "refused" and "EMPTY" in r.text and len(r.reasons) == 1 and not inst.initialized(tmp_path)
    assert c.check(EMPTY).status == "refused"                                       # decided for this run: a person looks, then restarts
    assert inst.StartupCheck(tmp_path).check(EMPTY).status == "ok"                   # and the real first start is still possible


@pytest.mark.parametrize("ex", [None, {}, dict(ok=False, error="timed out")])
def test_an_unreadable_account_decides_nothing_and_is_asked_again(tmp_path, ex):
    c = inst.StartupCheck(tmp_path)
    assert c.check(ex).status == "unreadable" and not c.passed and not inst.initialized(tmp_path)
    assert c.check(EMPTY).status == "ok"


def test_a_crash_while_saving_the_first_start_leaves_it_undone_not_half_done(tmp_path, monkeypatch):
    inst.claim_state_dir(tmp_path)
    monkeypatch.setattr(inst, "replace_with_retry", lambda *a: (_ for _ in ()).throw(OSError("power cut")))
    assert not inst.StartupCheck(tmp_path).check(EMPTY).status == "ok" and not inst.initialized(tmp_path)
    monkeypatch.undo()
    r = inst.StartupCheck(tmp_path).check(EMPTY)
    assert (r.status, r.first) == ("ok", True)


def test_trading_records_without_a_first_start_are_refused(tmp_path):
    inst.claim_state_dir(tmp_path)
    (tmp_path / "ARMED.json").write_text("{}")
    assert inst.StartupCheck(tmp_path).check(EMPTY).status == "refused"


def test_no_order_can_be_sent_before_the_first_start_check_even_when_armed(tmp_path):
    ex, fx, g = rig(tmp_path)
    (tmp_path / "state" / inst.MARKER_FILE).unlink()
    ex.step(T0, [sig()], {"BTC": 45000.0}, {}, prices_ok=True)
    assert not fx.writes() and not fx.positions and not ex.legs


# ====================================================================== restart with V2's own trades
def v2_state(tmp_path):
    """The real layout: <state>/demo_exec holds the executor's records."""
    return open_trade(tmp_path, folder="state/demo_exec")


def test_restart_recognises_its_own_position_and_orders_and_reconciles_clean(tmp_path):
    ex, fx, g = v2_state(tmp_path)
    r = inst.StartupCheck(tmp_path / "state").check(reading(fx))
    assert r.status == "ok" and not r.first and "every position (1)" in r.text
    ex2, _, g2 = rig(tmp_path, fx=fx, folder="state/demo_exec")                      # a new process
    n = len(fx.writes())
    assert ex2.reconcile_and_repair(fx.state(), T0 + H).ok and g2.halted() is None and "1:BTC" in ex2.legs and len(fx.writes()) == n


def test_restart_accepts_less_than_recorded_because_a_stop_may_have_fired(tmp_path):
    ex, fx, g = v2_state(tmp_path)
    fx.trigger(ex.legs["1:BTC"]["ids"]["S"])
    assert not fx.positions and inst.StartupCheck(tmp_path / "state").check(reading(fx)).status == "ok"


def test_restart_accepts_an_entry_whose_answer_was_lost(tmp_path):
    ex, fx, g = rig(tmp_path, folder="state/demo_exec")
    fx.script = [("POST", od.ORDER, "timeout_processed")] + [("GET", od.ORDER, ("http", 500, None))] * 6
    ex.step(T0, [sig()], {"BTC": 45000.0}, {}, prices_ok=True)
    assert ex.legs["1:BTC"]["state"] == "UNKNOWN" and fx.positions
    assert inst.StartupCheck(tmp_path / "state").check(reading(fx)).status == "ok"


class Crash(BaseException):
    """The program ends here."""


def _raise(*a, **k):
    raise Crash()


CRASH_POINTS = ["before_send", "_complete_entry", "_entry_fill", "_protect", "after_stop", "_confirm_protection"]


def crashed_entry(tmp_path, where):
    ex, fx, g = rig(tmp_path, folder="state/demo_exec")
    if where.startswith("_"):
        setattr(ex, where, _raise)
    else:
        real = ex._send

        def send(cid, *a, **k):
            if where == "before_send":
                raise Crash()
            r = real(cid, *a, **k)
            if cid.startswith("S-"):
                raise Crash()
            return r
        ex._send = send
    with pytest.raises(Crash):
        ex.step(T0, [sig()], {"BTC": 45000.0}, {}, prices_ok=True)
    return fx


def live_stops(fx):
    return [k for k, a in fx.algos.items() if a["algoStatus"] == "NEW" and k.startswith("S")]


@pytest.mark.parametrize("where", CRASH_POINTS)
def test_a_crash_at_any_point_of_an_entry_leaves_a_protected_trade_or_none_after_the_restart(tmp_path, where):
    fx = crashed_entry(tmp_path, where)
    assert inst.StartupCheck(tmp_path / "state").check(reading(fx)).status == "ok"
    ex2, _, g2 = rig(tmp_path, fx=fx, folder="state/demo_exec")
    later = T0 + 2 * H
    ex2.resolve_unfinished_orders(later)
    for i in range(3):
        assert not ex2.reconcile_and_repair(fx.state(), later + (i + 1) * M).halt
        ex2.step(later + (i + 1) * M, [sig(fresh=False)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert g2.halted() is None
    if where == "before_send":
        assert not fx.positions and not ex2.legs and not live_stops(fx)
        return
    leg = ex2.legs["1:BTC"]
    assert fx.positions == {("BTCUSDT", "LONG"): 0.0123} and live_stops(fx) == [leg["ids"]["S"]]        # one position, one stop
    assert leg["state"] == "OPEN" and pd.Timestamp(leg["entry_time"]) == T0                                    # 24 h count from the real entry
    assert ex2.book.positions["1:BTC"]["entry_price"] == leg["entry_price"]


def test_an_interrupted_entry_is_tried_again_when_binance_does_not_answer(tmp_path):
    fx = crashed_entry(tmp_path, "_entry_fill")
    ex2, _, g2 = rig(tmp_path, fx=fx, folder="state/demo_exec")
    m = mon(tmp_path, ex2, g2, reading(fx), Market(BTC=45000.0))
    fx.script = [("GET", od.ORDER, ("http", 500, None))]
    m._executor_cycle(T0 + M, [], PROD, True)
    assert not live_stops(fx) and "1:BTC" in ex2.legs                                 # not answered: nothing guessed, nothing dropped
    fx.script = []
    m._executor_cycle(T0 + 2 * M, [], PROD, True)
    assert live_stops(fx) and ex2.legs["1:BTC"]["state"] == "OPEN"


def test_an_entry_whose_answer_was_lost_is_protected_without_waiting_for_a_restart(tmp_path):
    ex, fx, g = rig(tmp_path, folder="state/demo_exec")
    fx.script = [("POST", od.ORDER, "timeout_processed")] + [("GET", od.ORDER, ("http", 500, None))] * 6
    m = mon(tmp_path, ex, g, reading(fx), Market(BTC=45000.0))
    m._journal_settled = True
    m._executor_cycle(T0, [sig()], PROD, True)
    m._executor_cycle(T0 + M, [sig()], PROD, True)
    fx.script = []
    m._executor_cycle(T0 + 2 * M, [sig(fresh=False)], PROD, True)
    assert len(live_stops(fx)) == 1 and fx.positions == {("BTCUSDT", "LONG"): 0.0123}


def test_no_stop_is_placed_for_an_interrupted_entry_whose_position_is_gone(tmp_path):
    fx = crashed_entry(tmp_path, "_complete_entry")
    fx.positions.clear()
    ex2, _, g2 = rig(tmp_path, fx=fx, folder="state/demo_exec")
    ex2.resolve_unfinished_orders(T0 + M)
    assert not live_stops(fx) and ex2.legs["1:BTC"]["state"] == "UNEXPLAINED" and g2.halted()


@pytest.mark.parametrize("change,word", [
    (lambda e: e["positions"].update({("ETHUSDT", "LONG"): 1.0}), "ETHUSDT LONG"),                                  # a position V2 never opened
    (lambda e: e["positions"].update({("BTCUSDT", "LONG"): 0.5}), "explain only"),                                  # more than V2 recorded
    (lambda e: e["algo"].append(dict(clientAlgoId="S-3-BTC-L-26122805", symbol="BTCUSDT")), "not created by V2"),      # Version 1's order format
    (lambda e: e["algo"].append(dict(clientAlgoId=None, symbol="BTCUSDT")), "(no id)"),
    (lambda e: e["algo"].append(dict(clientAlgoId="S-3-BTC-L-26122805-V2", symbol="BTCUSDT")), "not in its records"),
    (lambda e: e["open_orders"].append(dict(clientOrderId="web_x", symbol="BTCUSDT")), "not created by V2")])
def test_restart_opens_nothing_when_it_cannot_attribute_something(tmp_path, change, word):
    """With an open trade of its own: no new trades, and that coin and side are not touched (tests/test_s1_limited_start.py). Without one: a full stop."""
    ex, fx, g = v2_state(tmp_path)
    e = reading(fx)
    change(e)
    r = inst.StartupCheck(tmp_path / "state").check(e)
    assert r.status == "limited" and word in r.text and len(r.reasons) == 1 and r.frozen
    ex.legs.clear(), ex._save()
    r = inst.StartupCheck(tmp_path / "state").check(e)
    assert r.status == "refused" and word in r.text and not r.frozen


def test_restart_stops_when_the_keys_belong_to_another_account_or_the_records_are_damaged(tmp_path):
    inst.StartupCheck(tmp_path / "s").check(EMPTY)
    assert "different demo account" in inst.StartupCheck(tmp_path / "s").check(dict(EMPTY, account="acct-2")).text
    assert inst.StartupCheck(tmp_path / "s").check(dict(EMPTY, account=None)).status == "ok"          # Binance gave no account code: not compared
    ex, fx, g = v2_state(tmp_path)
    (tmp_path / "state" / "demo_exec" / "exec_legs.json").write_text("{half")
    assert inst.StartupCheck(tmp_path / "state").check(reading(fx)).status == "refused"


def test_account_fingerprint_is_one_way_and_optional():
    f = dm.account_fingerprint([dict(accountAlias="SgsR", asset="USDT")])
    assert f and "SgsR" not in f and len(f) == 16 and f != dm.account_fingerprint([dict(accountAlias="Other")])
    assert dm.account_fingerprint([dict(asset="USDT")]) is None and dm.account_fingerprint([]) is None


def test_an_unknown_order_that_appears_while_running_halts_new_entries_and_is_not_touched(tmp_path):
    ex, fx, g = v2_state(tmp_path)
    e, n = fx.state(), len(fx.writes())
    e["algo"].append(dict(clientAlgoId="S-3-BTC-L-26122805", symbol="BTCUSDT", positionSide="LONG"))
    ex.reconcile_and_repair(e, T0 + M)
    assert g.halted()["source"] == "reconcile" and len(fx.writes()) == n


def test_version_1_and_version_2_order_ids_never_match_each_other():
    ids = exm.client_ids("10:AVAX:-1:2026-12-21T10:00:00+00:00")
    v1 = {k: v.removesuffix("-V2") for k, v in ids.items()}
    assert all(v.endswith("-V2") and len(v) <= 36 and sf.OUR_ID.match(v) and od.CID.match(v) for v in ids.values())
    assert not any(sf.OUR_ID.match(v) or od.CID.match(v) for v in v1.values())
    with pytest.raises(od.InvalidOrder):
        od.validate_request("DELETE", od.ALGO, dict(symbol="AVAXUSDT", clientAlgoId=v1["S"]))        # V2 cannot cancel a Version 1 order


# ====================================================================== the monitor waits for the check
class Acct:
    def __init__(self, ex):
        self.ex = ex

    def state(self):
        return dict(exchange=self.ex, checked_at=1.0, last_ok_at=None, futures={}, status="connected", detail="", demo_verified=True, spot=None)


class Market:
    """Demo prices for a test, different from the production price on purpose."""

    def __init__(self, fresh=True, candles=None, **px):
        self.prices, self.candles, self.fresh = vn.VenuePrices(vn.DEMO, px), candles or {}, fresh
        self.error, self.prices_at, self.asked = "", T0, []

    def refresh(self, coins):
        self.asked.append(set(coins))

    def prices_fresh(self):
        return self.fresh


def mon(tmp_path, ex, g, exch, market=None, startup=None):
    m = Monitor(settings(state_dir=tmp_path / "state"), feed=_NoFeed(), demo=Acct(exch), executor=ex, safety=g, demo_market=market, startup=startup)
    m._safety_tick = lambda: None
    return m


PROD = vn.VenuePrices(vn.PRODUCTION, BTC=45300.0)


def test_the_executor_does_nothing_at_all_until_the_check_has_passed(tmp_path):
    ex, fx, g = rig(tmp_path, folder="state/demo_exec")
    m = mon(tmp_path, ex, g, dict(ok=False, error="timed out"), Market(BTC=45000.0), inst.StartupCheck(tmp_path / "state"))
    m._executor_cycle(T0, [sig()], PROD, True)
    assert not fx.requests and not ex.legs
    m.demo.ex = dict(EMPTY, positions={("BTCUSDT", "LONG"): 1.0})
    m._executor_cycle(T0, [sig()], PROD, True)
    row = next(r for r in m.build_snapshot()["connections"] if r["name"] == "Version 2 start-up check")
    assert not fx.requests and row["status"] == "blocked" and "STOPPED" in row["detail"] and "STOPPED" in m.build_snapshot()["error"]


def test_the_executor_starts_working_once_the_check_passes(tmp_path):
    ex, fx, g = rig(tmp_path, folder="state/demo_exec")
    m = mon(tmp_path, ex, g, EMPTY, Market(BTC=45000.0), inst.StartupCheck(tmp_path / "state"))
    m._executor_cycle(T0, [sig()], PROD, True)
    assert "1:BTC" in ex.legs and fx.positions


# ====================================================================== prices: demo trades use demo prices only
def test_the_executor_refuses_production_prices(tmp_path):
    ex, fx, g = rig(tmp_path)
    with pytest.raises(vn.WrongVenue):
        ex.step(T0, [sig()], PROD, {}, prices_ok=True)
    with pytest.raises(vn.WrongVenue):
        ex.open_rows(PROD.copy())                                                     # a copy keeps the label
    assert not fx.requests


def test_live_feed_prices_carry_the_production_label():
    from src.live.feed import LiveFeed
    assert LiveFeed(ex=object()).prices.copy().venue == vn.PRODUCTION


def test_size_entry_reference_and_open_profit_come_from_demo_prices(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.slip = 0
    m = mon(tmp_path, ex, g, reading(fx), Market(BTC=45000.0))
    m._executor_cycle(T0, [sig()], PROD, True)
    leg = ex.legs["1:BTC"]
    assert leg["ref_price"] == 45000.0 and leg["entry_slippage_usd"] == 0.0 and leg["qty"] == "0.0123"      # 45,300 would have been 0.0122
    m.demo_market.prices["BTC"] = 45100.0
    m.feed.prices = vn.VenuePrices(vn.PRODUCTION, BTC=99999.0)
    snap = m.build_snapshot()
    want = round(100.0 * float(leg["qty"]), 2)
    assert snap["open_trades"][0]["pnl_usd"] == want and snap["open_trades"][0]["current_price"] == 45100.0
    assert snap["desk"]["open"][0]["price"] == 45100.0 and snap["desk"]["open"][0]["pnl"] == want


def test_a_production_price_below_the_stop_does_not_close_a_demo_trade_but_a_demo_price_does(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    stop = float(ex.legs["1:BTC"]["sl_price"])
    mk = Market(BTC=45000.0)
    m = mon(tmp_path, ex, g, reading(fx), mk)
    m._executor_cycle(T0 + H, [sig(fresh=False)], vn.VenuePrices(vn.PRODUCTION, BTC=stop - 500), True)
    assert "1:BTC" in ex.legs and not ex.trades
    mk.prices["BTC"] = stop - 1
    m._executor_cycle(T0 + H + M, [sig(fresh=False)], vn.VenuePrices(vn.PRODUCTION, BTC=stop + 500), True)
    assert ex.trades and ex.trades[-1]["reason"] == "sl"


def test_old_production_prices_stop_entries_but_not_the_exits_of_demo_trades(tmp_path):
    ex, fx, g = rig(tmp_path)
    m = mon(tmp_path, ex, g, reading(fx), Market(BTC=45000.0))
    m._executor_cycle(T0, [sig()], PROD, False)
    assert not fx.positions
    m._executor_cycle(T0, [sig()], PROD, True)
    assert fx.positions
    m._executor_cycle(T0 + 24 * H + M, [sig()], PROD, False)
    assert not fx.positions and ex.trades[-1]["reason"] == "time"


@pytest.mark.parametrize("market", [None, Market(fresh=False, BTC=45000.0)])
def test_without_current_demo_prices_nothing_is_opened(tmp_path, market):
    ex, fx, g = rig(tmp_path)
    mon(tmp_path, ex, g, reading(fx), market)._executor_cycle(T0, [sig()], PROD, True)
    assert not fx.writes() and not ex.legs


@pytest.mark.parametrize("prod,opens", [(45400.0, True), (45600.0, False), (None, False)])
def test_the_one_percent_check_still_compares_the_two_markets(tmp_path, prod, opens):
    ex, fx, g = rig(tmp_path)
    ex.marks = {"BTCUSDT": 45000.0}
    m = mon(tmp_path, ex, g, reading(fx), Market(BTC=45000.0))
    m._executor_cycle(T0, [sig()], vn.VenuePrices(vn.PRODUCTION, {} if prod is None else {"BTC": prod}), True)
    assert bool(fx.positions) is opens


def test_demo_market_reads_only_the_demo_host_drops_the_open_candle_and_goes_stale():
    now, calls, down = [pd.Timestamp("2026-12-22 10:20", tz="UTC")], [], []

    def handler(req):
        calls.append(req)
        if down:
            raise httpx.ConnectError("x")
        if req.url.path.endswith("premiumIndex"):
            return httpx.Response(200, json=[dict(symbol="BTCUSDT", markPrice="45000.5"), dict(symbol="ZZZUSDT", markPrice="1")])
        t = [int(pd.Timestamp(f"2026-12-22 {h}:00", tz="UTC").timestamp() * 1000) for h in ("08", "09", "10")]
        return httpx.Response(200, json=[[x, "1", "3", "0.5", "2", "0", x + 3599999] for x in t])

    mk = vn.DemoMarket(dm.DemoClient(settings(), transport=httpx.MockTransport(handler)), ["BTC", "ETH"], clock=lambda: now[0])
    mk.refresh({"BTC"})
    assert mk.prices == {"BTC": 45000.5} and mk.prices.venue == vn.DEMO and mk.prices_fresh() and not mk.error
    assert [t.hour for t in mk.candles["BTC"].index] == [8, 9]                         # 10:00 is still forming
    n = len(calls)
    mk.refresh({"BTC"})
    assert len(calls) == n + 1                                                       # candles are read once per hour
    assert {c.url.host for c in calls} == {"demo-fapi.binance.com"} and all(c.method == "GET" and "signature" not in str(c.url) for c in calls)
    down.append(1)
    now[0] += 3 * M
    mk.refresh({"BTC"})
    assert mk.error and not mk.prices_fresh() and mk.prices == {"BTC": 45000.5}
