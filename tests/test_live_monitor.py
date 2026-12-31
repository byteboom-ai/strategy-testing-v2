"""Feed + monitor + dashboard server against a FAKE exchange (no network)."""
import json
import time

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src import data_loader as dl
from src.config import UNIVERSE
from src.live import settings as st
from src.live.feed import LiveFeed
from src.live.monitor import Monitor
from src.live.server import create_app

STEP_MS = {"1d": 86_400_000, "4h": 14_400_000, "1h": 3_600_000}


class FakeEx:
    """Perpetual futures look-alike: deterministic random walk per coin, candles on the exchange grid, 8h funding."""

    def __init__(self):
        self.calls = {"ohlcv": 0, "tickers": 0}
        self.fail_tickers = False
        self.fail_ohlcv = False
        self._walks = {}

    def _price(self, sym, t_ms):
        rng = np.random.default_rng(abs(hash(sym)) % 1000)
        return 100.0

    def fetch_ohlcv(self, sym, tf, since=None, limit=None):
        if self.fail_ohlcv:
            import ccxt

            raise ccxt.NetworkError("down")
        self.calls["ohlcv"] += 1
        step, now = STEP_MS[tf], int(time.time() * 1000)
        start = -(-since // step) * step
        n_total = 4000
        first = (now // step - n_total) * step
        key = (sym, tf, now // step)
        if key not in self._walks:
            rng = np.random.default_rng(sum(map(ord, sym)))
            self._walks[key] = 100 * np.exp(np.cumsum(rng.normal(0, 0.01 if tf != "1d" else 0.03, n_total + 2)))
        walk = self._walks[key]
        out, t = [], start
        while t < now + step and len(out) < limit:
            i = (t - first) // step
            if 0 <= i < len(walk):
                p = walk[i]
                out.append([t, p, p * 1.01, p * 0.99, p * 1.002, 10.0])
            t += step
        return out

    def fetch_tickers(self, syms):
        self.calls["tickers"] += 1
        if self.fail_tickers:
            import ccxt

            raise ccxt.NetworkError("down")
        return {s: {"last": 100.0} for s in syms}

    def fetch_funding_rate_history(self, sym, since=None, limit=None, params=None):
        now = int(time.time() * 1000)
        return [{"timestamp": t, "fundingRate": 0.0001} for t in range(-(-since // 28_800_000) * 28_800_000, now, 28_800_000)][:limit]


@pytest.fixture
def patched(monkeypatch, tmp_path):
    idx = pd.date_range(end=pd.Timestamp.now(tz="UTC").normalize(), periods=400, freq="D")
    monkeypatch.setattr(dl, "download_fng", lambda: pd.Series(np.linspace(20, 70, 400), index=idx))
    monkeypatch.setattr(dl, "download_mvrv", lambda days: pd.Series(np.linspace(0.9, 1.6, 400), index=idx))
    for k in list(st.SECRET_NAMES):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def make(tmp_path, ex=None, **kw):
    s = st.LiveSettings(state_dir=tmp_path, **kw)
    feed = LiveFeed(ex=ex or FakeEx())
    return Monitor(s, feed=feed), feed


def test_first_cycle_loads_everything_and_builds_the_five_dashboard_sections(patched):
    m, feed = make(patched)
    m.cycle()
    snap = m.snapshot()
    assert not feed.errors and snap["error"] == ""
    assert set(snap) >= {"account", "connections", "strategies", "open_trades", "recent_trades"}
    assert len(snap["strategies"]) == 9 and {r["n"] for r in snap["strategies"]} == {1, 2, 3, 4, 6, 7, 8, 9, 10}
    assert all(r["signal"] in ("BUY", "SELL", "HOLD", "MIXED") for r in snap["strategies"]), snap["strategies"]
    assert snap["skipped"] == [] and "News" not in json.dumps(snap)                    # News trading was archived: it is nowhere on the dashboard
    names = [c["name"] for c in snap["connections"]]
    assert names == ["Binance market data", "Binance demo account"]
    assert snap["connections"][0]["status"] == "connected"
    assert snap["connections"][1]["status"] == "not_connected" and "bitget" not in json.dumps(snap).lower()


def test_candles_are_only_downloaded_again_when_a_new_candle_has_closed(patched):
    m, feed = make(patched)
    m.cycle()
    n = feed.ex.calls["ohlcv"]
    assert n > 0
    m.cycle(); m.cycle()
    assert feed.ex.calls["ohlcv"] == n                      # nothing new closed: only prices were requested
    assert feed.ex.calls["tickers"] == 3


def test_network_failure_keeps_old_data_and_reports_it_without_crashing(patched):
    m, feed = make(patched)
    m.cycle()
    v, before = feed.version, m.snapshot()["strategies"]
    feed.ex.fail_tickers = True
    feed.prices_at = pd.Timestamp.now(tz="UTC") - pd.Timedelta(minutes=10)      # last good price is old
    m.cycle()
    snap = m.snapshot()
    assert snap["connections"][0]["status"] == "delayed" and "prices" in feed.errors
    assert [r["signal"] for r in snap["strategies"]] == [r["signal"] for r in before]
    feed.ex.fail_tickers = False
    m.cycle()
    assert m.snapshot()["connections"][0]["status"] == "connected"


def test_total_outage_before_any_data_is_shown_as_down_not_a_crash(patched):
    ex = FakeEx(); ex.fail_tickers = True; ex.fail_ohlcv = True
    m, feed = make(patched, ex)
    m.cycle()
    snap = m.snapshot()
    assert snap["connections"][0]["status"] == "down"
    assert all(r["signal"] == "N/A" for r in snap["strategies"]) and snap["open_trades"] == []


def test_a_candle_that_is_not_published_yet_is_not_accepted_as_current(patched, monkeypatch):
    m, feed = make(patched)
    real = dl.download_candles

    def late(base, tf, days, ex=None, spot=False, **kw):
        df = real(base, tf, days, ex, spot, **kw)
        return df.iloc[:-1] if tf == "1h" else df               # newest 1h candle missing

    monkeypatch.setattr(dl, "download_candles", late)
    m.cycle()
    assert "candles 1h" in feed.errors and not feed.candles_fresh("1h")
    assert feed.candles_fresh("1d") and feed.candles_fresh("4h")      # the other timeframes are unaffected


def test_without_demo_execution_there_are_no_trades_at_all_and_nothing_is_simulated(patched):
    """The owner wants demo trades only. The simulated trades of earlier versions are gone; their old file is neither read nor changed."""
    old = json.dumps(dict(positions={"1:BTC": dict(key="1:BTC", sid=1, coin="BTC")}, closed=[dict(sid=1, coin="ETH", net_pnl=5.0)]))
    (patched / "live_state.json").write_text(old)
    m, feed = make(patched)
    m._compute_raw = lambda: m.__dict__.update(_raw_version=feed.version, _raw={st_.id: dict(      # every strategy says BUY on a fresh, complete candle
        weights={c: 1.0 for c in st_.bases}, time=now_floor(st_.timeframe), atr={c: 1.0 for c in st_.bases}, error="", problem="", table=None) for st_ in m.strategies})
    m.cycle(); m.cycle()
    snap = m.snapshot()
    assert not snap["error"] and all(r["signal"] in ("BUY", "MIXED") for r in snap["strategies"])
    assert all("no trade (no orders are sent)" in r["detail"] and "position" not in r["detail"] and not r["eligibility"] for r in snap["strategies"])
    assert snap["open_trades"] == [] and snap["recent_trades"] == [] and snap["desk"]["open"] == [] and m.history() == [] and m.activity()["total"] == 0
    a = snap["account"]
    assert a["source"] == "none" and "No demo trading" in a["label"] and {a[k] for k in ("start_balance", "balance", "pnl_total", "pnl_realized", "pnl_unrealized")} == {None}
    assert snap["results"]["totals"]["trades"] == 0 and snap["execution"] == {"mode": "off"} and snap["real"] is None
    assert "paper" not in json.dumps(snap).lower() and not hasattr(m, "book")
    assert (patched / "live_state.json").read_text() == old and [p.name for p in patched.iterdir()] == ["live_state.json"]


def now_floor(tf):
    from src.live.feed import STEP, last_boundary

    return last_boundary(pd.Timestamp.now(tz="UTC"), tf) - STEP[tf]


def test_buy_sell_hold_labels(patched):
    m, _ = make(patched)
    long_, short_ = {"dir": 1}, {"dir": -1}
    assert m._action(1, None) == "BUY" and m._action(-1, None) == "SELL" and m._action(0, None) == "HOLD"
    assert m._action(1, long_) == "BUY" and m._action(-1, short_) == "SELL"      # signal still on while in the trade
    assert m._action(0, long_) == "SELL" and m._action(0, short_) == "BUY"        # signal gone: exit pending
    assert m._action(-1, long_) == "SELL"


def test_strategy_table_shows_lock_time_for_a_pending_exit(patched):
    from types import SimpleNamespace

    m, _ = make(patched)
    now = pd.Timestamp.now(tz="UTC")
    m.executor = SimpleNamespace(legs={"1:BTC": dict(state="OPEN", dir=1, entry_time=(now - pd.Timedelta(hours=1)).isoformat())})
    m._raw = {1: dict(weights={"BTC": 0.0, "ETH": 0.0}, time=now, atr={}, error="")}
    m.strategies = [s for s in m.strategies if s.id == 1]
    row = m._strategy_rows(now)[0]
    assert row["signal"] == "SELL" and "exit allowed in 3h" in row["detail"]


def test_dashboard_server_serves_page_and_state_and_is_read_only(patched, monkeypatch):
    for n, v in (("V2_BINANCE_DEMO_API_KEY", "AK_secret_value_123"), ("V2_BINANCE_DEMO_API_SECRET", "SK_secret_value_456")):
        monkeypatch.setenv(n, v)
    monkeypatch.setattr(st, "load_dotenv", lambda *a, **k: None)
    monkeypatch.setenv("V2_STATE_DIR", str(patched))      # never touch the real state/ folder
    s = st.LiveSettings.from_env()
    m = Monitor(s, feed=LiveFeed(ex=FakeEx()))
    m.cycle()
    c = TestClient(create_app(m, run_loop=False))
    page, state = c.get("/"), c.get("/api/state")
    assert page.status_code == 200 and "Strategy Lab" in page.text and state.status_code == 200
    body = page.text + state.text
    for secret in ("AK_secret_value_123", "SK_secret_value_456"):
        assert secret not in body
    assert "keys found" in state.text                                  # presence only
    for method in (c.post, c.put, c.delete):
        assert method("/api/state").status_code in (404, 405)
    assert c.get("/docs").status_code == 404 and c.get("/openapi.json").status_code == 404
    assert c.post("/api/order").status_code in (404, 405)               # there is no trading endpoint at all


def test_the_signals_of_all_strategies_open_no_trade_twice_after_a_restart(patched):
    from src.config import ExecConfig
    from src.live.book import Book

    m, feed = make(patched)
    m.cycle()
    now, px = m.clock(), feed.prices.copy()
    first = Book(ExecConfig(), patched / "book.json", 1000.0)
    first.step(now, m._signals(now), px, {}, prices_ok=True)
    again = Book(ExecConfig(), patched / "book.json", 1000.0)                        # a new program, the same file
    again.step(now, m._signals(now), px, {}, prices_ok=True)
    assert first.positions and again.positions == first.positions and len(again.processed) == len(set(again.processed)) == len(first.processed)
