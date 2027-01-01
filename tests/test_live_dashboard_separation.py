"""The dashboard shows the REAL demo trades only and, per real order, what Binance received."""
import json

import httpx
import pandas as pd

from src.live import demo as dm
from src.live.monitor import Monitor
from tests.test_live_demo import KEY, SECRET, _NoFeed, settings
from tests.test_live_orders import T0, open_trade, rig, sig, step

NOW = T0 + pd.Timedelta(hours=2)


class _FreshFeed(_NoFeed):
    def candles_fresh(self, tf):
        return True


def acct_with(fx=None, exchange_ok=True):
    a = dm.DemoAccount(settings(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[])), read_exchange=False)
    st = fx.state() if fx else dict(positions={}, algo=[], open_orders=[])
    a._state = dict(a._blank("connected", "ok"), futures=dict(ok=True, balances=[dict(asset="USDT", wallet=5000.0, available=4900.0, unrealized=0.0)]),
                    demo_verified=True, checked_at=1.0, exchange=dict(ok=exchange_ok, error="", **st))
    return a


def monitor(tmp_path, ex, g, fx=None, feed=None, now=NOW, recovered=True):
    m = Monitor(settings(state_dir=tmp_path / "state"), feed=feed or _NoFeed(), demo=acct_with(fx), executor=ex, safety=g, clock=lambda: now)
    m._recovered = recovered
    m._raw = {st.id: dict(weights={c: 0.0 for c in st.bases}, time=None, atr={}, error="") for st in m.strategies}
    return m


def set_signal(m, sid, coin, closed_at, w=1.0):
    st = next(s for s in m.strategies if s.id == sid)
    step_ = pd.Timedelta(days=1) if st.timeframe == "1d" else pd.Timedelta(hours=4)
    m._raw[sid] = dict(weights={c: (w if c == coin else 0.0) for c in st.bases}, time=pd.Timestamp(closed_at) - step_, atr={coin: 500.0}, error="")


def row(snap, n):
    return next(r for r in snap["strategies"] if r["n"] == n)


# ------------------------------------------------------------------ real order check
def test_real_view_shows_order_id_qty_price_stop_and_the_account_position(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    snap = monitor(tmp_path, ex, g, fx).build_snapshot()
    p = snap["real"]["positions"][0]
    assert p["coin"] == "BTC" and p["qty"] == ex.legs["1:BTC"]["qty"] and p["entry_price"] > 0 and p["entry_order_id"]
    assert p["entry_status"] == "FILLED" and p["stop_status"] == "ACK"
    assert p["stop_algo_id"] and p["stop_price"] < p["entry_price"] and not [k for k in p if "target" in k]
    assert p["exchange_qty"] == float(ex.legs["1:BTC"]["qty"]) and p["open_qty"] == p["qty"] and p["stop_on_exchange"] and p["confirmed"] is True
    assert snap["real"]["exchange"]["positions"] == [dict(symbol="BTCUSDT", side="LONG", qty=float(ex.legs["1:BTC"]["qty"]))]
    assert len(snap["real"]["exchange"]["conditional"]) == 1
    kinds = [o["kind"] for o in snap["real"]["orders"]]
    assert set(kinds) == {"entry", "stop_loss"} and snap["real"]["orders"][-1]["kind"] == "entry"       # newest first = journal order reversed


def test_real_view_says_not_confirmed_when_binance_does_not_show_the_stop(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    sl = ex.legs["1:BTC"]["ids"]["S"]
    fx.algos[sl]["algoStatus"] = "CANCELED"                                   # Binance no longer lists the stop
    p = monitor(tmp_path, ex, g, fx).build_snapshot()["real"]["positions"][0]
    assert p["stop_on_exchange"] is False and p["confirmed"] is False


def test_real_view_says_unknown_when_the_exchange_read_failed(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = monitor(tmp_path, ex, g, fx)
    m.demo = acct_with(fx, exchange_ok=False)
    snap = m.build_snapshot()
    assert snap["real"]["exchange"] is None and snap["real"]["positions"][0]["confirmed"] is None


def test_a_refused_protective_order_is_listed_with_its_reason(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.reject_algo = {"STOP_MARKET"}
    step(ex, T0, sig())
    snap = monitor(tmp_path, ex, g, fx).build_snapshot()
    refused = [o for o in snap["real"]["orders"] if o["status"] == "REJECTED"]
    assert refused and "immediately trigger" in refused[0]["note"].lower() and snap["real"]["positions"] == []


# ------------------------------------------------------------------ demo trades only
def test_only_the_trades_of_the_demo_account_are_shown_and_an_old_simulated_book_is_ignored(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    (tmp_path / "state").mkdir(exist_ok=True)
    old = tmp_path / "state" / "live_state.json"                                 # what earlier versions wrote: simulated trades
    old.write_text(json.dumps(dict(positions={"2:BTC": dict(key="2:BTC", sid=2, name="Mean reversion", coin="BTC", dir=1)}, closed=[dict(sid=2, net_pnl=99.0)])))
    before = old.read_bytes()
    m = monitor(tmp_path, ex, g, fx)
    set_signal(m, 2, "BTC", T0 + pd.Timedelta(hours=1))
    m.cycle()                                                                    # a whole round of the program with the demo executor
    set_signal(m, 2, "BTC", T0 + pd.Timedelta(hours=1))
    snap = m.build_snapshot()
    assert [t["qty"] for t in snap["open_trades"]] == [ex.legs["1:BTC"]["qty"]]   # only the executor's leg (real quantity)
    r2 = row(snap, 2)
    assert "REAL position" not in r2["detail"] and "no real position" in r2["detail"] and "paper" not in r2 and "paper" not in snap
    assert "paper" not in json.dumps(snap, default=str).lower() and old.read_bytes() == before


def test_a_real_leg_is_labelled_real_in_the_strategy_row(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = monitor(tmp_path, ex, g, fx)
    set_signal(m, 1, "BTC", T0 + pd.Timedelta(hours=1))
    assert "REAL position" in row(m.build_snapshot(), 1)["detail"]


def test_without_an_executor_no_trade_and_no_balance_is_shown(tmp_path):
    m = Monitor(settings(state_dir=tmp_path / "state"), feed=_NoFeed())
    snap = m.build_snapshot()
    assert snap["real"] is None and snap["open_trades"] == [] and snap["account"]["source"] == "none" and snap["account"]["balance"] is None


# ------------------------------------------------------------------ eligibility text
def test_signal_from_before_the_executor_started_is_reported_old_with_the_earliest_entry(tmp_path):
    ex, fx, g = open_trade(tmp_path)                                              # executor book started_at = T0 (10:20 on 22 Dec)
    m = monitor(tmp_path, ex, g, fx)
    set_signal(m, 2, "BTC", pd.Timestamp("2026-12-22 00:00", tz="UTC"))           # daily candle closed 00:00, before the start
    e = row(m.build_snapshot(), 2)["eligibility"]
    assert "OLD signal" in e and "before the executor started" in e and "23 Dec 00:00 UTC" in e


def test_signal_from_after_the_start_on_a_fresh_candle_is_eligible(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = monitor(tmp_path, ex, g, fx, feed=_FreshFeed(), now=pd.Timestamp("2026-12-22 12:05", tz="UTC"))
    set_signal(m, 9, "ETH", pd.Timestamp("2026-12-22 12:00", tz="UTC"))
    assert "FRESH and eligible" in row(m.build_snapshot(), 9)["eligibility"]


def test_a_trade_claude_closed_is_shown_as_waiting_for_the_next_candle_not_as_eligible(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex.book.closed.append(dict(key="9:ETH", reason="ai", exit_time="2026-12-22T12:03:00+00:00"))
    m = monitor(tmp_path, ex, g, fx, feed=_FreshFeed(), now=pd.Timestamp("2026-12-22 12:05", tz="UTC"))
    set_signal(m, 9, "ETH", pd.Timestamp("2026-12-22 12:00", tz="UTC"))
    e = row(m.build_snapshot(), 9)["eligibility"]
    assert "Claude closed this trade" in e and "22 Dec 16:00 UTC" in e and "FRESH" not in e


def test_stale_feed_halt_and_unrecovered_state_each_give_their_own_reason(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = monitor(tmp_path, ex, g, fx, feed=_NoFeed(), now=pd.Timestamp("2026-12-22 12:05", tz="UTC"))
    set_signal(m, 9, "ETH", pd.Timestamp("2026-12-22 12:00", tz="UTC"))
    assert "not fresh" in row(m.build_snapshot(), 9)["eligibility"]
    m._recovered = False
    assert "reconciliation" in row(m.build_snapshot(), 9)["eligibility"]
    m._recovered = True
    g.halt("test halt")
    assert "halted" in row(m.build_snapshot(), 9)["eligibility"]


def test_funding_carry_is_reported_as_unable_to_trade(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    m = monitor(tmp_path, ex, g, fx)
    set_signal(m, 4, "BTC", T0 + pd.Timedelta(hours=1))
    assert "cannot trade" in row(m.build_snapshot(), 4)["eligibility"]


# ------------------------------------------------------------------ safety of the view itself
def test_snapshot_is_json_safe_leaks_no_secret_and_the_dashboard_page_has_the_new_panels(tmp_path):
    from pathlib import Path
    ex, fx, g = open_trade(tmp_path)
    snap = monitor(tmp_path, ex, g, fx).build_snapshot()
    body = json.dumps(snap, default=str)
    assert KEY not in body and SECRET not in body
    page = (Path(__file__).resolve().parents[1] / "src" / "live" / "static" / "index.html").read_text(encoding="utf-8")
    for needle in ("verifyCard", "REAL open positions", "Eligible for a real Demo order?", "orders", "Why this trade was opened", "Why it closed"):
        assert needle in page
    assert "paper" not in page.lower()                                           # no simulated trades next to real demo trades


def test_strategies_sharing_one_exchange_position_are_confirmed_by_their_total(tmp_path):
    ex, fx, g = rig(tmp_path)
    ex.step(T0, [sig(sid=1), sig(sid=2)], {"BTC": 45000.0}, {}, prices_ok=True)
    snap = monitor(tmp_path, ex, g, fx).build_snapshot()
    assert len(snap["real"]["positions"]) == 2 and all(p["confirmed"] for p in snap["real"]["positions"])
    ex.legs["2:BTC"]["qty"] = str(float(ex.legs["2:BTC"]["qty"]) * 2)             # our records no longer add up to Binance's position
    assert not any(p["confirmed"] for p in monitor(tmp_path, ex, g, fx).build_snapshot()["real"]["positions"])


def test_building_the_view_sends_nothing(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    n = len(fx.requests)
    monitor(tmp_path, ex, g, fx).build_snapshot()
    assert len(fx.requests) == n
