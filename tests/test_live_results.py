"""Per-strategy results panel + export + backtest comparison. Display only: nothing here can trade or alter a trade record."""
import csv
import io
import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.live import results as rs
from src.live.monitor import Monitor
from src.live.server import create_app
from tests.test_live_monitor import FakeEx, patched  # noqa: F401  (fixtures/fakes reused)
from tests.test_live_monitor import LiveFeed, st
from tests.test_live_safety import Clock

NAMES = {1: "Trend following", 2: "Mean reversion", 3: "Breakout"}


def tr(sid, net, coin="BTC", reason="sl", gross=None, fees=0.05, hold=5.0, notional=100.0, **kw):
    """A demo-executor style trade record."""
    return dict(key=f"{sid}:{coin}", strategy=NAMES.get(sid, "x"), coin=coin, side="long", qty="0.002", entry_price=notional / 0.002,
                exit_price=1.0, gross_pnl=(None if net is None else net + fees) if gross is None else gross, fees=fees, net_pnl=net, reason=reason, hold_hours=hold, **kw)


# ---------------------------------------------------------------- normalising trades
def test_manual_test_trades_are_never_counted_as_strategy_trades():
    assert rs.normalize(dict(tr(0, 0.02, reason="test"), strategy="First test trade", key="0:BTC")) is None
    assert rs.normalize(tr(1, 1.0, reason="test")) is None
    assert rs.normalize(tr(1, 1.0, manual=True)) is None
    assert rs.normalize(tr(1, 1.0))["sid"] == 1


def test_paper_book_records_work_too_and_unknown_figures_stay_unknown_not_zero():
    paper = dict(sid=2, name="Mean reversion", coin="ETH", side="short", notional=500.0, net_pnl=-3.2, gross_pnl=-2.0, reason="time", hold_hours=24.0)
    n = rs.normalize(paper)
    assert n["sid"] == 2 and n["net"] == -3.2 and n["fees"] == pytest.approx(1.2) and n["reason"] == "time" and n["notional"] == 500.0
    n = rs.normalize(dict(tr(1, None), net_pnl=None, gross_pnl=None, fees=None))
    assert n["net"] is None and n["gross"] is None and n["fees"] is None


# ---------------------------------------------------------------- the numbers
def test_per_strategy_statistics_are_exact():
    trades = [tr(1, 2.0, reason="signal", hold=10, funding=-0.02), tr(1, -1.0, reason="sl", hold=6), tr(1, 0.5, reason="time", hold=24), tr(2, -4.0, reason="sl")]
    rows = {r["sid"]: r for r in rs.strategy_results(trades, [], NAMES)}
    a = rows[1]
    assert (a["trades"], a["wins"], a["losses"]) == (3, 2, 1) and a["win_rate"] == pytest.approx(66.7, abs=0.05)
    assert a["net"] == 1.5 and a["gross"] == pytest.approx(1.65) and a["fees"] == pytest.approx(0.15) and a["avg_net"] == 0.5
    assert a["funding"] == pytest.approx(-0.02)
    assert a["best"] == 2.0 and a["worst"] == -1.0 and a["avg_hold"] == pytest.approx(13.3, abs=0.05)
    assert a["exits"] == dict(sl=1, tp=0, signal=1, time=1, other=0) and a["return_pct"] == pytest.approx(100 * 1.5 / 300, abs=1e-3)
    assert rows[2]["net"] == -4.0 and rows[2]["wins"] == 0
    b = rows[3]
    assert b["trades"] == 0 and b["net"] == 0 and b["win_rate"] is None and b["avg_net"] is None and b["verdict_kind"] == "none"


def test_unknown_pnl_trades_are_counted_separately_and_do_not_distort_the_figures():
    trades = [tr(1, 3.0), dict(tr(1, 0), net_pnl=None, gross_pnl=None, fees=None)]
    r = rs.strategy_results(trades, [], NAMES)[0]
    assert r["trades"] == 1 and r["unknown"] == 1 and r["net"] == 3.0 and r["win_rate"] == 100.0


def test_open_trades_are_attached_to_their_strategy_with_unrealized_pnl():
    opens = [dict(strategy="Breakout", coin="BTC", pnl_usd=1.25), dict(strategy="Breakout", coin="ETH", pnl_usd=-0.5)]
    r = {x["sid"]: x for x in rs.strategy_results([], opens, NAMES)}
    assert r[3]["open"] == 2 and r[3]["open_pnl"] == 0.75 and r[1]["open"] == 0
    assert "2 open" in r[3]["verdict"]


@pytest.mark.parametrize("n,net,kind", [(0, 0, "none"), (1, 5.0, "early"), (9, 50.0, "early"), (10, 1.0, "good"), (10, -0.01, "bad"), (30, -20, "bad")])
def test_a_strategy_is_only_judged_after_enough_trades(n, net, kind):
    trades = [tr(1, net / n) for _ in range(n)]
    r = rs.strategy_results(trades, [], NAMES)[0]
    assert r["verdict_kind"] == kind
    if kind == "early":
        assert "Too early" in r["verdict"] and f"{n} of {rs.MIN_TRADES}" in r["verdict"]


def test_totals_add_up():
    rows = rs.strategy_results([tr(1, 2.0), tr(1, -1.0), tr(2, 4.0)], [dict(strategy="Breakout", pnl_usd=0.4)], NAMES)
    t = rs.totals(rows)
    assert t["trades"] == 3 and t["wins"] == 2 and t["net"] == 5.0 and t["open"] == 1 and t["open_pnl"] == 0.4


# ---------------------------------------------------------------- backtest comparison
def test_backtest_figures_load_from_the_saved_trade_files_and_match_the_report():
    bt = rs.load_backtest()
    detailed = pd.read_csv(rs.RESULTS_DIR / "detailed_report.csv")
    detailed = detailed[detailed["variant"] == "4-24h rule"]
    for _, r in detailed.iterrows():
        b = bt[int(r["n"])]
        assert b["trades"] == int(r["completed_trades"])                                # same completed-trade count as the report
        if b["trades"]:
            assert b["net"] == pytest.approx(r["net_pnl"], abs=0.005)                   # exactly the published net $
            assert b["win_rate"] == pytest.approx(r["win_rate_pct"], abs=0.05)
            assert set(b["exits"]) == set(rs.EXIT_KEYS)
    assert bt[4]["trades"] == 0 and 5 not in bt                                         # strategy 4: no trades; number 5 (archived) is not loaded


def test_backtest_is_shown_next_to_live_and_no_strategy_is_listed_as_skipped():
    rows = rs.strategy_results([], [], {1: "Trend following", 6: "x"}, rs.load_backtest())
    assert rows[0]["backtest"]["trades"] == 84 and rows[0]["backtest"]["net"] == pytest.approx(-49.38, abs=0.05)
    assert rs.SKIPPED == {}


def test_missing_backtest_folder_does_not_break_anything(tmp_path):
    assert rs.load_backtest(tmp_path) == {}
    assert rs.strategy_results([tr(1, 1.0)], [], NAMES, {})[0]["backtest"] is None


# ---------------------------------------------------------------- export
def test_csv_export_has_one_row_per_strategy_with_live_and_backtest_columns():
    rows = rs.strategy_results([tr(1, 2.0, reason="signal", funding=0.03), tr(1, -1.0)], [], NAMES, rs.load_backtest())
    data = list(csv.DictReader(io.StringIO(rs.to_csv(rows))))
    assert [d["strategy_id"] for d in data] == ["1", "2", "3"] and list(data[0]) == rs.CSV_COLUMNS
    assert data[0]["closed_trades"] == "2" and data[0]["net_pnl_usd"] == "1.0" and data[0]["exits_signal"] == "1" and data[0]["funding_usd"] == "0.03"
    assert data[0]["exits_take_profit"] == "0" and data[0]["exits_stop_loss"] == "1"
    assert data[0]["backtest_trades"] == "84" and data[1]["closed_trades"] == "0"


def test_text_report_is_readable_and_states_its_caveats():
    rows = rs.strategy_results([tr(1, 2.0), tr(1, -1.0)], [], NAMES, rs.load_backtest())
    txt = rs.to_text(rows, "Binance demo account (real fills, real fees)", "2026-12-22T10:00:00+00:00")
    assert "Trend following" in txt and "net +1.00 USDT" in txt and "Backtest (6 months" in txt and "Too early to judge (2 of 10 trades)" in txt
    assert "News" not in txt and "skipped" not in txt and "Manual test trades are excluded" in txt and "judged only after 10" in txt.replace("A strategy is only judged after", "judged only after")


# ---------------------------------------------------------------- monitor + server
def _monitor(patched, monkeypatch, executor=None):
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("V2_STATE_DIR", str(patched))
    s = st.LiveSettings.from_env()
    m = Monitor(s, feed=LiveFeed(ex=FakeEx()), executor=executor)
    m.cycle()
    return m


def test_snapshot_contains_results_for_every_strategy_from_the_paper_book(patched, monkeypatch):
    m = _monitor(patched, monkeypatch)
    m.book.closed.append(dict(sid=1, name="Trend following", coin="BTC", side="long", notional=100.0, net_pnl=1.5, gross_pnl=1.6,
                              reason="signal", hold_hours=5.0, entry_price=100.0, exit_price=101.5, exit_time="2026-12-22T10:00:00+00:00"))
    snap = m.build_snapshot()
    r = snap["results"]
    assert "Paper" in r["source"] and len(r["rows"]) == len(m.strategies) and r["min_trades"] == rs.MIN_TRADES
    assert next(x for x in r["rows"] if x["sid"] == 1)["net"] == 1.5 and r["totals"]["trades"] == 1
    json.dumps(snap)                                                                      # serialisable


def test_demo_results_use_the_corrected_exchange_trades_and_ignore_the_test_trade(patched, monkeypatch):
    class _Ex:
        trades = []
        def summary(self): return dict(open_legs=0, trades=2)
        def effective_trades(self): return [dict(tr(0, 0.02, reason="test"), key="0:BTC", strategy="First test trade"), tr(2, -0.8, reason="sl")]
        def recent_trades(self): return []
        def open_rows(self, px): return []
    m = _monitor(patched, monkeypatch, executor=_Ex())
    r = m.results_view()
    assert "Binance demo" in r["source"] and r["totals"]["trades"] == 1 and r["totals"]["net"] == -0.8


def test_export_endpoints_are_read_only_downloads_and_leak_no_secrets(patched, monkeypatch):
    for n, v in (("V2_BINANCE_DEMO_API_KEY", "AK_secret_value_123"), ("V2_BINANCE_DEMO_API_SECRET", "SK_secret_value_456")):
        monkeypatch.setenv(n, v)
    m = _monitor(patched, monkeypatch)
    c = TestClient(create_app(m, run_loop=False))
    csv_r, txt_r, state = c.get("/api/results.csv"), c.get("/api/results.txt"), c.get("/api/state")
    assert csv_r.status_code == txt_r.status_code == 200
    assert "attachment" in csv_r.headers["content-disposition"] and csv_r.text.startswith("strategy_id,strategy")
    assert "STRATEGY RESULTS" in txt_r.text and "results" in state.json()
    for body in (csv_r.text, txt_r.text, state.text, c.get("/").text):
        assert "AK_secret_value_123" not in body and "SK_secret_value_456" not in body
    for method in (c.post, c.put, c.delete):
        assert method("/api/results.csv").status_code in (404, 405)


def test_the_results_code_never_writes_trade_records_or_orders():
    from pathlib import Path
    src = Path(rs.__file__).read_text()
    assert "write_text" not in src and "open(" not in src and "request(" not in src and "OrderClient" not in src and "to_csv(" in src
