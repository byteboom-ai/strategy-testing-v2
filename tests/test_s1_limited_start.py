"""A restart that finds something unexplained on the account: no new trades, V2's own trades on other coins and sides are still managed,
and the coin and side concerned are not touched. Fake exchange, no network."""
import time

import pandas as pd
import pytest

from src.live import instance as inst
from src.live import orders as od
from src.live import venue as vn
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings
from tests.test_live_orders import H, T0, rig, sig
from tests.test_v2_separation import EMPTY, Market, reading

M = pd.Timedelta(minutes=1)
PROD = vn.VenuePrices(vn.PRODUCTION, BTC=45000.0, ETH=3000.0)
BTC, ETH = ("BTCUSDT", "LONG"), ("ETHUSDT", "LONG")
BOTH = ("BTCUSDT", "ETHUSDT")
UNKNOWN_ETH_ORDER = dict(algo=[dict(clientAlgoId="web_1", symbol="ETHUSDT", positionSide="LONG")])


class Acct:
    """The demo account as the bot reads it: the fake exchange plus things somebody else put there."""

    def __init__(self, fx):
        self.fx, self.n, self.add, self.ok, self.read_started = fx, 0, {}, True, None

    def state(self):
        self.n += 1
        e = reading(self.fx)
        e = dict(e, positions=dict(e["positions"]), algo=list(e["algo"]) + list(self.add.get("algo", [])),
                 open_orders=list(e["open_orders"]) + list(self.add.get("open_orders", [])), ok=self.ok, error="" if self.ok else "timed out")
        if self.read_started is not None:
            e["read_started"] = self.read_started
        return dict(exchange=e, checked_at=float(self.n), last_ok_at=None, futures={}, status="connected", detail="", demo_verified=True, spot=None)


class World:
    def __init__(self, tmp_path, eth_trade=False):
        ex, self.fx, _ = rig(tmp_path, folder="state/demo_exec", symbols=BOTH)
        sigs = [sig()] + ([sig(coin="ETH", sid=2, atr=30.0)] if eth_trade else [])
        ex.step(T0, sigs, {"BTC": 45000.0, "ETH": 3000.0}, {}, prices_ok=True)          # V2's own trades, opened before the restart
        self.ex, _, self.g = rig(tmp_path, fx=self.fx, folder="state/demo_exec", symbols=BOTH)     # the restart
        self.acct, self.startup = Acct(self.fx), inst.StartupCheck(tmp_path / "state")
        self.m = Monitor(settings(state_dir=tmp_path / "state"), feed=_NoFeed(), demo=self.acct, executor=self.ex, safety=self.g,
                         demo_market=Market(BTC=45000.0, ETH=3000.0), startup=self.startup)
        self.m._safety_tick = lambda: None

    def cycle(self, now, *sigs):
        self.m._executor_cycle(now, list(sigs), PROD, True)
        return self.startup.result

    def stops(self):
        return sorted(a["symbol"] for a in self.fx.algos.values() if a["algoStatus"] == "NEW")


FRESH_ETH = dict(coin="ETH", sid=3, atr=30.0)


# ====================================================================== what is frozen
@pytest.mark.parametrize("found,frozen", [
    (dict(positions={ETH: 1.0}), {ETH}),
    (dict(positions={BTC: 0.6}), {BTC}),                                               # more than V2 recorded on its own side
    (dict(algo=[dict(clientAlgoId="S-3-BTC-L-26122805", symbol="BTCUSDT", positionSide="SHORT")]), {("BTCUSDT", "SHORT")}),
    (dict(algo=[dict(clientAlgoId=None, symbol="BTCUSDT")]), {BTC, ("BTCUSDT", "SHORT")}),      # no side given: both sides of that coin
    (dict(open_orders=[dict(clientOrderId="web_x", symbol="ETHUSDT")]), {ETH, ("ETHUSDT", "SHORT")})])
def test_only_the_coin_and_side_concerned_are_frozen(tmp_path, found, frozen):
    w = World(tmp_path)
    e = reading(w.fx)
    e.update({k: {**e[k], **v} if isinstance(v, dict) else [*e[k], *v] for k, v in found.items()})
    r = inst.StartupCheck(tmp_path / "state").check(e)
    assert r.status == "limited" and r.frozen == frozen


def test_an_order_that_names_no_coin_is_a_full_stop(tmp_path):
    w = World(tmp_path)
    r = inst.StartupCheck(tmp_path / "state").check(dict(reading(w.fx), open_orders=[dict(clientOrderId="x", symbol=None)]))
    assert r.status == "refused"


def test_another_account_is_still_a_full_stop_also_with_open_trades(tmp_path):
    w = World(tmp_path)
    (tmp_path / "state" / inst.MARKER_FILE).write_text('{"instance": "v2", "created_at": "t", "first_start": {"verified_empty_at": "t", "account": "a"}}')
    r = inst.StartupCheck(tmp_path / "state").check(dict(reading(w.fx), account="b", **UNKNOWN_ETH_ORDER))
    assert r.status == "refused" and "different demo account" in r.text


# ====================================================================== the running bot
def test_an_unknown_eth_order_blocks_new_trades_but_not_the_btc_exit(tmp_path):
    w = World(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    r = w.cycle(T0 + H, sig(fresh=False), sig(t=T0 + H, **FRESH_ETH))
    assert r.status == "limited" and r.frozen == {ETH} and w.g.halted()["source"] == "startup"
    assert w.fx.positions == {BTC: 0.0123} and w.ex.legs["1:BTC"]["state"] == "OPEN"   # nothing new was opened
    w.cycle(T0 + 24 * H + M, sig(fresh=False))
    assert not w.fx.positions and w.ex.trades[-1]["reason"] == "time" and not w.stops()
    row = next(c for c in w.m.build_snapshot()["connections"] if c["name"] == "Version 2 start-up check")
    assert row["status"] in ("partial", "blocked") and "web_1" in row["detail"]


def test_resuming_the_halt_does_not_open_the_door_while_the_cause_is_there(tmp_path):
    w = World(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    w.cycle(T0 + H, sig(fresh=False))
    w.g.resume()
    for coin in (dict(coin="BTC", sid=4), FRESH_ETH):
        w.ex.step(T0 + 2 * H, [sig(fresh=False), sig(t=T0 + 2 * H, **coin)], vn.VenuePrices(vn.DEMO, BTC=45000.0, ETH=3000.0), {}, signal_prices=PROD)
    assert w.fx.positions == {BTC: 0.0123} and any("cannot match" in (r.get("reason") or "") for r in w.ex.journal.records)
    w.cycle(T0 + 2 * H + M, sig(fresh=False))
    assert w.g.halted()["source"] == "startup"                                         # and the halt is back at the next cycle


def test_a_side_with_something_unexplained_is_not_touched_and_the_other_trade_is_still_closed(tmp_path):
    w = World(tmp_path, eth_trade=True)
    w.fx.positions[BTC] += 0.5                                                         # somebody else's quantity on V2's own coin and side
    stop = w.ex.legs["1:BTC"]["ids"]["S"]
    r = w.cycle(T0 + H, sig(fresh=False), sig(coin="ETH", sid=2, atr=30.0, fresh=False))
    assert r.status == "limited" and r.frozen == {BTC}
    n = len(w.fx.writes())
    w.cycle(T0 + 24 * H + M, sig(fresh=False), sig(coin="ETH", sid=2, atr=30.0, fresh=False))
    assert [t["coin"] for t in w.ex.trades] == ["ETH"] and ETH not in w.fx.positions   # V2's ETH trade: closed at its limit
    assert w.fx.positions[BTC] == pytest.approx(0.5123) and w.ex.legs["1:BTC"]["state"] == "OPEN"
    assert w.fx.algos[stop]["algoStatus"] == "NEW"
    assert len(w.fx.writes()) > n and not [x for x in w.fx.writes()[n:] if "BTC" in str(x)]      # not one order, stop or cancel on BTC
    row = next(r for r in w.ex.open_rows(vn.VenuePrices(vn.DEMO, BTC=45000.0)) if r["coin"] == "BTC")
    assert "NOT MANAGED" in row["alert"]


def test_once_the_cause_is_gone_the_trade_is_managed_again_and_a_person_resumes_new_trades(tmp_path):
    w = World(tmp_path)
    w.fx.positions[BTC] += 0.5
    w.cycle(T0 + 24 * H + M, sig(fresh=False))
    assert w.ex.legs["1:BTC"]["state"] == "OPEN" and w.ex.frozen_sides == {BTC}
    w.fx.positions[BTC] -= 0.5                                                         # the person closed what was not V2's
    r = w.cycle(T0 + 24 * H + 2 * M, sig(fresh=False))
    assert r.status == "ok" and "gone" in r.text and not w.ex.frozen_sides and not w.ex.entry_block
    assert not w.fx.positions and w.ex.trades[-1]["reason"] == "time"                  # overdue: closed at once
    w.cycle(T0 + 25 * H, sig(t=T0 + 25 * H, **FRESH_ETH))
    assert not w.fx.positions and w.g.halted()["source"] == "startup"                  # still halted: that needs a person
    w.g.resume()
    w.cycle(T0 + 25 * H + M, sig(t=T0 + 25 * H, **FRESH_ETH))
    assert ETH in w.fx.positions and w.g.halted() is None


def test_when_its_own_trades_are_gone_and_the_cause_is_not_it_stops_fully(tmp_path):
    w = World(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    w.cycle(T0 + 24 * H + M, sig(fresh=False))
    assert not w.fx.positions
    assert w.cycle(T0 + 24 * H + 2 * M, sig(fresh=False)).status == "refused"
    n = len(w.fx.requests)
    w.cycle(T0 + 25 * H, sig(t=T0 + 25 * H, **FRESH_ETH))
    assert len(w.fx.requests) == n and "STOPPED" in w.m.build_snapshot()["error"]


def test_one_failed_or_stale_reading_changes_nothing(tmp_path):
    w = World(tmp_path)
    w.acct.add = UNKNOWN_ETH_ORDER
    assert w.cycle(T0 + H, sig(fresh=False)).frozen == {ETH}
    w.acct.add, w.acct.ok = {}, False                                                  # the account cannot be read
    assert w.cycle(T0 + H + M, sig(fresh=False)).frozen == {ETH}
    w.acct.ok, w.ex.last_write = True, time.time()                                     # readable, but read before our own last order
    w.acct.read_started = w.ex.last_write - 1
    assert w.cycle(T0 + H + 2 * M, sig(fresh=False)).status == "limited"
    w.acct.read_started = w.ex.last_write + 60
    assert w.cycle(T0 + H + 3 * M, sig(fresh=False)).status == "ok"


# ====================================================================== the locks themselves
def test_nothing_can_be_sent_on_a_frozen_side_and_no_entry_anywhere(tmp_path):
    w = World(tmp_path, eth_trade=True)
    leg = w.ex.legs["1:BTC"]
    w.ex.frozen_sides, w.ex.entry_block = {BTC}, "start-up check"
    side = dict(symbol="BTCUSDT", positionSide="LONG", quantity=leg["qty"])
    for kind, params in (("exit", dict(side, newClientOrderId=leg["ids"]["X"])), ("stop", dict(side, clientAlgoId=leg["ids"]["S"])),
                         ("cancel", dict(symbol="BTCUSDT", clientAlgoId=leg["ids"]["S"])), ("cancel", dict(symbol="BTCUSDT", clientAlgoId="S-9-BTC-L-26122210-V2")),
                         ("entry", dict(symbol="ETHUSDT", positionSide="SHORT", quantity="1", newClientOrderId="E-9-ETH-S-26122210-V2"))):
        with pytest.raises(od.ExecutionDisabled):
            w.ex.gate(kind, params)
    w.ex.gate("cancel", dict(symbol="ETHUSDT", clientAlgoId=w.ex.legs["2:ETH"]["ids"]["S"]))      # the other side is free
    assert w.ex.replace_stop("1:BTC", 44900.0, T0 + H, 45500.0) == "refused"
    assert w.ex.book.close_by_decision("1:BTC", T0 + 5 * H, 45000.0, "ai") is False and "1:BTC" in w.ex.book.positions
    w.ex.close_leg(dict(key="1:BTC", reason="time"), T0 + H)
    assert leg["state"] == "OPEN" and w.fx.algos[leg["ids"]["S"]]["algoStatus"] == "NEW"


def test_a_stop_that_fired_on_a_frozen_side_is_left_for_a_person(tmp_path):
    w = World(tmp_path)
    w.fx.positions[BTC] += 0.5
    w.cycle(T0 + H, sig(fresh=False))
    n = len(w.fx.writes())
    w.fx.trigger(w.ex.legs["1:BTC"]["ids"]["S"])                                       # V2's own stop fires on the exchange
    w.cycle(T0 + H + M, sig(fresh=False))
    assert len(w.fx.writes()) == n and w.fx.positions[BTC] == pytest.approx(0.5)       # nothing was sent after it; the rest is not V2's
    assert w.startup.result.status in ("limited", "refused")


def test_first_start_rules_are_unchanged(tmp_path):
    r = inst.StartupCheck(tmp_path).check(dict(EMPTY, positions={BTC: 0.01}))
    assert r.status == "refused" and "EMPTY" in r.text and not r.frozen
