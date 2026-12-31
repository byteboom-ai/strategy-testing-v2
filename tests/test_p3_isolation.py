"""Phase 3 is LOG ONLY and cannot get in the way: a real executor on the fake exchange, with the trade manager running in the monitor loop.

Checked here: it sends nothing, it changes none of the executor's files, and an error in any part of it (indicators, tracking, trigger
evaluation, logging) leaves the safety checks, reconciliation, the exchange-side stop handling and the emergency stop exactly as they were.
"""
import ast
import hashlib
from pathlib import Path

import pandas as pd
import pytest

from src.live import manage_indicators as mi
from src.live import tracking as tk
from src.live import triggers as tg
from src.live.feed import LiveFeed
from src.live.monitor import Monitor
from src.live.settings import ManageConfig
from src.live.venue import DEMO, DemoMarket, VenuePrices
from tests.p3_helpers import Minutes, candles, records
from tests.test_live_dashboard_separation import acct_with
from tests.test_live_demo import settings
from tests.test_live_orders import ALGO, ORDER, T0, open_trade

SEC, MIN, H = pd.Timedelta(seconds=1), pd.Timedelta(minutes=1), pd.Timedelta(hours=1)
SRC = Path(__file__).resolve().parents[1] / "src" / "live"


class Client:
    """Stands in for the read-only demo client behind DemoMarket: a fixed mark price, no candles, no network."""

    def __init__(self, price):
        self.price = price

    def public(self, venue, path, params=None):
        return [dict(symbol="BTCUSDT", markPrice=str(self.price))] if path.endswith("premiumIndex") else []


class World:
    def __init__(self, tmp_path, **cfg):
        self.ex, self.fx, self.guard = open_trade(tmp_path)                   # one BTC long, filled at 45010, with its stop on the exchange
        self.now, self.tmp, self.n = T0 + 20 * SEC, tmp_path, 1.0
        self.fx.now_ms = int(self.now.timestamp() * 1000)
        feed = LiveFeed(clock=lambda: self.now)
        feed.refresh = lambda: None
        feed.candles_fresh = lambda tf: True
        feed.data.candles["1h"] = {"BTC": candles([45000.0] * 100, T0.floor("1h"))}
        self.client, self.minutes = Client(45010.0), Minutes()
        self.market = DemoMarket(self.client, ["BTC"], clock=lambda: self.now)
        self.manager = tg.Manager(ManageConfig(cooldown_minutes=0, **cfg), tmp_path / "state", self.minutes)
        w = self

        class Acct:
            def state(self):
                w.n += 1
                return dict(acct_with(w.fx).state(), exchange=dict(w.fx.state(), ok=True, error="", read_started=w.ex.last_write + 60), checked_at=w.n,
                            last_ok_at=None)
        self.m = Monitor(settings(state_dir=tmp_path / "state"), feed=feed, demo=Acct(), executor=self.ex, safety=self.guard, demo_market=self.market,
                         manager=self.manager, clock=lambda: self.now, strategy_list=[])
        self.calls, self.reconciled = [], 0
        real = self.ex.reconcile_and_repair

        def reconcile(*a, **k):
            self.reconciled += 1
            return real(*a, **k)
        self.ex.reconcile_and_repair = reconcile
        for name in ("_safety_tick", "_executor_cycle", "_manage_tick"):
            self._spy(name)

    def _spy(self, name):
        real = getattr(self.m, name)

        def f(*a, **k):
            self.calls.append(name)
            return real(*a, **k)
        setattr(self.m, name, f)

    def cycle(self, price=None, seconds=20):
        self.now += seconds * SEC
        self.fx.now_ms = int(self.now.timestamp() * 1000)
        if price is not None:
            self.client.price = price
        self.calls.clear()
        self.m.cycle()
        assert not self.m.last_cycle_error
        return self.m.snapshot()

    def writes(self):
        return [(m, p) for m, p, _ in self.fx.requests if m != "GET"]

    def files(self):
        """Everything the executor and the safety layer own, byte for byte."""
        out = {}
        for p in sorted(self.tmp.rglob("*")):
            if p.is_file() and p.name not in (tk.STATE_FILE, tk.BACKUP_FILE, tk.LOG_FILE, tk.DAMAGED_FILE, "manage.tmp") and p.suffix != ".db":
                out[str(p.relative_to(self.tmp))] = hashlib.sha256(p.read_bytes()).hexdigest()
        return out


# ====================================================================== it only records
def test_a_run_full_of_triggers_sends_no_order_and_changes_no_executor_file(tmp_path):
    w = World(tmp_path)
    w.cycle()
    sent, files, legs = w.writes(), w.files(), repr(w.ex.legs)
    assert [p for _, p in sent] == [ORDER, ALGO]                                  # the entry and its stop, from before
    for price in (45500.0, 45950.0, 46400.0, 45700.0, 45100.0, 44400.0):          # +1%, +2%, +3%, a pullback, then close to the stop
        w.manager.step(w.now, tg.trades_from_legs(w.ex.legs), VenuePrices(DEMO, {"BTC": price}), True, None)
        w.now += 20 * SEC
    kinds = {r["type"] for g in records(tmp_path, "trigger") for r in g["reasons"]}
    assert kinds == {"milestone", "sharp_pullback", "near_target", "near_stop"} and len(records(tmp_path, "milestone")) == 3
    assert w.writes() == sent and w.files() == files and repr(w.ex.legs) == legs
    assert w.ex.legs["1:BTC"]["state"] == "OPEN" and not w.guard.halted()


def test_inside_the_monitor_loop_it_runs_last_and_the_trade_is_untouched(tmp_path):
    w = World(tmp_path)
    w.cycle()
    sent, stop = w.writes(), w.ex.legs["1:BTC"]["sl_price"]
    snap = w.cycle(price=45600.0)
    assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"]         # safety, reconciliation and trading first; the recorder last
    assert snap["manage"]["log_only"] is True and snap["manage"]["error"] == "" and snap["manage"]["trades"][0]["milestones"] == {"M1": "observed"}
    assert snap["manage"]["last_trigger"]["reasons"] == ["milestone"]
    for _ in range(3):
        w.cycle(price=46500.0)
    assert len(records(tmp_path, "milestone")) == 3
    assert w.writes() == sent and w.ex.legs["1:BTC"]["sl_price"] == stop and w.ex.legs["1:BTC"]["state"] == "OPEN" and not w.guard.halted()
    assert [a for a in w.fx.algos.values() if a["algoStatus"] == "NEW"][0]["triggerPrice"] == str(stop) or float(
        [a for a in w.fx.algos.values() if a["algoStatus"] == "NEW"][0]["triggerPrice"]) == float(stop)


def test_the_manager_gets_demo_prices_and_copies_never_the_executor_itself(tmp_path):
    w, got = World(tmp_path), {}
    real = w.manager.step
    w.manager.step = lambda now, trades, prices, ok, c1h, fresh=True: got.update(trades=trades, prices=prices, c1h=c1h) or real(now, trades, prices, ok, c1h, fresh)
    w.cycle()
    assert got["prices"].venue == DEMO and got["prices"] is not w.market.prices
    assert all(t is not g and not isinstance(v, (dict, list)) for t in got["trades"] for g in w.ex.legs.values() for v in t.values())
    names = {n.id for n in ast.walk(ast.parse((SRC / "monitor.py").read_text(encoding="utf-8"))) if isinstance(n, ast.Name)}
    assert "trades_from_legs" in names


# ====================================================================== an error in it stops nothing
BREAK = {
    "indicators": lambda mp: mp.setattr(mi, "snapshot", lambda *a: 1 / 0),
    "tracking": lambda mp: mp.setattr(tg.Manager, "_observe", lambda *a: 1 / 0),
    "candles": lambda mp: mp.setattr(tg.Manager, "_from_candles", lambda *a: 1 / 0),
    "trigger evaluation": lambda mp: mp.setattr(tg.Manager, "_emit", lambda *a: 1 / 0),
    "logging": lambda mp: mp.setattr(tk.Store, "append", lambda *a: (_ for _ in ()).throw(OSError("disk full"))),
    "saving": lambda mp: mp.setattr(tk.Store, "save", lambda *a: (_ for _ in ()).throw(PermissionError("locked"))),
    "reading the trades": lambda mp: mp.setattr(tg, "trades_from_legs", lambda *a: 1 / 0),
}


@pytest.mark.parametrize("part", list(BREAK))
def test_an_error_in_any_part_of_it_stops_nothing_else(tmp_path, monkeypatch, part):
    w = World(tmp_path)
    w.cycle()
    BREAK[part](monkeypatch)
    n = w.reconciled
    snap = w.cycle(price=45600.0)                                                 # +1.3%: there is something to record, and recording breaks
    assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"]
    if part == "indicators":                                                      # the price triggers simply go on without them
        assert snap["manage"]["error"] == "" and len(records(tmp_path, "milestone")) == 1
    else:
        assert snap["manage"]["error"] and snap["error"] == ""                    # shown as a management error, not as a trading error
    assert not w.guard.halted() and w.ex.legs["1:BTC"]["state"] == "OPEN"         # no halt, no change to the trade
    assert w.reconciled == n + 1 and w.m.last_reconcile is not None               # this cycle's reconciliation ran
    # the stop-loss fires on the exchange while the recorder is still broken: the very next cycle finds and books it, and sends nothing
    stop_id, sent = w.ex.legs["1:BTC"]["ids"]["S"], w.writes()
    w.fx.trigger(stop_id)
    w.cycle(price=44000.0)
    assert w.calls == ["_executor_cycle", "_safety_tick", "_manage_tick"]
    assert "1:BTC" not in w.ex.legs and w.ex.trades[-1]["reason"] == "sl" and w.ex.trades[-1]["closed_by"] == "exchange order"
    assert w.writes() == sent and not w.guard.halted()


def test_a_broken_recorder_does_not_stop_a_real_halt_from_being_raised(tmp_path, monkeypatch):
    w = World(tmp_path)
    w.cycle()
    BREAK["tracking"](monkeypatch)
    w.fx.positions[("BTCUSDT", "LONG")] = 9.0                                     # the account suddenly holds something V2 does not know
    w.cycle()
    assert w.guard.halted() and w.m.manage_error                                  # reconciliation still saw it and halted


def test_the_emergency_stop_and_the_safety_code_do_not_use_the_new_modules():
    root = SRC.parents[1]
    for f in [SRC / "safety.py", SRC / "executor.py", SRC / "orders.py", SRC / "book.py", SRC / "venue.py", root / "scripts" / "emergency_stop.py"]:
        text = f.read_text(encoding="utf-8")
        assert not any(w in text for w in ("triggers", "tracking", "manage_indicators", "Manager(")), f.name


@pytest.mark.parametrize("name", ["triggers.py", "tracking.py", "manage_indicators.py"])
def test_the_new_modules_cannot_reach_an_order(name):
    """They import no order code, no executor, no safety state and no HTTP library; the only request they know is one public GET."""
    tree = ast.parse((SRC / name).read_text(encoding="utf-8"))
    mods = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            mods |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods |= {(n.module or "") + "." + a.name for a in n.names} | {n.module or ""}
    bad = ("orders", "executor", "execution", "safety", "httpx", "requests", "ccxt", "book", "demo", "anthropic")
    assert not [m for m in mods if any(part in bad for part in m.split("."))], mods
    text = (SRC / name).read_text(encoding="utf-8")
    assert not any(w in text for w in ("_signed", "POST", "DELETE", ".post(", ".delete(", "replace_stop", "_exit_leg", "sl_price\"] ="))
    assert name != "triggers.py" or text.count("client.public(") == 1


def test_run_live_builds_it_only_next_to_a_real_executor_and_with_its_own_short_timeout():
    text = (SRC.parents[1] / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert "if execu is not None and s.manage.enabled:" in text and "DemoClient(s, timeout=s.manage.minute_timeout_seconds)" in text


def test_strategies_and_entry_code_do_not_know_the_new_modules():
    root = SRC.parents[0]
    for f in [root / "indicators.py", root / "engine.py", root / "config.py", SRC / "signals.py", SRC / "feed.py", *sorted((root / "strategies").glob("*.py"))]:
        text = f.read_text(encoding="utf-8")
        assert not any(w in text for w in ("manage_indicators", "triggers", "tracking", "ManageConfig")), f.name
