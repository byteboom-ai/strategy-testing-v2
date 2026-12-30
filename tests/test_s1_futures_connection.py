"""The connection check counts the FUTURES account (balance, positions, orders), not the spot account. No network."""
import time

import httpx
import pytest

from src.live import demo as dm
from src.live import safety as sf
from src.live.monitor import Monitor
from tests.test_live_demo import FUT_OK, SPOT_OK, _NoFeed, settings

DOWN = {"code": -1001, "msg": "Internal error; unable to process your request."}


class World:
    """A demo account whose spot side, futures balance and positions can each be switched off, and a clock that can be moved."""

    def __init__(self, tmp_path, monkeypatch, read_exchange=True):
        self.spot = self.balance = self.positions = True
        self.t = 1_800_000_000.0
        monkeypatch.setattr(time, "time", lambda: self.t)
        self.acct = dm.DemoAccount(settings(), transport=httpx.MockTransport(self.handler), read_exchange=read_exchange)
        self.guard = sf.SafetyGuard(tmp_path, clock=lambda: sf.pd.Timestamp(self.t, unit="s", tz="UTC"))
        self.m = Monitor(settings(state_dir=tmp_path / "paper"), feed=_NoFeed(), demo=self.acct, safety=self.guard)

    def handler(self, req):
        assert req.method == "GET"
        p = req.url.path
        if p.endswith("/time"):
            return httpx.Response(200, json={"serverTime": int(self.t * 1000)})
        if req.url.host == "demo-api.binance.com":
            return httpx.Response(200, json=SPOT_OK) if self.spot else httpx.Response(503, json=DOWN)
        if p == "/fapi/v3/balance":
            return httpx.Response(200, json=FUT_OK) if self.balance else httpx.Response(503, json=DOWN)
        return httpx.Response(200, json=[]) if self.positions else httpx.Response(503, json=DOWN)

    def minutes(self, n, step=30):
        """`n` minutes of running: the account is read and the safety checks run every `step` seconds."""
        for _ in range(int(n * 60 / step)):
            self.t += step
            self.acct.refresh()
            self.m._safety_tick()
        return self.guard.halted()


def test_spot_working_does_not_hide_a_futures_failure(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    assert w.minutes(1) is None and w.acct.state()["trading_ok_at"] == w.t
    w.balance = w.positions = False
    assert w.minutes(9) is None                                                        # 9 minutes: not yet
    st = w.acct.state()
    assert st["status"] == "partial" and st["last_ok_at"] == w.t and st["trading_ok_at"] < w.t - 500     # spot still answers
    h = w.minutes(2)
    assert h["source"] == "connection" and "futures" in h["reason"]


def test_a_spot_failure_alone_never_halts(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.spot = False
    assert w.minutes(30) is None and w.acct.state()["status"] == "partial"


def test_balance_readable_but_positions_not_counts_as_unreachable(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.minutes(1)
    w.positions = False
    assert w.minutes(11)["source"] == "connection"
    st = w.acct.state()
    assert st["status"] == "partial" and "positions and orders" in st["detail"] and st["futures"]["ok"] and not st["exchange"]["ok"]


def test_never_readable_since_the_start_halts_too(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.balance = False
    assert w.minutes(9) is None and w.minutes(2)["source"] == "connection"


def test_the_halt_clears_by_itself_two_minutes_after_futures_are_back_not_after_spot_is(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.balance = w.spot = False
    assert w.minutes(11)
    w.spot = True
    assert w.minutes(10)["source"] == "connection"                                     # spot alone is back: still halted
    w.balance = True
    assert w.minutes(1.5) and w.minutes(1.5) is None


@pytest.mark.parametrize("read_exchange", [True, False])
def test_a_full_reading_is_what_counts(tmp_path, monkeypatch, read_exchange):
    w = World(tmp_path, monkeypatch, read_exchange=read_exchange)
    w.positions = False
    w.minutes(1)
    assert (w.acct.state()["trading_ok_at"] is None) == read_exchange                   # positions are only needed where they are read at all
