"""Shared by the Phase 6 tests. NO NETWORK ANYWHERE and no real Claude: the AI provider is a function inside the test process
(an httpx2 mock transport under the real `anthropic` library), and Binance is the stateful fake exchange of the earlier phases.

What these tests can prove: that the code sends the right request, treats every kind of answer and failure correctly, and that Python's
checks and the existing executor behave as designed. What they can NOT prove: that the real Claude service accepts the request, or how
good its decisions are. That needs a real credential and the demo procedure in docs/V2_DESIGN.md.
"""
import json
import time
from decimal import Decimal

import httpx2

from src.live import advisor as ad
from src.live import ai_actions as act
from src.live import claude_advisor as ca
from src.live import extension as ext
from src.live import stop_check as sc
from src.live import tracking as tk
from src.live import triggers as tg
from src.live.settings import AIConfig, HoldConfig, ManageConfig
from tests.p3_helpers import T1, trade
from tests.p5_helpers import Clock, Rows, stop_row
from tests.test_live_orders import T0, sig, step
from tests.test_p3_isolation import World

TOKEN = "tok-TEST-not-a-real-credential-0123456789"
SEC = 1


# ====================================================================== the fake AI provider (under the real library)
def message(text, stop_reason="end_turn", tin=1200, tout=300, model="claude-opus-5-6", content=None):
    """The JSON body of a Messages API answer."""
    return dict(id="msg_test", type="message", role="assistant", model=model, stop_sequence=None, stop_reason=stop_reason,
                content=[dict(type="text", text=text)] if content is None else content, usage=dict(input_tokens=tin, output_tokens=tout))


def error(status, kind, text="nope"):
    return httpx2.Response(status, json=dict(type="error", error=dict(type=kind, message=text)))


class Provider:
    """Answers each request with the next scripted item: a dict/str (the model's JSON answer or raw text), an httpx2.Response, an
    exception to raise, or a callable(request). Remembers every request it saw."""

    def __init__(self, *script):
        self.script, self.seen = list(script), []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.seen.append(dict(url=str(request.url), headers=dict(request.headers), body=body))
        item = self.script.pop(0) if self.script else dict(decision="HOLD")
        if callable(item):
            item = item(request)
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, httpx2.Response):
            return item
        if isinstance(item, dict) and "decision" in item:
            trig = json.loads(body["messages"][0]["content"])["trigger"]
            item = json.dumps(dict(dict(trigger=trig, stop_price=None, reason="test evidence"), **item))
        return httpx2.Response(200, json=item if isinstance(item, dict) else message(item))

    def client(self):
        return httpx2.Client(transport=httpx2.MockTransport(self))


def real_advisor(provider, cfg=None, **cred):
    cfg = cfg or AIConfig(mode="real")
    return ca.RealAdvisor(cfg, **(cred or dict(auth_token=TOKEN)), http_client=provider.client())


class Env:
    pass


def setup6(tmp_path, *script, clock=None, cooldown=15, rows="match", t=None, execute=False, **ai):
    """The trigger manager + decision layer of Phase 5, with the REAL advisor class talking to a fake provider."""
    e = Env()
    e.clock, e.cfg, e.provider = clock or Clock(), AIConfig(mode="real", execute=execute, **ai), Provider(*script)
    e.trade = t or trade(sl=97.0)
    e.rows = Rows([stop_row(e.trade)] if rows == "match" else rows, e.clock)
    e.state, e.funding = dict(halted=False, block=""), dict(checked_until=T1.timestamp() * 1000, error=None)
    e.advisor = real_advisor(e.provider, e.cfg)
    e.layer = ad.DecisionLayer(e.cfg, tmp_path / "state", e.advisor, lambda coin: Decimal("0.1"), 4.0, clock=e.clock, timer=e.clock,
                               reader=sc.StopReader(e.rows, clock=e.clock, timer=e.clock), safety=lambda: dict(e.state), exit_fee_rate=0.0005,
                               funding_state=lambda: dict(e.funding))
    e.m = tg.Manager(ManageConfig(cooldown_minutes=cooldown, pullback_without_atr=0.5), tmp_path / "state", None, decider=e.layer)
    return e


def wait(layer, seconds=10):
    """Let every question that is with the advisor come back (the worker is a real thread)."""
    for fl in list(layer.flights.values()):
        assert fl.done.wait(seconds), "the advisor's worker did not finish"


def ask(e, now, price, t=None):
    """One look that sends what is owed, then (once the worker is back) one that records the answer."""
    from tests.p3_helpers import px

    e.m.step(now, [t or e.trade], px(price), True, None)
    wait(e.layer)
    e.m.answers(now, [t or e.trade], px(price), True)
    return e.m.store.trades[(t or e.trade)["id"]]


def records(tmp_path, name=tk.DECISION_FILE, kind="decision", folder="state"):
    p, out = tmp_path / folder / name, []
    for x in (p.read_bytes().split(b"\n") if p.exists() else []):
        try:
            out.append(json.loads(x))
        except ValueError:
            pass
    return [r for r in out if kind is None or r.get("kind") == kind]


# ====================================================================== the whole bot on the fake exchange, with an advisor named "real"
class Said:
    """A stand-in for the real advisor in the tests of what PYTHON does with a decision. It carries the real advisor's name, so the
    layer treats its answers as real-mode answers. It is NOT Claude and calls nothing."""
    name = "real"

    def __init__(self, *answers):
        self.answers, self.asked, self.default = list(answers), [], dict(decision="HOLD")

    def estimate(self, request):
        return 0.01

    def ask(self, request):
        self.asked.append(request)
        a = self.answers.pop(0) if self.answers else self.default
        if callable(a):
            a = a(request)
        if isinstance(a, BaseException):
            raise a
        text = a if isinstance(a, str) else json.dumps(dict(dict(trigger=request["trigger"], reason="test evidence"), **a))
        return dict(text=text, tokens_in=1000, tokens_out=200, cost=0.008, model="claude-test", latency=0.1, status="ok")


class TimeServer:
    """Binance's clock for the clock watch: this machine's time plus `skew` seconds."""

    def __init__(self, skew=0.0):
        self.skew, self.fail = skew, None

    def public(self, venue, path, params=None):
        if self.fail:
            raise self.fail
        return dict(serverTime=int((time.time() + self.skew) * 1000))


def prices_stay(w):
    """The trades open now get no take-profit (as a trade from before 31 Dec 2026), so a HOLD moves neither of their prices."""
    w.ex._give_targets = lambda: None
    for key, leg in w.ex.legs.items():
        for box in (leg, leg["book_pos"], w.ex.book.positions[key]):
            for k in ("tp", "tp_price", "tp_dist"):
                box.pop(k, None)


def world6(tmp_path, *answers, execute=True, hold=None, mode="real", second_trade=False, cooldown=0, prices_follow=False, **ai):
    """World (real executor + monitor on the fake exchange, one BTC long filled at 45010 with its stop at 44260) plus the Phase 6
    parts wired exactly as scripts/run_live.py wires them. `hold` = HoldConfig or None.
    prices_follow: False = the trades have no take-profit, so a HOLD moves no price and the test sees only the rule it is about (extension,
    shared positions, the checks before acting ...). True = as the bot runs: tests/test_s17_take_profit.py and tests/test_p6_wiring.py."""
    w = World(tmp_path)
    w.manager.cfg = ManageConfig(cooldown_minutes=cooldown)
    if second_trade:
        step(w.ex, T0, sig(sid=2, w=0.5))                                     # a second strategy's trade on the SAME Binance position
    if not prices_follow:
        prices_stay(w)
    w.cfg = AIConfig(mode=mode, execute=execute, **ai)
    w.said = Said(*answers)
    if mode == "mock":
        w.said.name = "mock"
    w.reads, w.time, w.recon_age_extra = _FxReads(w.fx), TimeServer(), 0.0
    real_state = w.m.demo.state

    def state():
        d = real_state()
        d["exchange"]["read_started_mono"] = time.monotonic() - w.recon_age_extra
        return d
    w.m.demo.state = state

    def safety():
        age = w.m.reconcile_age()
        return dict(halted=w.guard.halted() is not None, reconcile_age=age,
                    block=sc.safety_block(w.guard, lambda: w.m.last_reconcile, lambda: age, w.cfg.reconcile_max_age_seconds))
    w.safety = safety
    w.layer = ad.DecisionLayer(w.cfg, tmp_path / "state", w.said, lambda coin: Decimal("0.1"), 4.0, reader=sc.StopReader(w.reads), exit_fee_rate=0.0005,
                               safety=lambda: w.safety(), funding_state=lambda: dict(checked_until=w.now.timestamp() * 1000, error=None))
    w.watch = act.ClockWatch(w.time)
    w.watch.sample()
    w.manager.decider = w.layer
    w.actor = act.Actor(w.cfg, tmp_path / "state", w.ex, w.layer, safety=lambda: w.safety(), clock_watch=w.watch,
                        price_of=lambda symbol: w.client.price, min_hold_hours=4.0, armed=lambda: True) if w.cfg.acts else None
    w.m.actor = w.actor
    w.hold = None
    if hold is not None:
        w.hold = ext.HoldPolicy(hold, tmp_path / "state", normal_limit_hours=24.0, trades=lambda: tg.trades_from_legs(w.ex.legs), decider=w.layer,
                                safety=lambda: w.safety(), clock_ok=lambda: w.watch.view(w.cfg.max_clock_offset_seconds, w.cfg.clock_max_age_seconds))
        w.layer.hold_of = w.hold.facts
        w.manager.hold = w.m.hold = w.ex.book.hold_policy = w.hold
    w.ex.legs["1:BTC"]["fill_time"] = T0.isoformat()
    w.cycle()
    return w


class _FxReads:
    def __init__(self, fx):
        self.fx, self.calls = fx, []

    def _signed(self, venue, path, params=None):
        self.calls.append((venue, path))
        return [dict(a) for a in self.fx.algos.values() if a["algoStatus"] == "NEW"]


def go(w, price=None, seconds=20):
    """One cycle; then, as the running bot does between cycles, look for the advisor's answer until none is awaited."""
    snap = w.cycle(price=price, seconds=seconds)
    for _ in range(5):
        if not (w.layer.flights or w.layer.outbox):
            break
        wait(w.layer)
        w.m._ai_look()
        assert not w.m.manage_error, w.m.manage_error
    return snap


def stops(w):
    """The stop-loss orders that are ACTIVE on the fake exchange: client id -> (quantity, trigger price)."""
    return {c: (a["quantity"], a["triggerPrice"]) for c, a in w.fx.algos.items() if a["algoStatus"] == "NEW"}


def actions(tmp_path):
    return records(tmp_path, act.ACTION_FILE, "action")


def holds(tmp_path):
    return records(tmp_path, ext.HOLD_FILE, None)


HOLD_ON = HoldConfig(extension_enabled=True)
