"""Dry-run demo execution: orders are built and journaled, NEVER sent. Sizing, symbol limits, stop-loss, duplicates, 4-24h rules."""
import json
import re
from decimal import Decimal

import pandas as pd
import pytest

from src.config import ExecConfig
from src.live import execution as ex
from src.live.book import Book
from tests.helpers import proven

T0 = pd.Timestamp("2026-12-21 10:20", tz="UTC")
H = pd.Timedelta(hours=1)
RULES = {
    "BTCUSDT": ex.SymbolRules("BTCUSDT", Decimal("0.10"), Decimal("0.0001"), Decimal("0.0001"), Decimal("50")),
    "ADAUSDT": ex.SymbolRules("ADAUSDT", Decimal("0.00010"), Decimal("1"), Decimal("1"), Decimal("5")),
    "ETHUSDT": ex.SymbolRules("ETHUSDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("20")),
}


def sig(weights, atr, sid=1, name="Trend following", fresh=True, carry=False, t=T0):
    return proven(sid, name, "1d", weights, atr, t - pd.Timedelta(days=1), fresh=fresh, carry=carry)


def make(tmp_path, equity=5000.0, avail=0.0, marks=None, name="dry"):
    return ex.DryRunExecutor(tmp_path, ExecConfig(), RULES, avail, equity, marks=marks, name=name)


def step(d, now, s, price, prices_ok=True):
    d.step(now, [s], {"BTC": price, "ADA": price, "ETH": price}, {}, prices_ok=prices_ok)


def recs(d, kind=None):
    return [r for r in d.journal.records if kind is None or r["kind"] == kind]


# ------------------------------------------------------------------ sizing, limits, ids
def test_size_is_equity_over_nine_rounded_down_to_the_lot_step(tmp_path):
    d = make(tmp_path)                                                  # 5000 / 9 = 555.55 per strategy
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    e = recs(d, "entry")[0]
    assert e["request"]["quantity"] == "0.0123" and e["notional"] == pytest.approx(553.5)   # 555.55/45000 = 0.01234 -> 0.0123
    q = Decimal(e["request"]["quantity"])
    assert q % RULES["BTCUSDT"].step == 0 and q * 45000 <= Decimal("555.56")


def test_weight_and_gross_cap_scale_the_size(tmp_path):
    d = make(tmp_path, equity=9000.0)                                  # 1000 per strategy
    step(d, T0, sig({"BTC": 0.5, "ADA": 0.5, "ETH": 0.5}, {"BTC": 500.0, "ADA": 0.01, "ETH": 40.0}), 10.0)
    # three legs of 0.5 -> gross 1.5 -> scaled to 1.0 -> 1000 * 0.5 / 1.5 = 333.33 each
    assert [r["notional"] for r in recs(d, "entry")] == [pytest.approx(333.3, abs=4.0)] * 3


def test_below_minimum_size_is_blocked_not_resized(tmp_path):
    d = make(tmp_path, equity=360.0)                                    # 40 per strategy < BTC min notional 50
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    e = recs(d, "entry")[0]
    assert e["status"] == "BLOCKED" and "min_notional" in e["reason"] and not recs(d, "stop_loss")


def test_quantity_below_min_qty_is_blocked(tmp_path):
    d = make(tmp_path, equity=900.0)                                    # 100 per strategy, price 2,000,000 -> qty 0.00005 < 0.0001
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 5.0}), 2_000_000.0)
    assert recs(d, "entry")[0]["status"] == "BLOCKED"


def test_symbol_missing_on_the_exchange_is_blocked(tmp_path):
    d = make(tmp_path)
    d.broker.rules = {}
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    assert recs(d, "entry")[0]["status"] == "BLOCKED" and "not tradable" in recs(d, "entry")[0]["reason"]


def test_price_far_from_exchange_mark_is_blocked(tmp_path):
    d = make(tmp_path, marks={"BTCUSDT": 45000.0})
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 46000.0)             # +2.2% from mark
    e = recs(d, "entry")[0]
    assert e["status"] == "BLOCKED" and "mark_deviation_ok" in e["reason"]
    d2 = make(tmp_path / "b", marks=lambda: {"BTCUSDT": 45100.0})       # a function is accepted too
    step(d2, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    assert recs(d2, "entry")[0]["status"] == "DRY_NOT_SENT"


def test_balance_check_uses_the_real_wallet_and_the_assumed_equity_separately(tmp_path):
    d = make(tmp_path, avail=0.0)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    c = recs(d, "entry")[0]["checks"]
    assert c["margin_ok_real_account"] is False and c["margin_ok_assumed_equity"] is True
    assert c["margin_needed"] == pytest.approx(553.5 * 1.05, abs=0.1)
    assert "balance check" in recs(d, "entry")[0]["reason"]
    d2 = make(tmp_path / "funded", avail=5000.0)
    step(d2, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    assert recs(d2, "entry")[0]["checks"]["margin_ok_real_account"] is True and recs(d2, "entry")[0]["reason"] == ""


def test_client_ids_are_deterministic_short_and_valid(tmp_path):
    ids = ex.client_ids("10:AVAX:-1:2026-12-21T10:00:00+00:00")
    assert ids == ex.client_ids("10:AVAX:-1:2026-12-21T10:00:00+00:00")
    assert set(ids) == {"E", "S", "X"} and len(set(ids.values())) == 3
    for v in ids.values():
        assert len(v) <= 36 and re.fullmatch(r"[A-Za-z0-9_.\-:/]{1,36}", v)
    assert ids["E"].startswith("E-10-AVAX-S-")


# ------------------------------------------------------------------ order shapes, stop-loss
def test_long_entry_with_its_stop_built_at_once_in_hedge_mode(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    e, sl = recs(d, "entry")[0], recs(d, "stop_loss")[0]
    assert len(recs(d)) == 2                                                  # an entry and its stop: no take-profit
    assert e["request"] | {"newClientOrderId": 0} == {"symbol": "BTCUSDT", "side": "BUY", "positionSide": "LONG", "type": "MARKET",
                                                     "quantity": "0.0123", "newOrderRespType": "RESULT", "newClientOrderId": 0}
    assert sl["request"]["type"] == "STOP_MARKET" and Decimal(sl["request"]["triggerPrice"]) == Decimal("44250.0")    # 45000 - 1.5*500
    q = sl["request"]
    assert q["side"] == "SELL" and q["positionSide"] == "LONG" and q["quantity"] == "0.0123" and q["algoType"] == "CONDITIONAL"
    assert q["workingType"] == "MARK_PRICE" and "reduceOnly" not in q          # not allowed in hedge mode
    assert e["time"] == sl["time"]                                            # protection is created with the entry
    assert all(r["status"] == "DRY_NOT_SENT" for r in (e, sl))


def test_short_entry_mirrors_and_prices_are_on_the_tick(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"ADA": -1.0}, {"ADA": 0.0123}), 0.12345)
    e, sl = recs(d, "entry")[0], recs(d, "stop_loss")[0]
    assert e["request"]["side"] == "SELL" and e["request"]["positionSide"] == "SHORT"
    assert sl["request"]["side"] == "BUY" and sl["request"]["positionSide"] == "SHORT"
    slp = Decimal(sl["request"]["triggerPrice"])
    assert Decimal("0.12345") < slp and slp % RULES["ADAUSDT"].tick == 0
    assert Decimal(e["request"]["quantity"]) % 1 == 0


def test_funding_carry_is_deferred_not_journaled_as_an_order(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"BTC": 1.0}, {}, sid=4, name="Funding carry", carry=True), 45000.0)
    r = recs(d)[0]
    assert r["status"] == "DEFERRED" and "last" in r["reason"] and len(recs(d)) == 1


# ------------------------------------------------------------------ duplicate protection
def test_repeated_polls_journal_the_entry_once(tmp_path):
    d = make(tmp_path)
    s = sig({"BTC": 1.0}, {"BTC": 500.0})
    for i in range(6):
        step(d, T0 + pd.Timedelta(minutes=i), s, 45000.0)
    assert len(recs(d, "entry")) == 1 and len(recs(d, "stop_loss")) == 1 and not recs(d, "take_profit")


def test_restart_does_not_duplicate_and_still_journals_the_exit(tmp_path):
    s = sig({"BTC": 1.0}, {"BTC": 500.0})
    d = make(tmp_path)
    step(d, T0, s, 45000.0)
    n = len(d.journal.records)
    d2 = make(tmp_path)                                                   # new process, same files
    step(d2, T0 + pd.Timedelta(minutes=1), s, 45000.0)
    assert len(d2.journal.records) == n
    step(d2, T0 + 5 * H, sig({"BTC": 0.0}, {"BTC": 500.0}), 45000.0)       # exit signal after 5h, after the restart
    assert [r["kind"] for r in d2.journal.records[n:]] == ["cancel_protective", "exit"]


def test_the_journal_refuses_a_client_id_it_has_seen(tmp_path):
    j = ex.Journal(tmp_path / "j.json")
    assert j.add(dict(client_id="E-1-BTC-L-26122110-V2", kind="entry")) is True
    assert j.add(dict(client_id="E-1-BTC-L-26122110-V2", kind="entry")) is False
    assert ex.Journal(tmp_path / "j.json").duplicates_refused == 1 and len(ex.Journal(tmp_path / "j.json").records) == 1


def test_same_signal_after_an_exit_in_the_same_hour_does_not_reenter(tmp_path):
    d = make(tmp_path)
    s = sig({"BTC": 1.0}, {"BTC": 500.0})
    step(d, T0, s, 45000.0)
    step(d, T0 + pd.Timedelta(minutes=10), s, 44000.0)                    # stop-loss hit (44,250)
    step(d, T0 + pd.Timedelta(minutes=20), s, 45000.0)
    assert len(recs(d, "entry")) == 1
    step(d, T0 + H, s, 45000.0)                                           # next hour: a new entry (new id) is allowed
    assert len(recs(d, "entry")) == 2 and recs(d, "entry")[0]["client_id"] != recs(d, "entry")[1]["client_id"]


# ------------------------------------------------------------------ 4h minimum / 24h maximum / stop-loss immediately
def test_signal_exit_is_refused_before_4h_and_allowed_at_4h(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    flat = sig({"BTC": 0.0}, {"BTC": 500.0})
    step(d, T0 + pd.Timedelta(hours=3, minutes=59), flat, 45000.0)
    assert not recs(d, "exit") and len(d.book.positions) == 1
    step(d, T0 + pd.Timedelta(hours=4), flat, 45000.0)
    x = recs(d, "exit")[0]
    assert x["request"]["type"] == "MARKET" and x["request"]["side"] == "SELL" and x["request"]["positionSide"] == "LONG"
    assert x["request"]["quantity"] == "0.0123" and x["held_hours"] == pytest.approx(4.0) and "signal" in x["reason"]
    assert len(recs(d, "cancel_protective")) == 1 and not d.book.positions


def test_the_stop_loss_works_immediately_and_needs_no_further_order(tmp_path):
    d = make(tmp_path / "loss")
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    step(d, T0 + pd.Timedelta(minutes=2), sig({"BTC": 1.0}, {"BTC": 500.0}), 44000.0)            # 2 minutes in, far below the 4h lock
    assert not d.book.positions and d.book.closed[-1]["reason"] == "sl"
    assert [r["kind"] for r in recs(d)] == ["entry", "stop_loss"]                                  # the stop itself closed it: nothing to cancel or sell
    g = make(tmp_path / "gain")
    step(g, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    step(g, T0 + pd.Timedelta(minutes=2), sig({"BTC": 1.0}, {"BTC": 500.0}), 46400.0)            # the take-profit is 46,500: not there yet
    assert len(g.book.positions) == 1 and len(recs(g)) == 2
    step(g, T0 + pd.Timedelta(minutes=3), sig({"BTC": 1.0}, {"BTC": 500.0}), 47000.0)
    assert not g.book.positions and g.book.closed[-1]["reason"] == "tp" and not recs(g, "take_profit")   # closed at the market, no take-profit order


def test_short_stop_direction(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"ADA": -1.0}, {"ADA": 0.0123}), 0.12345)
    step(d, T0 + pd.Timedelta(minutes=1), sig({"ADA": -1.0}, {"ADA": 0.0123}), 0.2)                  # price up -> stop of a short
    assert not d.book.positions and d.book.closed[-1]["reason"] == "sl"


def test_open_trade_is_force_closed_at_24h_without_any_signal(tmp_path):
    d = make(tmp_path)
    s = sig({"BTC": 1.0}, {"BTC": 500.0})
    step(d, T0, s, 45000.0)
    step(d, T0 + pd.Timedelta(hours=23, minutes=50), s, 45100.0)
    assert not recs(d, "exit")
    step(d, T0 + pd.Timedelta(hours=24), s, 45100.0)
    x = recs(d, "exit")[0]
    assert "24h" in x["reason"] and x["held_hours"] == pytest.approx(24.0) and not d.book.positions


def test_stale_data_opens_nothing(tmp_path):
    d = make(tmp_path)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}, fresh=False), 45000.0)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0, prices_ok=False)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": float("nan")}), 45000.0)
    assert recs(d) == []


def test_only_fresh_signals_open_trades_when_existing_signals_are_disabled(tmp_path):
    d = ex.DryRunExecutor(tmp_path, ExecConfig(), RULES, 0.0, 5000.0, enter_existing=False)
    d.step(T0, [sig({"BTC": 1.0}, {"BTC": 500.0}, t=T0 - pd.Timedelta(days=3))], {"BTC": 45000.0}, {}, prices_ok=True)
    assert recs(d) == []                                                  # signal appeared 3 days before start: not entered
    d.step(T0 + 2 * H, [sig({"BTC": 1.0}, {"BTC": 500.0}, t=T0 + 2 * H)], {"BTC": 45000.0}, {}, prices_ok=True)
    assert len(recs(d, "entry")) == 1


# ------------------------------------------------------------------ separate records, no network, no sending
def test_the_records_of_two_books_are_separate_and_do_not_affect_each_other(tmp_path):
    cfg = ExecConfig()
    other = Book(cfg, tmp_path / "other_book.json", 1000.0)
    d = make(tmp_path / "demo")
    s = sig({"BTC": 1.0}, {"BTC": 500.0})
    other.step(T0, [s], {"BTC": 45000.0}, {}, True)
    d.step(T0, [s], {"BTC": 45000.0}, {}, True)
    assert other.positions["1:BTC"]["notional"] == 1000.0 and d.book.positions["1:BTC"]["notional"] == pytest.approx(555.56, abs=0.01)
    assert (tmp_path / "other_book.json").exists() and not (tmp_path / "other_book.json").read_text().count("client_id")
    assert d.book.path.parent == d.journal.path.parent and d.book.path != other.path
    assert "dry-run" in d.journal.path.read_text() and json.loads(d.journal.path.read_text())["sent_to_exchange"] == 0


def test_a_failing_broker_never_changes_the_books_decisions(tmp_path):
    class Boom:
        def on_open(self, *a): raise RuntimeError("x")
        def on_close(self, *a): raise RuntimeError("x")
    b = Book(ExecConfig(), tmp_path / "b.json", 1000.0, broker=Boom())
    b.step(T0, [sig({"BTC": 1.0}, {"BTC": 500.0})], {"BTC": 45000.0}, {}, True)
    b.step(T0 + 24 * H, [sig({"BTC": 1.0}, {"BTC": 500.0})], {"BTC": 45000.0}, {}, True)
    assert len(b.closed) == 1


def test_execution_module_has_no_way_to_reach_the_network():
    import inspect
    src = inspect.getsource(ex)
    for bad in ("import httpx", "import requests", "import ccxt", "import socket", "import urllib", "http.client"):
        assert bad not in src


def test_execution_mode_setting_has_no_real_money_value(monkeypatch):
    from src.live import settings as st
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    for v, want in (("dryrun", "dryrun"), ("DRYRUN", "dryrun"), ("off", "off"), ("", "off"), ("live", "off"), ("real", "off"), ("production", "off"), ("demo", "demo")):
        monkeypatch.setenv("V2_EXECUTION_MODE", v)
        assert st.LiveSettings.from_env().execution_mode == want
    monkeypatch.delenv("V2_EXECUTION_MODE")
    assert st.LiveSettings.from_env().execution_mode == "off"


def test_dashboard_snapshot_reports_dry_run_status(tmp_path):
    from tests.test_live_demo import _NoFeed, settings
    from src.live.monitor import Monitor
    d = make(tmp_path)
    step(d, T0, sig({"BTC": 1.0}, {"BTC": 500.0}), 45000.0)
    s = settings(state_dir=tmp_path / "state")
    snap = Monitor(s, feed=_NoFeed(), dryrun=d).build_snapshot()
    assert snap["execution"]["mode"] == "dryrun" and snap["execution"]["sent"] == 0 and snap["execution"]["journaled"] == 2
    assert Monitor(s, feed=_NoFeed()).build_snapshot()["execution"] == {"mode": "off"}
