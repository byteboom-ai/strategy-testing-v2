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
    a = snap["account"]
    assert a["start_balance"] == 9000.0 and a["balance"] == pytest.approx(a["start_balance"] + a["pnl_total"])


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


def test_open_trades_and_history_reach_the_dashboard_with_the_requested_fields(patched):
    m, feed = make(patched)
    feed.prices = {"BTC": 101.0, "ETH": 100.0}
    feed.prices_at = pd.Timestamp.now(tz="UTC")
    now = pd.Timestamp.now(tz="UTC")
    from src.live.book import Signal

    old = Signal(1, "Trend following", "1d", now.floor("1D") - pd.Timedelta(days=1), {"BTC": 1.0}, {"BTC": 5.0}, True)
    m.book.step(now - pd.Timedelta(hours=30), [old], {"BTC": 100.0}, {})            # opened 30h ago ...
    m.book.step(now, [old], {"BTC": 100.0}, {})                                     # ... closed by the 24h rule
    new = Signal(2, "Mean reversion", "1d", now.floor("1D") - pd.Timedelta(days=1), {"BTC": 1.0}, {"BTC": 5.0}, True)
    m.book.step(now, [new], {"BTC": 100.0}, {})
    snap = m.build_snapshot()
    ot = snap["open_trades"]
    assert len(ot) == 1 and set(ot[0]) >= {"coin", "entry_price", "current_price", "pnl_usd", "pnl_pct", "held", "side", "strategy"}
    assert ot[0]["current_price"] == 101.0 and ot[0]["pnl_usd"] > 0 and ot[0]["entry_price"] == 100.0
    rt = snap["recent_trades"]
    assert len(rt) == 1 and rt[0]["reason"] == "time" and set(rt[0]) >= {"coin", "pnl_usd", "entry_price", "exit_price", "held"}
    a = snap["account"]
    assert a["pnl_realized"] == pytest.approx(rt[0]["pnl_usd"]) and a["pnl_total"] == pytest.approx(a["pnl_realized"] + a["pnl_unrealized"])


def test_buy_sell_hold_labels(patched):
    m, _ = make(patched)
    long_, short_ = {"dir": 1}, {"dir": -1}
    assert m._action(1, None) == "BUY" and m._action(-1, None) == "SELL" and m._action(0, None) == "HOLD"
    assert m._action(1, long_) == "BUY" and m._action(-1, short_) == "SELL"      # signal still on while in the trade
    assert m._action(0, long_) == "SELL" and m._action(0, short_) == "BUY"        # signal gone: exit pending
    assert m._action(-1, long_) == "SELL"


def test_strategy_table_shows_lock_time_for_a_pending_exit(patched):
    m, _ = make(patched)
    from src.live.book import Signal

    now = pd.Timestamp.now(tz="UTC")
    m.book.step(now - pd.Timedelta(hours=1), [Signal(1, "Trend following", "1d", now.floor("1D") - pd.Timedelta(days=1), {"BTC": 1.0}, {"BTC": 5.0}, True)], {"BTC": 100.0}, {})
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


def test_state_file_survives_a_restart_without_duplicate_trades(patched):
    m, _ = make(patched)
    m.cycle()
    n = len(m.book.positions)
    m2, _ = make(patched)
    m2.cycle()
    assert len(m2.book.positions) >= n
    keys = [p["entry_key"] for p in m2.book.positions.values()]
    assert len(keys) == len(set(keys))
