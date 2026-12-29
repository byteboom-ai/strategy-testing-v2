"""Phase 1: random days on one shared Binance position. After every cycle the ownership rule is checked, at the end the accounts must add up."""
import os
import random
from decimal import Decimal

import pandas as pd
import pytest

from tests.test_live_exit_recovery import SEC, live_algos
from tests.test_live_orders import ALGO, ORDER, T0, FakeExchange, rig, sig
from tests.test_p1_shared_positions import books_agree, ms

SEEDS = range(*(int(x) for x in os.environ.get("P1_SEEDS", "0,16").split(",")))          # e.g. P1_SEEDS=100,200 for a longer search


@pytest.mark.parametrize("seed", SEEDS)
def test_random_events_never_break_the_ownership_or_the_accounts(tmp_path, seed):
    """Three strategies on one coin; stops fire (fully or in part, sometimes answered late), exits are refused, filled in part or lost, stops are
    cancelled by hand, the program restarts. After every cycle nothing may be sold that another trade owns; at the end the records must add up."""
    rnd = random.Random(seed)
    weights = {1: 1.0, 2: 0.5, 3: 0.7}
    fx = FakeExchange()
    ex, fx, g = rig(tmp_path, fx=fx)
    now, off = T0, set()

    def signals(t):
        return [sig(sid=s, w=0.0, was=w) if s in off else sig(sid=s, w=w, fresh=t == T0) for s, w in weights.items()]

    ex.step(now, signals(now), {"BTC": 45000.0}, {}, prices_ok=True)
    start = {k: Decimal(g_["qty"]) for k, g_ in ex.legs.items()}
    assert len(start) == 3
    for _ in range(26):
        now += pd.Timedelta(minutes=rnd.choice([1, 7, 45, 90]))
        fx.now_ms = ms(now)
        fx.price["BTCUSDT"] = round(rnd.uniform(44600, 46500), 1)
        live = [c for c in live_algos(fx)]
        event = rnd.choice(["none", "none", "stop", "stop_part", "stop_zero", "hand", "refuse", "exit_part", "lost", "off", "restart", "algo_500", "working"])
        if event.startswith("stop") and live:
            fx.trigger(rnd.choice(live), part={"stop": 1.0, "stop_part": rnd.choice([0.3, 0.6]), "stop_zero": 0.0}[event])
        elif event == "hand" and live:
            fx.algos[rnd.choice(live)]["algoStatus"] = "CANCELED"
        elif event == "refuse":
            fx.reject_exit_count = rnd.choice([1, 2])
        elif event == "exit_part":
            fx.exit_partial = 0.5
        elif event == "lost":
            fx.script = [("POST", ORDER, "timeout_processed"), ("GET", ORDER, ("http", 500, -1000))]
        elif event == "off":
            off.add(rnd.choice([1, 2, 3]))
        elif event == "restart":
            ex, _, g = rig(tmp_path, fx=fx)
            ex.resolve_unfinished_orders(now)
        elif event == "algo_500":
            fx.script = [("GET", ALGO, ("http", 500, -1000))]
        fx.stop_order_working = event == "working"
        ex.step(now, signals(now), {"BTC": fx.price["BTCUSDT"]}, {}, prices_ok=True)
        ex.reconcile_and_repair(fx.state(), now)
        for k, leg in ex.legs.items():                                            # no live stop is ever larger than what its own trade still has
            for c, a in fx.algos.items():
                if a["algoStatus"] == "NEW" and c.split("-", 1)[1] == leg["ids"]["E"][2:]:
                    assert Decimal(a["quantity"]) <= ex._leg_qty(leg), (seed, event, k)
        done = {t["key"] for t in ex.trades}
        assert not any(leg["state"] == "UNEXPLAINED" for leg in ex.legs.values()), (seed, event)
        assert len(done) == len(ex.trades)                                        # nothing is recorded twice
    fx.script, fx.stop_order_working, fx.reject_exit_count, fx.exit_partial = [], False, 0, None
    for i in range(8):                                                           # a quiet end: the 24-hour rule closes what is left
        now = max(now, T0 + pd.Timedelta(hours=24)) + SEC(400)
        fx.now_ms = ms(now)
        ex.step(now, signals(now), {"BTC": fx.price["BTCUSDT"]}, {}, prices_ok=True)
        ex.reconcile_and_repair(fx.state(), now)
    assert {t["key"]: Decimal(t["qty"]) for t in ex.trades} == start and not live_algos(fx)
    for t in ex.trades:
        assert sum(Decimal(str(c["qty"])) for c in t["closings"]) == start[t["key"]] and t["pnl_source"] == "fills"
    books_agree(ex, fx)
