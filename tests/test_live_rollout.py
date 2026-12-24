"""Rollout readiness: test-plan rounding, several strategies on the same coins at once, partial fills end to end, and per-strategy
reporting from real (fake-exchange) fills. Nothing here touches the network."""
import pandas as pd
import pytest

from src.live import first_trade, results as res
from src.live.book import Signal
from tests.test_live_orders import ALGO, ORDER, T0, rig  # noqa: F401

PRICES = {"BTC": 45000.0, "ETH": 3000.0}
NAMES = {1: "Trend following", 2: "Mean reversion", 3: "Volatility targeting", 6: "Dual momentum", 9: "Top-3 coins", 10: "Pairs trading"}


def S(sid, weights, atr, tf="1d"):
    return Signal(sid, NAMES[sid], tf, T0, weights, atr, fresh=True)


def test_test_plan_quantity_is_exactly_what_the_executor_will_send_at_many_prices(tmp_path):
    ex, fx, g = rig(tmp_path)
    mism = []
    for i in range(400):
        price = 38000 + i * 41.3711 + (i % 7) * 0.0137
        pl = first_trade.plan(ex, price)
        p = dict(key="0:BTC", sid=0, name="t", coin="BTC", dir=1, entry_price=price, notional=pl["notional"], sl=price * 0.985, tp=price * 1.03, carry=False)
        got = ex._plan(p, "BTCUSDT")
        if got["qty"] != pl["qty"] or got["blocked"]:
            mism.append((price, pl["qty"], got["qty"], got["blocked"]))
    assert not mism, mism[:3]


def test_the_exact_case_from_the_third_test_is_fixed(tmp_path):
    ex, fx, g = rig(tmp_path)
    pl = first_trade.plan(ex, 44845.04634895)            # this price made the old plan show 0.0014 while the executor sent 0.0013
    assert pl["qty"] == "0.0014"
    p = dict(key="0:BTC", sid=0, name="t", coin="BTC", dir=1, entry_price=44845.04634895, notional=pl["notional"], carry=False)
    assert ex._plan(p, "BTCUSDT")["qty"] == "0.0014"


def test_several_strategies_on_the_same_coin_share_the_exchange_position_but_keep_their_own_records(tmp_path):
    ex, fx, g = rig(tmp_path, symbols=("BTCUSDT", "ETHUSDT"), capital=300.0, max_order=400.0, max_total=4000.0)
    sigs = [S(2, {"BTC": 1.0}, {"BTC": 500.0}), S(3, {"BTC": 0.4}, {"BTC": 500.0}),
            S(10, {"ETH": 0.54, "BTC": -0.46}, {"ETH": 30.0, "BTC": 500.0}), S(1, {"BTC": 0.0, "ETH": 0.5}, {"BTC": 500.0, "ETH": 30.0}),
            S(9, {"ETH": 1 / 3}, {"ETH": 30.0}, "4h")]
    ex.step(T0, sigs, PRICES, {}, prices_ok=True)
    assert sorted(ex.legs) == ["10:BTC", "10:ETH", "1:ETH", "2:BTC", "3:BTC", "9:ETH"]
    long_btc = sum(float(ex.legs[k]["qty"]) for k in ("2:BTC", "3:BTC"))
    long_eth = sum(float(ex.legs[k]["qty"]) for k in ("10:ETH", "1:ETH", "9:ETH"))
    assert fx.positions[("BTCUSDT", "LONG")] == pytest.approx(long_btc)                 # one exchange position per side ...
    assert fx.positions[("BTCUSDT", "SHORT")] == pytest.approx(float(ex.legs["10:BTC"]["qty"]))   # ... the pairs short is its own side
    assert fx.positions[("ETHUSDT", "LONG")] == pytest.approx(long_eth)
    ids = [c for c in fx.algos]
    assert len(ids) == 12 and len(set(ids)) == 12                                        # every leg has its OWN stop and target
    assert all(a["algoStatus"] == "NEW" for a in fx.algos.values())
    assert all(leg["protect"] == dict(S="NEW", T="NEW") for leg in ex.legs.values())
    rec = ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(minutes=1))
    assert rec.ok and not rec.findings and g.halted() is None
    for leg in ex.legs.values():                                                         # each stop/target is sized to ITS leg only
        for w in "ST":
            assert float(fx.algos[leg["ids"][w]]["quantity"]) == pytest.approx(float(leg["qty"]))


def test_a_partial_fill_in_the_middle_of_a_group_is_protected_tracked_and_closed_exactly(tmp_path):
    ex, fx, g = rig(tmp_path, symbols=("BTCUSDT", "ETHUSDT"), capital=300.0, max_order=400.0, max_total=4000.0)
    fx.omit_price, fx.fill_ratio, fx.fill_final = True, 0.5, "partial"                   # S6-like entry fills only half
    ex.step(T0, [S(2, {"BTC": 1.0}, {"BTC": 500.0})], PRICES, {}, prices_ok=True)
    asked = float(fx.posts()[0][2]["quantity"])
    leg2 = ex.legs["2:BTC"]
    assert float(leg2["qty"]) < asked and float(leg2["qty"]) == pytest.approx(fx.positions[("BTCUSDT", "LONG")])
    fx.omit_price, fx.fill_ratio, fx.fill_final = False, None, "full"
    ex.step(T0, [S(2, {"BTC": 1.0}, {"BTC": 500.0}), S(3, {"BTC": 0.4}, {"BTC": 500.0})], PRICES, {}, prices_ok=True)
    assert fx.positions[("BTCUSDT", "LONG")] == pytest.approx(float(leg2["qty"]) + float(ex.legs["3:BTC"]["qty"]))
    assert all(float(fx.algos[c]["quantity"]) == pytest.approx(float(leg2["qty"])) for c in (leg2["ids"]["S"], leg2["ids"]["T"]))
    q2 = float(leg2["qty"])
    ex.step(T0 + pd.Timedelta(hours=24), [S(2, {"BTC": 1.0}, {"BTC": 500.0}), S(3, {"BTC": 0.4}, {"BTC": 500.0})], dict(PRICES, BTC=45500.0), {}, prices_ok=True)
    assert not fx.positions and not [a for a in fx.algos.values() if a["algoStatus"] == "NEW"]
    t2 = next(t for t in ex.trades if t["key"] == "2:BTC")
    assert float(t2["qty"]) == pytest.approx(q2) and t2["pnl_source"] == "fills" and t2["reason"] == "time"


def test_closing_one_strategy_leaves_the_other_strategies_on_the_same_coin_open_and_protected(tmp_path):
    ex, fx, g = rig(tmp_path, capital=300.0, max_order=400.0, max_total=4000.0)
    both = [S(2, {"BTC": 1.0}, {"BTC": 500.0}), S(3, {"BTC": 0.4}, {"BTC": 500.0})]
    ex.step(T0, both, PRICES, {}, prices_ok=True)
    q3 = float(ex.legs["3:BTC"]["qty"])
    ex.step(T0 + pd.Timedelta(hours=5), [S(2, {"BTC": 0.0}, {"BTC": 500.0}), both[1]], PRICES, {}, prices_ok=True)   # S2 signal gone after 4h
    assert "2:BTC" not in ex.legs and "3:BTC" in ex.legs
    assert fx.positions[("BTCUSDT", "LONG")] == pytest.approx(q3)
    live = [c for c, a in fx.algos.items() if a["algoStatus"] == "NEW"]
    assert sorted(live) == sorted([ex.legs["3:BTC"]["ids"]["S"], ex.legs["3:BTC"]["ids"]["T"]])
    assert ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=5, minutes=1)).ok and g.halted() is None


def test_each_strategy_is_reported_separately_from_real_fills_fees_pnl_reasons_and_hold_time(tmp_path):
    ex, fx, g = rig(tmp_path, symbols=("BTCUSDT", "ETHUSDT"), capital=300.0, max_order=400.0, max_total=4000.0)
    sigs = [S(2, {"BTC": 1.0}, {"BTC": 500.0}), S(3, {"BTC": 0.4}, {"BTC": 500.0}), S(10, {"ETH": 0.54, "BTC": -0.46}, {"ETH": 30.0, "BTC": 500.0})]
    ex.step(T0, sigs, PRICES, {}, prices_ok=True)
    fx.price["BTCUSDT"] = 45500.0
    ex.step(T0 + pd.Timedelta(hours=24), sigs, dict(PRICES, BTC=45500.0), {}, prices_ok=True)
    assert not fx.positions
    rows = {r["sid"]: r for r in res.strategy_results(ex.effective_trades(), [], {2: NAMES[2], 3: NAMES[3], 10: NAMES[10], 1: NAMES[1]})}
    assert rows[2]["trades"] == 1 and rows[3]["trades"] == 1 and rows[10]["trades"] == 2 and rows[1]["trades"] == 0
    for sid in (2, 3, 10):
        mine = [t for t in ex.effective_trades() if t["key"].startswith(f"{sid}:")]
        assert all(t["pnl_source"] == "fills" for t in mine)
        assert rows[sid]["net"] == pytest.approx(sum(t["net_pnl"] for t in mine), abs=0.01)
        assert rows[sid]["fees"] == pytest.approx(sum(t["fees"] for t in mine), abs=0.01) and rows[sid]["fees"] > 0
        assert rows[sid]["avg_hold"] == pytest.approx(24.0, abs=0.1)
        assert rows[sid]["exits"]["time"] == len(mine)
        assert rows[sid]["win_rate"] in (0.0, 50.0, 100.0)
    assert rows[2]["net"] > 0                                                           # BTC rose: the long gained
    tot = res.totals(list(rows.values()))
    assert tot["trades"] == 4 and tot["net"] == pytest.approx(sum(r["net"] for r in rows.values()), abs=0.01)


# ====================================================================== offline / overdue positions
from tests.test_live_orders import open_trade, step, sig  # noqa: E402


def test_position_still_open_after_the_24h_deadline_is_force_closed_on_the_first_cycle_after_restart(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    late = T0 + pd.Timedelta(hours=30)                                                 # the program was off for 30 hours
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(late)
    rec = ex2.reconcile_and_repair(fx.state(), late)
    assert rec.ok and fx.positions                                                     # recovery itself only recognises it, closes nothing
    step(ex2, late, sig())                                                             # signal still ON: the deadline decides, not the signal
    assert not fx.positions and "1:BTC" not in ex2.legs
    t = ex2.trades[-1]
    assert t["reason"] == "time" and t["hold_hours"] == pytest.approx(30.0, abs=0.1) and t["pnl_source"] == "fills"
    assert all(a["algoStatus"] == "CANCELED" for a in fx.algos.values())              # stop and target are removed with the exit
    assert g2.halted() is None


def test_overdue_exit_does_not_wait_for_the_first_reconciliation_or_for_fresh_prices(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex2, _, _ = rig(tmp_path, fx=fx)
    ex2.step(T0 + pd.Timedelta(hours=26), [sig()], {}, {}, prices_ok=False)           # exchange snapshot not read yet, price feed down
    assert not fx.positions and ex2.trades[-1]["reason"] == "time"


def test_overdue_position_is_still_closed_if_the_book_file_was_lost_while_offline(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    (tmp_path / "exec" / "exec_book.json").unlink()
    ex2, _, g2 = rig(tmp_path, fx=fx)
    late = T0 + pd.Timedelta(hours=40)
    rec = ex2.reconcile_and_repair(fx.state(), late)                                   # the book position is rebuilt from the order record
    assert "1:BTC" in ex2.book.positions and g2.halted() is None
    step(ex2, late, sig(w=0.0))
    assert not fx.positions and ex2.trades[-1]["reason"] == "time"


def test_a_refused_overdue_exit_keeps_the_position_protected_halted_and_retried_until_it_works(tmp_path):
    """Was a known gap (protection cancelled, retries stopped after 5). Now: protection is restored with fresh ids, the retries continue."""
    ex, fx, g = open_trade(tmp_path)
    fx.reject_exit = True
    late = T0 + pd.Timedelta(hours=30)
    for i in range(8):
        step(ex, late + pd.Timedelta(minutes=i), sig())
    leg = ex.legs["1:BTC"]
    assert fx.positions and g.halted() and leg["state"] == "CLOSING" and leg["exit_attempts"] >= 5
    assert {c for c, a in fx.algos.items() if a["algoStatus"] == "NEW"} == {leg["ids"]["S"], leg["ids"]["T"]}    # protected throughout
    fx.reject_exit = False
    step(ex, late + pd.Timedelta(minutes=20), sig())
    assert not fx.positions and "1:BTC" not in ex.legs and ex.trades[-1]["reason"] == "time"
