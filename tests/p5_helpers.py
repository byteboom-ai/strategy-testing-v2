"""Shared by the Phase 5 tests: a hand-moved clock, advisors that hang, a stand-in for the open-stops read. No network anywhere."""
import json
import threading
from decimal import Decimal

from src.live import advisor as ad
from src.live import stop_check as sc
from src.live import tracking as tk
from src.live import triggers as tg
from src.live.settings import AIConfig, ManageConfig
from tests.p3_helpers import T1, TID, px, trade

TRG = f"{TID}:T1"
UPDATE = dict(decision="UPDATE_STOP_LOSS", stop_price=100.2)


class Clock:
    """Wall clock and stopwatch, moved by hand."""

    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class Hang:
    """An advisor whose answers do not come until it is released (or never)."""
    name = "mock"

    def __init__(self, answer=None):
        self.go, self.asked, self.answer, self.started = threading.Event(), [], answer or dict(decision="HOLD"), threading.Event()

    def ask(self, request):
        self.asked.append(request)
        self.started.set()
        self.go.wait(60)
        return dict(text=json.dumps(dict(dict(trigger=request["trigger"], reason="late"), **self.answer)), tokens_in=5, tokens_out=5, cost=0.01)


class Rows:
    """Stands in for the read-only demo client: answers the one request the stop check makes, and remembers every call."""

    def __init__(self, rows=None, clock=None, takes=0.0):
        self.rows, self.calls, self.fail, self.clock, self.takes = list(rows or []), [], None, clock, takes

    def _signed(self, venue, path, params=None):
        self.calls.append((venue, path, params))
        if self.clock is not None:
            self.clock.t += self.takes
        if self.fail:
            raise self.fail
        return [dict(r) for r in self.rows]


def stop_row(t, **over):
    """The stop of trade `t` as Binance lists it among the open conditional orders."""
    long = t["dir"] > 0
    return dict(dict(clientAlgoId=t["stop_id"], symbol=f"{t['coin']}USDT", side="SELL" if long else "BUY", positionSide="LONG" if long else "SHORT",
                     quantity=t["qty"], triggerPrice=str(t["sl"]), algoStatus="NEW", actualOrderId=""), **over)


class Env:
    pass


def setup5(tmp_path, advisor=None, clock=None, rows="match", safety="ok", funding="ok", cooldown=15, fee=0.0005, t=None, **ai):
    """A manager with the Phase 5 decision layer. rows: "match" = the exchange shows exactly the stop of the default trade."""
    e = Env()
    e.clock, e.cfg = clock or Clock(), AIConfig(mode="mock", **ai)
    e.trade = t or trade(sl=97.0)
    e.rows = Rows([stop_row(e.trade)] if rows == "match" else rows, e.clock)
    e.state = dict(halted=False, block="")
    e.funding = dict(checked_until=T1.timestamp() * 1000, error=None)
    e.layer = ad.DecisionLayer(e.cfg, tmp_path / "state", advisor or ad.MockAdvisor(e.cfg), lambda coin: Decimal("0.1"), 4.0, clock=e.clock, timer=e.clock,
                               reader=None if rows is None else sc.StopReader(e.rows, clock=e.clock, timer=e.clock),
                               safety=(lambda: dict(e.state)) if safety == "ok" else safety, exit_fee_rate=fee,
                               funding_state=(lambda: dict(e.funding)) if funding == "ok" else funding)
    e.m = tg.Manager(ManageConfig(cooldown_minutes=cooldown, pullback_without_atr=0.5), tmp_path / "state", None, decider=e.layer)
    return e


def look(e, now, price, t=None):
    e.m.step(now, [t or e.trade], px(price), True, None)
    return e.m.store.trades[(t or e.trade)["id"]]


def lines(tmp_path, kind="decision"):
    p = tmp_path / "state" / tk.DECISION_FILE
    out = []
    for x in (p.read_bytes().split(b"\n") if p.exists() else []):
        try:
            out.append(json.loads(x))
        except ValueError:
            pass
    return [r for r in out if kind is None or r.get("kind") == kind]
