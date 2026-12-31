"""Demo order execution, tested against a stateful FAKE exchange (httpx.MockTransport). Nothing here touches the network.

Covers: execution disabled by default / gates, strict order validation, write-ahead journal + duplicate protection, unknown-outcome
handling, stop-loss placement from the real fill, 4-24h exits, exchange-side stops, halt behaviour, restart recovery, secrets.
"""
import json
from decimal import Decimal

import httpx
import pandas as pd
import pytest

from src.config import ExecConfig
from src.live import demo as dm
from src.live import executor as exm
from src.live import instance as inst
from src.live import orders as od
from src.live.book import Signal
from src.live.execution import SymbolRules
from src.live.safety import SafetyGuard
from tests.helpers import proven
from tests.test_live_demo import KEY, SECRET, settings

T0 = pd.Timestamp("2026-12-22 10:20", tz="UTC")
H = pd.Timedelta(hours=1)
RULES = {
    "BTCUSDT": SymbolRules("BTCUSDT", Decimal("0.10"), Decimal("0.0001"), Decimal("0.0001"), Decimal("50")),
    "ETHUSDT": SymbolRules("ETHUSDT", Decimal("0.01"), Decimal("0.001"), Decimal("0.001"), Decimal("20")),
}
ORDER, ALGO = od.ORDER, od.ALGO


# ====================================================================== the fake exchange
class FakeExchange:
    def __init__(self):
        self.price = {"BTCUSDT": 45000.0, "ETHUSDT": 3000.0}
        self.slip = 10.0                     # market buys fill this much above the price, sells below
        self.available = 5000.0
        self.positions: dict = {}            # (symbol, positionSide) -> qty
        self.avg: dict = {}                  # (symbol, positionSide) -> average entry
        self.orders: dict = {}               # client id -> order
        self.algos: dict = {}                # client id -> algo
        self.trades: dict = {}               # orderId -> [trade]
        self.requests: list = []             # (method, path, params)
        self.script: list = []               # [(method, path, directive)] consumed in order
        self.before = None                   # callback(req) just before a write is processed
        self._id = 1000
        self.reject_algo = set()             # algo types the exchange refuses (400, -2021)
        # --- realism switches (the REAL demo answers a market order without any price; fills show up later; APIs fail)
        self.omit_price = False              # market-order answer carries no avgPrice / cumQuote (what the real demo does)
        self.trades_empty_calls = 0          # userTrades answers [] this many times before showing the fills
        self.trades_error = False            # userTrades answers HTTP 500
        self.trades_never = False            # userTrades never shows the fills
        self.trades_partial = None           # userTrades only shows this fraction of the quantity
        self.fill_ratio = None               # market ENTRY: the answer shows only this fraction filled ("PARTIALLY_FILLED") ...
        self.fill_final = "full"             # ... and the order then ends 'full' (answer was a stale snapshot) or 'partial'
        self.ghost = {}
        self.reject_exit = False             # market exits refused (emergency close failure)
        self.position_never_flat = False     # positionRisk keeps showing the old size
        self.reject_exit_count = 0           # the next N market exits are refused, then the exchange recovers
        self.exit_partial = None             # the next market EXIT fills only this fraction of its size (status EXPIRED)
        self.stale_reads_after_exit = 0      # after an exit, positionRisk shows the OLD size for this many reads (the demo is slow)
        self._stale, self._stale_n = {}, 0
        self.positions_error = False         # positionRisk answers HTTP 500
        # --- accounting: every fill and funding payment moves the wallet, like on Binance
        self.now_ms = None                   # exchange clock; None = answers carry no time (then the bot must use its own)
        self.wallet = 5000.0
        self.fee = 0.0004
        self.fee_asset = "USDT"
        self.by_id: dict = {}                # orderId -> order (also the order behind a fired stop)
        self.income: list = []               # funding rows
        self.rates: list = []                # public funding rates
        self.stop_order_working = False      # the order behind a fired stop is not final yet
        self.order_lookup_gone = False       # orders by id are no longer kept

    # ---- helpers
    def _stamp(self, key="time"):
        return {} if self.now_ms is None else {key: self.now_ms}

    def _trade(self, oid, px, qty, pnl):
        fee = round(qty * px * self.fee, 6)
        self.wallet += pnl - (fee if self.fee_asset == "USDT" else 0)
        self.trades[oid] = [dict(orderId=oid, price=str(px), qty=str(qty), commission=str(fee), commissionAsset=self.fee_asset, realizedPnl=str(round(pnl, 6)), **self._stamp())]

    def fund(self, sym, rate, mark, ms, netted=False):
        """One funding settlement: longs pay (rate > 0) what shorts receive. One row per side, or one netted row (Binance does not document which)."""
        amounts = [-rate * mark * q * (1 if ps == "LONG" else -1) for (s, ps), q in self.positions.items() if s == sym]
        for a in ([sum(amounts)] if netted and amounts else amounts):
            self.wallet += a
            self.income.append(dict(symbol=sym, incomeType="FUNDING_FEE", income=f"{a:.8f}", asset="USDT", time=ms, tranId=self._oid(), tradeId="", info=""))
        self.rates.append(dict(symbol=sym, fundingRate=str(rate), fundingTime=ms, markPrice=str(mark)))

    def _oid(self):
        self._id += 1
        return self._id

    def _directive(self, method, path):
        for i, (m, p, d) in enumerate(self.script):
            if m == method and p == path:
                self.script.pop(i)
                return d
        return None

    def trigger(self, cid, price=None, part=1.0, status="TRIGGERED"):
        """The exchange fires a stop-loss: a real order is made of it. part: the fraction of its size that fills before the order ends.
        It takes what it can get from the SHARED position, exactly like Binance: it does not know which strategy owns what."""
        a, oid = self.algos[cid], self._oid()
        side = (a["symbol"], a["positionSide"])
        px, qty = price or float(a["triggerPrice"]), round(min(float(a["quantity"]) * part, self.positions.get(side, 0)), 4)
        if qty > 0:
            self._reduce(*side, qty, px, oid)
        self.by_id[oid] = dict(orderId=oid, symbol=a["symbol"], status="FILLED" if part == 1.0 else "EXPIRED", executedQty=str(qty), avgPrice=str(px), **self._stamp("updateTime"))
        a.update(algoStatus=status, actualPrice=str(px), actualOrderId=str(oid))
        return oid

    def _reduce(self, sym, ps, qty, px, oid):
        d = 1 if ps == "LONG" else -1
        if self.position_never_flat:
            self.ghost[(sym, ps)] = self.positions.get((sym, ps), qty)
        pnl = d * (px - self.avg.get((sym, ps), px)) * qty
        self.positions[(sym, ps)] = round(self.positions.get((sym, ps), 0) - qty, 8)
        if self.positions[(sym, ps)] <= 1e-12:
            self.positions.pop((sym, ps))
        self._trade(oid, px, qty, pnl)

    def handler(self, req: httpx.Request) -> httpx.Response:
        assert req.url.host == "demo-fapi.binance.com"
        q = dict(req.url.params)
        sig = q.pop("signature", None)
        q.pop("timestamp", None), q.pop("recvWindow", None)
        method, path = req.method, req.url.path
        self.requests.append((method, path, q))
        if method in ("POST", "DELETE"):
            assert sig and req.headers["X-MBX-APIKEY"] == KEY
            assert od.validate_request(method, path, q)             # the exchange only ever sees validated requests
            if self.before:
                self.before(req)
        d = self._directive(method, path)
        if d == "timeout_unprocessed":
            raise httpx.ReadTimeout("t")
        if isinstance(d, tuple) and d[0] == "http":
            return httpx.Response(d[1], json=dict(code=d[2], msg="scripted"))
        resp = self._route(method, path, q)
        if d == "timeout_processed":
            raise httpx.ReadTimeout("t")
        if isinstance(d, tuple) and d[0] == "http_processed":       # Binance did it, and still answered with an error
            return httpx.Response(d[1], json=dict(code=d[2], msg="scripted"))
        return resp

    def _route(self, method, path, q):
        ok = lambda body: httpx.Response(200, json=body)           # noqa: E731
        err = lambda code, msg="x", status=400: httpx.Response(status, json=dict(code=code, msg=msg))   # noqa: E731
        if (method, path) == ("POST", ORDER):
            cid, sym, ps, qty = q["newClientOrderId"], q["symbol"], q["positionSide"], float(q["quantity"])
            if cid in self.orders:
                return err(-4116, "ClientOrderId is duplicated")
            opening = (q["side"], ps) in (("BUY", "LONG"), ("SELL", "SHORT"))
            if not opening and self.reject_exit:
                return err(-1013, "exit refused (scripted)")
            if not opening and self.reject_exit_count > 0:
                self.reject_exit_count -= 1
                return err(-1013, "exit refused (scripted)")
            px = self.price[sym] + (self.slip if q["side"] == "BUY" else -self.slip)
            full_qty = qty
            if opening and self.fill_ratio:
                qty = round(qty * self.fill_ratio, 4) if self.fill_final == "partial" else qty
            if opening and qty * px > self.available:
                return err(-2019, "Margin is insufficient")
            oid = self._oid()
            if opening:
                old = self.positions.get((sym, ps), 0)
                self.avg[(sym, ps)] = (self.avg.get((sym, ps), px) * old + px * qty) / (old + qty)
                self.positions[(sym, ps)] = round(old + qty, 8)
                self._trade(oid, px, qty, 0.0)
            else:
                if self.positions.get((sym, ps), 0) + 1e-12 < qty:
                    return err(-2022, "ReduceOnly Order is rejected")
                done = qty
                if self.exit_partial:
                    done, self.exit_partial = round(qty * self.exit_partial, 4), None
                if self.stale_reads_after_exit:
                    self._stale, self._stale_n = dict(self.positions), self.stale_reads_after_exit
                self._reduce(sym, ps, done, px, oid)
            final = dict(orderId=oid, clientOrderId=cid, status="FILLED" if qty == full_qty or self.fill_final == "full" else "EXPIRED",
                         avgPrice=str(px), executedQty=str(qty if self.fill_final == "partial" else q["quantity"]))
            if self.omit_price:
                final.pop("avgPrice")
            if not opening and done != qty:
                final.update(status="EXPIRED", executedQty=str(done))
            final.update(self._stamp("updateTime"))
            self.orders[cid] = self.by_id[oid] = final
            if opening and self.fill_ratio:                                      # the answer is a partial snapshot of the order
                snap = dict(final, status="PARTIALLY_FILLED", executedQty=str(round(float(q["quantity"]) * self.fill_ratio, 4)))
                if self.fill_final == "partial":
                    snap["executedQty"] = str(qty)
                return ok(snap)
            return ok(final)
        if (method, path) == ("GET", ORDER) and "orderId" in q:
            o = None if self.order_lookup_gone else self.by_id.get(int(q["orderId"]))
            return err(-2013, "Order does not exist.") if not o else ok(dict(o, status="NEW", executedQty="0") if self.stop_order_working else o)
        if (method, path) == ("GET", od.INCOME):
            return ok([r for r in self.income if int(q["startTime"]) <= r["time"] <= int(q["endTime"])][:int(q["limit"])])
        if (method, path) == ("GET", od.FUNDING_RATE):
            return ok([r for r in self.rates if r["symbol"] == q["symbol"] and int(q["startTime"]) <= r["fundingTime"] <= int(q["endTime"])])
        if (method, path) == ("GET", ORDER):
            o = self.orders.get(q["origClientOrderId"])
            return ok(o) if o else err(-2013, "Order does not exist.")
        if (method, path) == ("POST", ALGO):
            cid = q["clientAlgoId"]
            if q["type"] in self.reject_algo:
                return err(-2021, "Order would immediately trigger.")
            if cid in self.algos and self.algos[cid]["algoStatus"] == "NEW":
                return err(-4116, "duplicate")
            self.algos[cid] = dict(q, algoId=self._oid(), clientAlgoId=cid, algoStatus="NEW")
            return ok(self.algos[cid])
        if (method, path) == ("GET", ALGO):
            a = self.algos.get(q["clientAlgoId"])
            return ok(a) if a else err(-2013, "Order does not exist.")
        if (method, path) == ("DELETE", ALGO):
            a = self.algos.get(q["clientAlgoId"])
            if not a or a["algoStatus"] != "NEW":
                return err(-2011, "Unknown order sent.")
            a["algoStatus"] = "CANCELED"
            return ok(a)
        if (method, path) == ("GET", od.TRADES):
            if self.trades_error:
                return err(-1000, "internal error", 500)
            if self.trades_never:
                return ok([])
            if self.trades_empty_calls > 0:
                self.trades_empty_calls -= 1
                return ok([])
            rows = self.trades.get(int(q["orderId"]), [])
            if self.trades_partial:
                rows = [dict(r, qty=str(round(float(r["qty"]) * self.trades_partial, 4))) for r in rows]
            return ok(rows)
        if path == "/fapi/v2/account":
            return ok(dict(availableBalance=str(self.available), totalWalletBalance="5000", totalUnrealizedProfit="0"))
        if path == "/fapi/v3/positionRisk":
            if self.positions_error:
                return err(-1000, "internal error", 500)
            shown = dict(self.ghost, **self.positions) if self.position_never_flat else self.positions
            if self._stale_n > 0:
                self._stale_n -= 1
                shown = self._stale
            return ok([dict(symbol=s, positionSide=ps, positionAmt=str(v)) for (s, ps), v in shown.items()])
        if path == "/fapi/v1/openAlgoOrders":
            return ok([dict(clientAlgoId=c, symbol=a["symbol"], positionSide=a["positionSide"], algoId=a["algoId"], quantity=a["quantity"],
                            triggerPrice=a["triggerPrice"], algoStatus=a["algoStatus"]) for c, a in self.algos.items()
                       if a["algoStatus"] == "NEW"])
        if path == "/fapi/v1/openOrders":
            return ok([])
        if path == "/fapi/v1/time":
            return ok(dict(serverTime=1_800_000_000_000))
        raise AssertionError(f"unexpected request {method} {path}")

    # ---- views
    def posts(self, path=ORDER):
        return [r for r in self.requests if r[0] == "POST" and r[1] == path]

    def writes(self):
        out = []
        for m, p, q in self.requests:
            if m == "DELETE":
                out.append((m, p, self.algos[q["clientAlgoId"]]["type"]))
            elif m == "POST":
                out.append((m, p, q["type"] if p == ALGO else q["side"] if q["type"] == "MARKET" else q["type"]))
        return out

    def state(self):
        return dict(positions={k: v for k, v in self.positions.items() if v},
                    algo=[dict(clientAlgoId=c, symbol=a["symbol"], positionSide=a["positionSide"], quantity=a.get("quantity"),
                               triggerPrice=a.get("triggerPrice")) for c, a in self.algos.items() if a["algoStatus"] == "NEW"], open_orders=[])


# ====================================================================== rig
def arm(tmp_path, symbols=("BTCUSDT",), **kw):
    a = exm.ArmState(symbols=list(symbols), max_order_notional=kw.get("max_order", 1000.0), max_total_notional=kw.get("max_total", 5000.0),
                     baseline_equity=5000.0, capital_per_strategy=kw.get("capital", 555.56), armed_at=T0.isoformat())
    exm.write_arm(tmp_path / "state", a)
    inst._write_marker(tmp_path / "state", dict(instance="v2", created_at="t", first_start=dict(verified_empty_at="t", account=None)))
    return a


def rig(tmp_path, fx=None, armed=True, mode="demo", folder="state/exec", **kw):
    fx = fx or FakeExchange()
    state = tmp_path / "state"
    if armed:
        arm(tmp_path, **kw)
    g = SafetyGuard(state)
    ex = exm.DemoExecutor(tmp_path / folder, ExecConfig(), RULES,
                          lambda gate: od.OrderClient(settings(execution_mode=mode), gate, transport=httpx.MockTransport(fx.handler)),
                          state, g, sleep=lambda s: None)
    return ex, fx, g


def sig(w=1.0, atr=500.0, coin="BTC", sid=1, fresh=True, was=None, t=T0):
    return proven(sid, "Trend following", "1d", {coin: w}, {coin: atr}, t, None if was is None else {coin: was}, fresh=fresh)


def step(ex, now, s, price=45000.0, coin="BTC"):
    ex.step(now, [s], {coin: price}, {}, prices_ok=True)


def open_trade(tmp_path, **kw):
    ex, fx, g = rig(tmp_path, **kw)
    step(ex, T0, sig())
    return ex, fx, g


# ====================================================================== disabled by default, gates
def test_execution_is_disabled_by_default_and_without_demo_mode(tmp_path):
    assert settings().execution_mode == "off"
    for mode in ("off", "dryrun", "live", ""):
        with pytest.raises(od.ExecutionDisabled):
            od.OrderClient(settings(execution_mode=mode), lambda *a: None)
    with pytest.raises(dm.ModeRejected):
        od.OrderClient(settings(execution_mode="demo", binance_trading_mode="live"), lambda *a: None)
    with pytest.raises(dm.EndpointRejected):
        od.OrderClient(settings(execution_mode="demo", demo_futures_url="https://fapi.binance.com"), lambda *a: None)


def test_executor_is_not_built_unless_enabled_and_armed(tmp_path):
    s = settings(execution_mode="demo", state_dir=tmp_path / "state")
    assert exm.maybe_build_executor(s, RULES, None) is None                          # not armed
    arm(tmp_path)
    assert exm.maybe_build_executor(settings(execution_mode="off", state_dir=tmp_path / "state"), RULES, None) is None
    assert exm.maybe_build_executor(settings(execution_mode="dryrun", state_dir=tmp_path / "state"), RULES, None) is None
    assert exm.maybe_build_executor(settings(execution_mode="demo", state_dir=tmp_path / "state", _key="", _secret=""), RULES, None) is None
    assert exm.maybe_build_executor(s, RULES, None) is not None


def test_nothing_is_sent_when_not_armed_or_symbol_not_armed(tmp_path):
    ex, fx, g = rig(tmp_path / "a", armed=False)
    step(ex, T0, sig())
    assert fx.writes() == [] and not ex.legs
    ex, fx, g = rig(tmp_path / "b", symbols=("ETHUSDT",))                             # BTC not armed
    step(ex, T0, sig())
    assert fx.writes() == []
    assert any("not in armed symbols" in (r.get("reason") or "") for r in ex.journal.records)


def test_disarming_stops_new_orders_immediately(tmp_path):
    ex, fx, g = rig(tmp_path)
    exm.disarm(tmp_path / "state")
    step(ex, T0, sig())
    assert fx.writes() == []


def test_halt_blocks_entries_but_never_exits_protection_or_cancels(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    g.halt("test", "manual")
    n = len(fx.posts())
    step(ex, T0 + H, sig(sid=2))                                                      # another strategy: entry while halted
    assert len(fx.posts()) == n                                                       # no new entry
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))                                  # exit signal allowed after 4h
    assert not ex.legs and [w[2] for w in fx.writes()][-2:] == ["STOP_MARKET", "SELL"]


# ====================================================================== strict validation
EID, XID, SID, TID = "E-1-BTC-L-26122210-V2", "X-1-BTC-L-26122210-V2", "S-1-BTC-L-26122210-V2", "T-1-BTC-L-26122210-V2"
ENTRY = dict(symbol="BTCUSDT", side="BUY", positionSide="LONG", type="MARKET", quantity="0.0123", newOrderRespType="RESULT", newClientOrderId=EID)
EXIT = dict(ENTRY, side="SELL", newClientOrderId=XID)
STOP = dict(algoType="CONDITIONAL", symbol="BTCUSDT", side="SELL", positionSide="LONG", type="STOP_MARKET", quantity="0.0123",
            triggerPrice="44250.0", workingType="MARK_PRICE", clientAlgoId=SID)
TP = dict(STOP, type="TAKE_PROFIT_MARKET", triggerPrice="46500.0", clientAlgoId=TID)


@pytest.mark.parametrize("m,p,params,kind", [
    ("POST", ORDER, ENTRY, "entry"), ("POST", ORDER, dict(ENTRY, side="SELL", positionSide="SHORT", newClientOrderId="E-2-ADA-S-26122210-V2",
                                                        symbol="ADAUSDT"), "entry"),
    ("POST", ORDER, EXIT, "exit"), ("POST", ORDER, dict(EXIT, newClientOrderId="X3-1-BTC-L-26122210-V2"), "exit"),
    ("POST", ALGO, STOP, "stop"),
    ("DELETE", ALGO, dict(symbol="BTCUSDT", clientAlgoId=SID), "cancel"),
    ("GET", ORDER, dict(symbol="BTCUSDT", origClientOrderId=EID), "query"), ("GET", ALGO, dict(clientAlgoId=SID), "query"),
    ("GET", od.TRADES, dict(symbol="BTCUSDT", orderId=123), "query"), ("GET", ORDER, dict(symbol="BTCUSDT", orderId=123), "query"),
    ("GET", od.INCOME, dict(incomeType="FUNDING_FEE", startTime=1, endTime=2, limit=1000), "query"),
    ("GET", od.FUNDING_RATE, dict(symbol="BTCUSDT", startTime=1, endTime=2), "query"),
])
def test_approved_requests_pass_validation(m, p, params, kind):
    assert od.validate_request(m, p, params) == kind


@pytest.mark.parametrize("m,p,params", [
    ("POST", ORDER, dict(ENTRY, type="LIMIT")), ("POST", ORDER, dict(ENTRY, price="45000")), ("POST", ORDER, dict(ENTRY, reduceOnly="true")),
    ("POST", ORDER, dict(ENTRY, closePosition="true")), ("POST", ORDER, dict(ENTRY, symbol="BTCUSD")),
    ("POST", ORDER, dict(ENTRY, symbol="SHIBUSDT")), ("POST", ORDER, dict(ENTRY, positionSide="BOTH")),
    ("POST", ORDER, dict(ENTRY, newOrderRespType="FULL")), ("POST", ORDER, dict(ENTRY, quantity="0")),
    ("POST", ORDER, dict(ENTRY, quantity="-1")), ("POST", ORDER, dict(ENTRY, quantity="NaN")), ("POST", ORDER, dict(ENTRY, quantity="abc")),
    ("POST", ORDER, dict(ENTRY, newClientOrderId="my-order")), ("POST", ORDER, dict(ENTRY, newClientOrderId=XID)),      # entry with exit id
    ("POST", ORDER, dict(EXIT, newClientOrderId=EID)), ("POST", ORDER, dict(ENTRY, side="BUY", positionSide="SHORT")),    # BUY/SHORT = exit
    ("POST", ORDER, {k: v for k, v in ENTRY.items() if k != "newClientOrderId"}),
    ("POST", ALGO, dict(STOP, type="LIMIT")), ("POST", ALGO, dict(STOP, workingType="CONTRACT_PRICE")),
    ("POST", ALGO, dict(STOP, side="BUY")), ("POST", ALGO, dict(STOP, clientAlgoId=TID)),
    ("POST", ALGO, TP), ("POST", ALGO, dict(TP, clientAlgoId=SID)), ("GET", ALGO, dict(clientAlgoId=TID)),                # Version 2 has no take-profit
    ("GET", od.INCOME, dict(startTime=1, endTime=2, limit=1000)), ("GET", od.INCOME, dict(incomeType="TRANSFER", startTime=1, endTime=2, limit=1000)),
    ("POST", ALGO, dict(STOP, triggerPrice="0")), ("POST", ALGO, dict(STOP, closePosition="true")), ("POST", ALGO, dict(STOP, algoType="TWAP")),
    ("DELETE", ALGO, dict(symbol="BTCUSDT", clientAlgoId=EID)), ("DELETE", ALGO, dict(clientAlgoId=SID)),
    ("DELETE", ALGO, dict(symbol="BTCUSDT", clientAlgoId="not-ours")),
    ("DELETE", ORDER, dict(symbol="BTCUSDT", orderId=1)), ("DELETE", "/fapi/v1/allOpenOrders", dict(symbol="BTCUSDT")),
    ("POST", "/fapi/v1/leverage", dict(symbol="BTCUSDT", leverage=1)), ("POST", "/fapi/v1/positionSide/dual", dict(dualSidePosition="false")),
    ("POST", "/fapi/v1/marginType", dict(symbol="BTCUSDT", marginType="ISOLATED")), ("POST", "/fapi/v1/batchOrders", {}),
    ("POST", "/sapi/v1/asset/transfer", {}), ("POST", "/api/v3/order", ENTRY), ("PUT", ORDER, ENTRY), ("GET", "/fapi/v1/listenKey", {}),
    ("GET", ORDER, dict(symbol="BTCUSDT", origClientOrderId="hello")),
])
def test_everything_else_is_refused_before_any_request(m, p, params):
    with pytest.raises(dm.ReadOnlyViolation):
        od.validate_request(m, p, params)


def test_client_refuses_invalid_requests_without_sending(tmp_path):
    fx = FakeExchange()
    arm(tmp_path)
    c = od.OrderClient(settings(execution_mode="demo"), lambda k, p: None, transport=httpx.MockTransport(fx.handler))
    for bad in (dict(ENTRY, type="LIMIT"), dict(ENTRY, reduceOnly="true")):
        with pytest.raises(od.InvalidOrder):
            c.request("POST", ORDER, bad)
    with pytest.raises(od.InvalidOrder):
        c.request("POST", "/fapi/v1/leverage", dict(symbol="BTCUSDT", leverage=1))
    assert fx.requests == []


def test_gate_is_called_for_every_write_and_can_refuse(tmp_path):
    fx, seen = FakeExchange(), []

    def gate(kind, params):
        seen.append(kind)
        raise od.ExecutionDisabled("no")

    c = od.OrderClient(settings(execution_mode="demo"), gate, transport=httpx.MockTransport(fx.handler))
    for m, p, params in (("POST", ORDER, ENTRY), ("POST", ALGO, STOP), ("DELETE", ALGO, dict(symbol="BTCUSDT", clientAlgoId=SID))):
        with pytest.raises(od.ExecutionDisabled):
            c.request(m, p, params)
    assert seen == ["entry", "stop", "cancel"] and fx.requests == []


# ====================================================================== entry, stop-loss from the real fill
def test_entry_then_protection_from_the_real_fill_price(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    leg = ex.legs["1:BTC"]
    assert leg["state"] == "OPEN" and leg["entry_price"] == 45010.0 and leg["qty"] == "0.0123"          # slipped +10 on the buy
    assert Decimal(leg["sl_price"]) == Decimal("44260.0") and Decimal(leg["tp_price"]) == Decimal("46510")   # fill - 1.5 x ATR(500); take-profit fill + 3 x ATR
    assert ex.book.positions["1:BTC"]["tp"] == 46510.0 and leg["book_pos"]["tp"] == 46510.0
    assert leg["protect"] == dict(S="NEW")
    kinds = [(m, q.get("type")) for m, p, q in fx.requests if m == "POST"]
    assert kinds == [("POST", "MARKET"), ("POST", "STOP_MARKET")] and set(fx.algos) == {"S-1-BTC-L-26122210-V2"}
    for a in fx.algos.values():
        assert a["quantity"] == "0.0123" and a["positionSide"] == "LONG" and a["side"] == "SELL" and a["workingType"] == "MARK_PRICE"
    assert fx.positions == {("BTCUSDT", "LONG"): 0.0123}
    p = ex.book.positions["1:BTC"]
    assert p["entry_price"] == 45010.0 and p["sl"] == 44260.0 and p["notional"] == pytest.approx(553.62, abs=0.01)


def test_short_entry_mirrors(tmp_path):
    ex, fx, g = rig(tmp_path)
    step(ex, T0, sig(w=-1.0))
    leg = ex.legs["1:BTC"]
    assert leg["entry_price"] == 44990.0 and Decimal(leg["sl_price"]) == Decimal("45740.0")
    assert fx.algos["S-1-BTC-S-26122210-V2"]["side"] == "BUY" and fx.positions == {("BTCUSDT", "SHORT"): 0.0123}


def test_journal_is_written_before_the_order_is_sent(tmp_path):
    seen = []
    ex, fx, g = rig(tmp_path)
    fx.before = lambda req: seen.append({r["client_id"]: r["status"] for r in json.loads(ex.journal.path.read_text())["records"]})
    step(ex, T0, sig())
    assert seen[0]["E-1-BTC-L-26122210-V2"] == "SENT"            # on disk, already marked SENT, before the exchange saw it
    assert ex.journal.get("E-1-BTC-L-26122210-V2")["status"] == "FILLED"


@pytest.mark.parametrize("kw,fxset,why", [
    (dict(), dict(available=10.0), "insufficient margin"),
    (dict(max_order=100.0), {}, "per-order cap"),
    (dict(max_total=100.0), {}, "total exposure cap"),
    (dict(capital=10.0), {}, "minimum size"),
])
def test_blocked_entries_send_nothing_and_leave_no_position(tmp_path, kw, fxset, why):
    fx = FakeExchange()
    for k, v in fxset.items():
        setattr(fx, k, v)
    ex, fx, g = rig(tmp_path, fx=fx, **kw)
    step(ex, T0, sig())
    assert fx.posts() == [] and not ex.legs and not ex.book.positions
    assert why in ex.journal.records[0]["reason"] and ex.journal.records[0]["status"] == "BLOCKED"


def test_price_far_from_mark_is_blocked(tmp_path):
    ex, fx, g = rig(tmp_path)
    ex.marks = {"BTCUSDT": 40000.0}
    step(ex, T0, sig())
    assert fx.posts() == [] and "mark price" in ex.journal.records[0]["reason"]


def test_funding_carry_is_deferred(tmp_path):
    ex, fx, g = rig(tmp_path)
    ex.step(T0, [Signal(4, "Funding carry", "1d", T0, {"BTC": 1.0}, {}, fresh=True, carry=True)], {"BTC": 45000.0}, {}, True)
    assert fx.requests == [] and ex.journal.records[0]["status"] == "DEFERRED"


# ====================================================================== duplicate protection
def test_repeated_polls_and_restarts_never_send_a_second_entry(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    for i in range(1, 6):
        step(ex, T0 + pd.Timedelta(minutes=i), sig())
    ex2, _, _ = rig(tmp_path, fx=fx)                                                # restart: new objects, same files and exchange
    step(ex2, T0 + pd.Timedelta(minutes=10), sig())
    assert len(fx.posts()) == 1 and len(fx.posts(ALGO)) == 1 and fx.positions == {("BTCUSDT", "LONG"): 0.0123}


def test_exchange_duplicate_id_is_resolved_by_lookup_not_resent(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    # force the same entry id to be sent again: the exchange answers 'duplicated' -> we look it up instead of re-sending
    cid = "E-1-BTC-L-26122210-V2"
    out = ex._send(cid, "POST", ORDER, dict(ENTRY), ex._order_resolver("BTCUSDT", cid))
    assert out[0] == "ok" and out[1]["clientOrderId"] == cid and len(fx.orders) == 1 and fx.positions == {("BTCUSDT", "LONG"): 0.0123}


def test_response_lost_after_the_order_filled_is_resolved_without_resend(tmp_path):
    fx = FakeExchange()
    fx.script.append(("POST", ORDER, "timeout_processed"))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert len(fx.posts()) == 1 and ex.legs["1:BTC"]["state"] == "OPEN" and ex.legs["1:BTC"]["protect"] == dict(S="NEW")
    assert ex.journal.get("E-1-BTC-L-26122210-V2")["resolved_by_lookup"] is True and g.halted() is None


def test_order_that_never_reached_the_exchange_is_confirmed_absent_and_not_resent(tmp_path):
    fx = FakeExchange()
    fx.script.append(("POST", ORDER, "timeout_unprocessed"))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    step(ex, T0 + pd.Timedelta(minutes=1), sig())
    assert len(fx.posts()) == 1 and not fx.positions and not ex.legs and not ex.book.positions
    assert ex.journal.get("E-1-BTC-L-26122210-V2")["status"] == "NOT_PLACED"


def test_unresolvable_outcome_halts_and_never_resends(tmp_path):
    fx = FakeExchange()
    fx.script += [("POST", ORDER, "timeout_processed"), ("GET", ORDER, "timeout_unprocessed"), ("GET", ORDER, "timeout_unprocessed"),
                  ("GET", ORDER, "timeout_unprocessed")]
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert len(fx.posts()) == 1 and g.halted()["source"] == "unknown-order" and ex.legs["1:BTC"]["state"] == "UNKNOWN"
    step(ex, T0 + pd.Timedelta(minutes=1), sig())
    assert len(fx.posts()) == 1


def test_rejected_entry_is_not_retried_in_the_same_hour(tmp_path):
    fx = FakeExchange()
    fx.script.append(("POST", ORDER, ("http", 400, -1111)))
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    step(ex, T0 + pd.Timedelta(minutes=5), sig())
    assert len(fx.posts()) == 1 and not ex.legs and ex.journal.get("E-1-BTC-L-26122210-V2")["status"] == "REJECTED"


def test_repeated_order_errors_halt(tmp_path):
    fx = FakeExchange()
    fx.script += [("POST", ORDER, ("http", 400, -1111))] * 3
    ex, fx, g = rig(tmp_path, fx=fx)
    for i, sid in enumerate((1, 2, 3)):
        step(ex, T0 + i * H, sig(sid=sid))
    assert g.halted() and g.halted()["source"] == "order-errors"


# ====================================================================== stop-loss handling
def test_failed_stop_loss_closes_the_position_at_once_and_halts(tmp_path):
    fx = FakeExchange()
    fx.reject_algo = {"STOP_MARKET"}
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert not fx.positions and "1:BTC" not in ex.legs and "1:BTC" not in ex.book.positions
    assert g.halted()["source"] == "protection" and ex.trades[-1]["reason"] == "protection_failed"
    assert [w[2] for w in fx.writes()][-1] == "SELL"                                   # the exit market order


def test_a_gain_below_the_take_profit_closes_nothing_and_the_take_profit_closes_at_the_market(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    n = len(fx.writes())
    step(ex, T0 + pd.Timedelta(minutes=5), sig(), price=46400.0)                       # the take-profit is 46,510: no order of any kind
    assert len(fx.writes()) == n and ex.legs["1:BTC"]["state"] == "OPEN" and fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] == "NEW"
    assert not [w for w in fx.writes() if "TAKE_PROFIT" in str(w)]                     # it is a price the bot watches, never an exchange order
    step(ex, T0 + pd.Timedelta(minutes=6), sig(), price=46600.0)
    assert [w[2] for w in fx.writes()[n:]] == ["STOP_MARKET", "SELL"] and fx.writes()[n][0] == "DELETE"     # the stop is removed, then sold
    assert ex.trades[-1]["reason"] == "tp" and "1:BTC" not in ex.book.positions


def test_a_stop_that_goes_missing_later_is_still_repaired_on_recovery(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] = "CANCELED"                           # e.g. cancelled by hand on the exchange
    ex.legs["1:BTC"]["protect"]["S"] = "MISSING"
    rec = ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(minutes=2))
    assert any(f.kind == "missing_protection" for f in rec.findings)
    assert ex.legs["1:BTC"]["protect"] == dict(S="NEW") and fx.algos["S1-1-BTC-L-26122210-V2"]["algoStatus"] == "NEW"        # a fresh id


# ====================================================================== 4-24h exits
def test_signal_exit_blocked_before_4h_then_cancel_and_close_at_4h(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    n = len(fx.writes())
    step(ex, T0 + pd.Timedelta(hours=3, minutes=59), sig(w=0.0))
    assert len(fx.writes()) == n and "1:BTC" in ex.legs
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    assert fx.writes()[n:] == [("DELETE", ALGO, "STOP_MARKET"), ("POST", ORDER, "SELL")]
    assert not fx.positions and "1:BTC" not in ex.legs and all(a["algoStatus"] == "CANCELED" for a in fx.algos.values())
    t = ex.trades[-1]
    assert t["reason"] == "signal" and t["closed_by"] == "bot market order" and t["pnl_source"] == "fills" and t["hold_hours"] == pytest.approx(4.0)


def test_forced_close_at_24h_without_any_signal(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + pd.Timedelta(hours=23, minutes=50), sig())
    assert "1:BTC" in ex.legs
    step(ex, T0 + pd.Timedelta(hours=24), sig())
    assert not fx.positions and ex.trades[-1]["reason"] == "time"


def test_actual_pnl_uses_real_fills_and_fees(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.price["BTCUSDT"] = 46000.0                                                      # +1000; exit sells 10 below
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0), price=46000.0)
    t = ex.trades[-1]
    assert t["gross_pnl"] == pytest.approx((45990.0 - 45010.0) * 0.0123, abs=0.01)
    fees = 0.0123 * 45010 * 0.0004 + 0.0123 * 45990 * 0.0004
    assert t["fees"] == pytest.approx(fees, abs=0.01) and t["net_pnl"] == pytest.approx(t["gross_pnl"] - t["fees"], abs=0.01)
    assert t["entry_slippage_usd"] == pytest.approx(0.0123 * 10, abs=0.01) and t["assumed_cost"] > 0


def test_exchange_side_stop_loss_is_detected_and_recorded_without_a_second_order(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.now_ms = int((T0 + pd.Timedelta(minutes=20)).timestamp() * 1000)
    fx.trigger("S-1-BTC-L-26122210-V2")                                                   # the exchange fires the stop
    n = len(fx.posts())
    step(ex, T0 + pd.Timedelta(minutes=30), sig(), price=44000.0)                       # book sees the price through the stop
    assert len(fx.posts()) == n and not fx.positions                                    # no extra market order
    t = ex.trades[-1]
    assert t["reason"] == "sl" and t["closed_by"] == "exchange order" and t["exit_price"] == 44260.0
    assert t["hold_hours"] == pytest.approx(0.33) and pd.Timestamp(t["time"]) == T0 + pd.Timedelta(minutes=20)          # Binance's time, not ours
    assert t["net_pnl"] < 0


def test_bot_backstop_closes_when_book_sees_the_stop_but_exchange_has_not_fired(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + pd.Timedelta(minutes=2), sig(), price=44000.0)                        # SL 44,260 crossed, exchange algo still NEW
    assert not fx.positions and ex.trades[-1]["reason"] == "sl" and ex.trades[-1]["closed_by"] == "bot market order"
    assert all(a["algoStatus"] == "CANCELED" for a in fx.algos.values())


def test_exit_that_fails_is_retried_every_cycle_and_halts_after_three(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.script += [("POST", ORDER, ("http", 400, -2022))] * 3
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    assert "1:BTC" in ex.legs and ex.legs["1:BTC"]["state"] == "CLOSING"
    step(ex, T0 + pd.Timedelta(hours=4, minutes=1), sig(w=0.0))
    step(ex, T0 + pd.Timedelta(hours=4, minutes=2), sig(w=0.0))
    assert g.halted() and g.halted()["source"] in ("order-errors", "exit-failed")      # three failures in a row halt entries
    step(ex, T0 + pd.Timedelta(hours=4, minutes=3), sig(w=0.0))                         # exchange healthy: the exit finally goes through
    assert not fx.positions and "1:BTC" not in ex.legs
    ids = [q["newClientOrderId"] for m, p, q in fx.requests if m == "POST" and p == ORDER][1:]
    assert len(set(ids)) == len(ids) and ids[0].startswith("X-") and ids[1].startswith("X2-")        # every retry has its own id


# ====================================================================== restart recovery
def test_restart_keeps_the_hold_timer_and_still_exits_at_4h(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T0 + pd.Timedelta(hours=1))
    rec = ex2.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert rec.ok and g2.halted() is None and "1:BTC" in ex2.book.positions
    step(ex2, T0 + pd.Timedelta(hours=3, minutes=59), sig(w=0.0))
    assert fx.positions
    step(ex2, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    assert not fx.positions and ex2.trades[-1]["reason"] == "signal"


def test_stop_loss_fired_while_the_app_was_down_is_found_on_restart(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.trigger("S-1-BTC-L-26122210-V2")
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T0 + pd.Timedelta(hours=2))
    rec = ex2.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=2))
    assert "1:BTC" not in ex2.legs and "1:BTC" not in ex2.book.positions and g2.halted() is None
    assert ex2.trades[-1]["reason"] == "sl" and ex2.trades[-1]["closed_by"].startswith("exchange order")


def test_missing_protective_order_is_recreated_after_restart(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.algos["S-1-BTC-L-26122210-V2"]["algoStatus"] = "CANCELED"                          # someone cancelled it
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert fx.algos["S1-1-BTC-L-26122210-V2"]["algoStatus"] == "NEW" and g2.halted() is None


def test_position_we_did_not_open_halts_and_is_left_alone(tmp_path):
    ex, fx, g = rig(tmp_path)
    fx.positions[("ETHUSDT", "LONG")] = 2.0
    ex.reconcile_and_repair(fx.state(), T0)
    assert g.halted()["source"] == "reconcile" and fx.writes() == [] and fx.positions[("ETHUSDT", "LONG")] == 2.0


def test_quantity_mismatch_halts_and_sends_nothing(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    n = len(fx.writes())
    fx.positions[("BTCUSDT", "LONG")] = 0.05
    ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert g.halted()["source"] == "reconcile" and len(fx.writes()) == n


def test_position_vanished_without_a_fired_protection_halts(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.positions[("BTCUSDT", "LONG")] = 0.0                                            # closed by hand, protections still NEW
    ex.reconcile_and_repair(fx.state(), T0 + pd.Timedelta(hours=1))
    assert g.halted() and ex.legs["1:BTC"]["state"] == "UNEXPLAINED"


def test_crash_after_journal_but_before_send_is_settled_on_restart(tmp_path):
    ex, fx, g = rig(tmp_path)
    cid = "E-1-BTC-L-26122210-V2"
    ex.journal.add(dict(client_id=cid, kind="entry", status="PLANNED", request=dict(ENTRY), position_key="1:BTC", strategy="x", sid=1,
                        coin="BTC", time=T0.isoformat()))
    ex.legs["1:BTC"] = dict(key="1:BTC", sid=1, name="Trend following", coin="BTC", symbol="BTCUSDT", dir=1, ids=exm.client_ids(
        "1:BTC:1:2026-12-22T10:00:00+00:00"), state="PLANNED", pside="LONG", close_side="SELL", ref_price=45000.0, sl_dist=750.0,
        entry_time=T0.isoformat(), protect=dict(S="NONE"), exit_attempts=0, book_pos={})
    ex._save()
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T0)                                                   # nothing on the exchange: confirmed absent
    assert "1:BTC" not in ex2.legs and ex2.journal.get(cid)["status"] == "NOT_PLACED" and fx.posts() == []


def test_crash_after_send_before_bookkeeping_adopts_the_filled_order_and_protects_it(tmp_path):
    ex, fx, g = rig(tmp_path)
    cid = "E-1-BTC-L-26122210-V2"
    ex.journal.add(dict(client_id=cid, kind="entry", status="SENT", request=dict(ENTRY), position_key="1:BTC", strategy="x", sid=1,
                        coin="BTC", time=T0.isoformat()))
    ex.legs["1:BTC"] = dict(key="1:BTC", sid=1, name="Trend following", coin="BTC", symbol="BTCUSDT", dir=1, ids=exm.client_ids(
        "1:BTC:1:2026-12-22T10:00:00+00:00"), state="PLANNED", pside="LONG", close_side="SELL", ref_price=45000.0, sl_dist=750.0,
        entry_time=T0.isoformat(), protect=dict(S="NONE"), exit_attempts=0, book_pos={})
    ex._save()
    fx.orders[cid] = dict(orderId=5, clientOrderId=cid, status="FILLED", avgPrice="45010", executedQty="0.0123")   # it DID fill
    fx.positions[("BTCUSDT", "LONG")] = 0.0123
    ex2, _, g2 = rig(tmp_path, fx=fx)
    ex2.resolve_unfinished_orders(T0)
    leg = ex2.legs["1:BTC"]
    assert leg["state"] == "OPEN" and leg["entry_price"] == 45010.0 and leg["protect"] == dict(S="NEW")
    assert len(fx.posts()) == 0                                                         # the entry was NOT re-sent
    assert len(fx.posts(ALGO)) == 1


def test_book_position_without_an_order_record_is_dropped_as_phantom(tmp_path):
    ex, fx, g = rig(tmp_path)
    ex.book.positions["3:ETH"] = dict(key="3:ETH", carry=False, sid=3)
    ex.reconcile_and_repair(fx.state(), T0)
    assert "3:ETH" not in ex.book.positions


def test_damaged_execution_state_is_set_aside_and_halts(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    ex.legs_path.write_text("{ broken")
    ex2, _, g2 = rig(tmp_path, fx=fx)
    assert ex2.legs == {} and ex.legs_path.with_suffix(".damaged").exists() and g2.halted()["source"] == "system"


# ====================================================================== secrets, separation, first test trade
def test_no_secret_in_any_execution_record(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("V2_BINANCE_DEMO_API_KEY", KEY)
    monkeypatch.setenv("V2_BINANCE_DEMO_API_SECRET", SECRET)
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    for f in (tmp_path / "state" / "exec").glob("*.json"):
        assert KEY not in f.read_text() and SECRET not in f.read_text()
    assert KEY not in caplog.text and SECRET not in caplog.text


def test_execution_records_are_separate_from_paper_and_dry_run(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    names = sorted(p.name for p in (tmp_path / "state" / "exec").glob("*"))
    assert names == ["exec_book.json", "exec_journal.json", "exec_legs.json", "trades.db"] and not (tmp_path / "live_state.json").exists()


def test_first_test_trade_full_lifecycle_uses_one_minimum_size_btc_position(tmp_path):
    from src.live import first_trade
    ex, fx, g = rig(tmp_path, max_order=200.0)
    fx.slip = 0.0
    out = first_trade.run(ex, 45000.0, T0, hold_seconds=0, sleep=lambda s: None, say=lambda *a: None)
    assert out["opened"] and out["closed"] and out["stop_visible_on_exchange"] and not fx.positions
    q = float(fx.posts()[0][2]["quantity"])
    assert q * 45000 >= 50 and q * 45000 <= 200 and out["plan"]["notional"] == pytest.approx(q * 45000, abs=0.01)
    assert [w[2] for w in fx.writes()] == ["BUY", "STOP_MARKET", "STOP_MARKET", "SELL"]
    assert out["trade"]["pnl_source"] == "fills" and ex.trades[-1]["strategy"] == "First test trade"
    with pytest.raises(RuntimeError):                                                    # cap protects the test trade too
        first_trade.plan(rig(tmp_path / "x", max_order=20.0)[0], 45000.0)


def test_first_test_trade_script_defaults_to_plan_only():
    from pathlib import Path
    src = (Path(od.__file__).resolve().parents[2] / "scripts" / "first_test_trade.py").read_text()
    assert "--yes-place-demo-order" in src and "Plan only. Nothing was sent" in src


def test_run_live_never_builds_an_executor_by_default():
    from pathlib import Path
    src = (Path(od.__file__).resolve().parents[2] / "scripts" / "run_live.py").read_text()
    assert "maybe_build_executor" in src and 'if s.execution_mode == "demo":' in src and "--once is not allowed while demo execution is on" in src


def test_snapshot_shows_real_demo_positions_and_pnl(tmp_path):
    from src.live.monitor import Monitor
    from tests.test_live_demo import _NoFeed
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0), price=46000.0)                      # one closed trade
    ex.legs.clear()
    step(ex, T0 + pd.Timedelta(hours=5, minutes=30), sig(sid=2), price=45000.0)           # + one open leg (other strategy, new hour)
    acct = dm.DemoAccount(settings(), transport=httpx.MockTransport(lambda r: httpx.Response(200, json=[] if "fapi" in r.url.host else {
        "balances": []})), read_exchange=False)
    acct._state = dict(acct._blank("connected", "ok"), futures=dict(ok=True, balances=[dict(asset="USDT", wallet=5010.0, available=4400.0,
                       unrealized=-3.0)]), demo_verified=True, checked_at=1.0)
    m = Monitor(settings(state_dir=tmp_path / "state"), feed=_NoFeed(), demo=acct, executor=ex, safety=g)
    snap = m.build_snapshot()
    a = snap["account"]
    assert a["source"] == "demo" and a["balance"] == 5007.0 and a["start_balance"] == 5000.0 and a["pnl_total"] == 7.0
    assert a["pnl_realized"] == pytest.approx(ex.trades[-1]["net_pnl"], abs=0.01) and a["pnl_unrealized"] == -3.0
    assert snap["recent_trades"][0]["pnl_usd"] == ex.trades[-1]["net_pnl"] and snap["recent_trades"][0]["coin"] == "BTC"
    assert snap["execution"]["mode"] == "demo" and snap["execution"]["trades"] == 1
    assert json.dumps(snap, default=str).count(KEY) == 0


def test_available_margin_is_the_usdt_row_not_other_assets():
    import types
    from src.live.executor import DemoExecutor
    acct = dict(availableBalance="20000.0", assets=[dict(asset="BTC", availableBalance="0.02"), dict(asset="USDC", availableBalance="10000"),
                                                     dict(asset="USDT", availableBalance="9999.6")])
    stub = types.SimpleNamespace(client=types.SimpleNamespace(_signed=lambda v, p, params=None: acct))
    assert DemoExecutor.available_margin(stub) == 9999.6
    acct.pop("assets")                                        # no per-asset rows: fall back to the account-level figure
    assert DemoExecutor.available_margin(stub) == 20000.0


def test_first_trade_holds_minutes_capped_at_ten_and_always_cleans_up(tmp_path):
    from src.live import first_trade as ft
    assert ft.DEFAULT_HOLD_SECONDS == 300 and ft.MAX_HOLD_SECONDS == 600
    ex, fx, g = rig(tmp_path / "a", max_order=200.0)
    fx.slip = 0.0
    slept = []
    out = ft.run(ex, 45000.0, T0, hold_seconds=99999, sleep=slept.append, say=lambda *a: None)     # absurd request is capped
    assert sum(slept) == 600 and out["closed"] and not fx.positions
    ex2, fx2, _ = rig(tmp_path / "b", max_order=200.0)
    fx2.slip = 0.0
    out2 = ft.run(ex2, 45000.0, T0, sleep=lambda s: None, say=lambda *a: None)                       # default hold: 5 minutes
    assert out2["closed"] and [w[2] for w in fx2.writes()][-1] == "SELL"


def test_first_trade_closes_and_cancels_protection_even_if_interrupted_while_waiting(tmp_path):
    from src.live import first_trade as ft
    ex, fx, g = rig(tmp_path, max_order=200.0)
    fx.slip = 0.0
    def boom(s):
        raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        ft.run(ex, 45000.0, T0, hold_seconds=300, sleep=boom, say=lambda *a: None)
    assert not fx.positions and "0:BTC" not in ex.legs
    assert [w[2] for w in fx.writes()][-2:] == ["STOP_MARKET", "SELL"]        # the stop is cancelled, then the exit


def test_first_trade_script_has_bounded_hold_option_and_touches_no_strategy_code():
    from pathlib import Path
    root = Path(od.__file__).resolve().parents[2]
    src = (root / "scripts" / "first_test_trade.py").read_text()
    assert "--hold-minutes" in src and "MAX_HOLD_SECONDS" in src
    ft = (root / "src" / "live" / "first_trade.py").read_text()
    imports = [l for l in ft.splitlines() if l.startswith(("import ", "from "))]
    assert imports and not any("book" in l or "strateg" in l for l in imports)         # no Book / strategy imports at all


def test_first_trade_confirms_the_position_and_its_stop_before_the_hold(tmp_path):
    from src.live import first_trade as ft
    ex, fx, g = rig(tmp_path, max_order=200.0)
    fx.slip = 0.0
    order, slept = [], []
    out = ft.run(ex, 45000.0, T0, hold_seconds=60, sleep=lambda s: slept.append(s), say=lambda *a: order.append(a))
    v = out["verify"]
    assert v["ok"] and v["sl_active"] and v["position_qty"] == pytest.approx(float(out["plan"]["qty"]))
    assert v["sl"]["status"] and "tp" not in v and not out.get("aborted") and sum(slept) == 60
    assert any("CONFIRMED" in str(a) for a in order)


def test_first_trade_unconfirmed_protection_means_no_hold_emergency_close_and_halt(tmp_path):
    from src.live import first_trade as ft
    ex, fx, g = rig(tmp_path, max_order=200.0)
    fx.slip = 0.0
    real = ex._algo_state
    ex._algo_state = lambda leg: ("absent", {}) if leg["state"] == "OPEN" else real(leg)
    slept = []
    out = ft.run(ex, 45000.0, T0, hold_seconds=300, sleep=slept.append, say=lambda *a: None)
    assert out["aborted"] and out["closed"] and not fx.positions and "verify" not in out        # stopped inside the entry, before any hold
    assert sum(slept) == 0 or max(slept) <= 1.5                                  # only short confirmation retries, never the hold
    assert g.halted()["source"] == "protection" and "not confirmed" in g.halted()["reason"]


def test_first_trade_unconfirmed_position_means_no_hold_emergency_close_and_halt(tmp_path):
    from src.live import first_trade as ft
    ex, fx, g = rig(tmp_path, max_order=200.0)
    fx.slip = 0.0
    real = ex.client._signed
    ex.client._signed = lambda venue, path, params=None: [] if path == "/fapi/v3/positionRisk" else real(venue, path, params)
    out = ft.run(ex, 45000.0, T0, hold_seconds=300, sleep=lambda s: None, say=lambda *a: None)
    assert out["aborted"] and g.halted()["source"] == "protection"


# ====================================================================== fill prices from userTrades, failure-safe entry sequence
def _statuses(ex):
    return [r["status"] for r in ex.journal.records if r["kind"] == "emergency_close"]


def test_entry_without_any_price_in_the_answer_uses_binance_fills_for_the_stop_and_the_fee(tmp_path):
    """The real demo answers a market order with NO avgPrice/cumQuote (this is what broke the first test trade)."""
    fx = FakeExchange()
    fx.omit_price = True
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    leg = ex.legs["1:BTC"]
    assert leg["entry_price"] == 45010.0 and leg["entry_fee"] == pytest.approx(float(leg["qty"]) * 45010.0 * 0.0004, rel=1e-3)
    assert float(leg["sl_price"]) == pytest.approx(45010.0 - 750.0, abs=0.1)
    assert leg["protect"] == dict(S="NEW") and g.halted() is None
    assert next(r for r in ex.journal.records if r["kind"] == "entry")["fill"]["price_source"] == "userTrades"


@pytest.mark.parametrize("bad", ["0", "0.00000000", "-5", "nan", "inf", "abc", "1.0", "99999999"])
def test_zero_negative_nan_or_absurd_prices_in_the_answer_are_never_accepted(tmp_path, bad):
    fx = FakeExchange()
    ex, fx, g = rig(tmp_path, fx=fx)
    orig = fx._route

    def route(method, path, q, orig=orig):
        r = orig(method, path, q)
        if (method, path) == ("POST", ORDER) and q["side"] == "BUY":
            body = json.loads(r.content)
            body["avgPrice"] = bad
            return httpx.Response(200, json=body)
        return r

    fx._route = route
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["entry_price"] == 45010.0                          # the real price came from the fills instead
    assert float(ex.legs["1:BTC"]["sl_price"]) > 0 and next(r for r in ex.journal.records if r["kind"] == "entry")["fill"]["price_source"] == "userTrades"


def test_fills_that_show_up_late_are_waited_for(tmp_path):
    fx = FakeExchange()
    fx.omit_price, fx.trades_empty_calls = True, 2
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert ex.legs["1:BTC"]["entry_price"] == 45010.0 and g.halted() is None


@pytest.mark.parametrize("why", ["never", "error"])
def test_entry_with_no_price_anywhere_is_closed_at_once_verified_flat_and_halted(tmp_path, why):
    fx = FakeExchange()
    fx.omit_price = True
    fx.trades_never, fx.trades_error = (why == "never"), (why == "error")
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert not fx.positions and "1:BTC" not in ex.legs and "1:BTC" not in ex.book.positions
    assert g.halted()["source"] == "protection" and "fill price" in g.halted()["reason"]
    assert _statuses(ex) == ["FLAT"] and [w for w in fx.writes() if w[1] == ALGO] == []     # no stop was ever sent with a made-up price
    t = ex.trades[-1]
    assert t["reason"] == "protection_failed" and t["pnl_source"] == "unavailable"
    assert t["entry_price"] is None and t["exit_price"] is None and t["net_pnl"] is None   # never a fake 0: empty when it is unknown
    assert t["entry_order_id"] and t["exit_order_id"]                                       # but the order ids are kept for look-up


def test_no_price_recorded_as_zero_when_nothing_can_be_read_on_the_exit(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    fx.trades_never = True                                                      # fills unreadable on the way out
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    t = ex.trades[-1]
    assert t["pnl_source"] == "estimated" and t["entry_price"] == 45010.0 and t["exit_price"] and t["exit_price"] > 0
    assert t["fees"] > 0 and t["net_pnl"] is not None


def test_exit_without_price_in_the_answer_takes_price_fee_and_pnl_from_the_fills(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    orig = fx._route

    def route(method, path, q, orig=orig):
        r = orig(method, path, q)
        if (method, path) == ("POST", ORDER) and q["side"] == "SELL":
            body = json.loads(r.content)
            body.pop("avgPrice", None)
            return httpx.Response(200, json=body)
        return r

    fx._route = route
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    t = ex.trades[-1]
    assert t["pnl_source"] == "fills" and t["exit_price"] == pytest.approx(44990.0) and t["entry_price"] == pytest.approx(45010.0)
    q = float(t["qty"])
    assert t["gross_pnl"] == pytest.approx(round(q * (44990.0 - 45010.0), 4), abs=1e-3)
    assert t["fees"] == pytest.approx(round(q * 45010.0 * 0.0004 + q * 44990.0 * 0.0004, 4), abs=1e-3)
    assert t["net_pnl"] == pytest.approx(t["gross_pnl"] - t["fees"], abs=1e-3)


def test_exit_with_nothing_readable_records_empty_figures_never_zero(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    leg = ex.legs["1:BTC"]
    leg.update(entry_price=0.0, entry_fills=None)                               # (as after the first incident)
    orig = fx._route

    def route(method, path, q, orig=orig):
        r = orig(method, path, q)
        if (method, path) == ("POST", ORDER) and q["side"] == "SELL":
            body = json.loads(r.content)
            body.pop("avgPrice", None)
            return httpx.Response(200, json=body)
        return r

    fx._route, fx.trades_never = route, True
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    t = ex.trades[-1]
    assert t["pnl_source"] == "unavailable" and t["entry_price"] is None and t["exit_price"] is None
    assert t["gross_pnl"] is None and t["fees"] is None and t["net_pnl"] is None
    assert not fx.positions and "1:BTC" not in ex.legs


def test_partial_fill_snapshot_that_completes_uses_the_final_quantity_for_the_stop(tmp_path):
    fx = FakeExchange()
    fx.omit_price, fx.fill_ratio, fx.fill_final = True, 0.6, "full"
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    leg = ex.legs["1:BTC"]
    pos = fx.positions[("BTCUSDT", "LONG")]
    assert float(leg["qty"]) == pytest.approx(pos) and leg["protect"] == dict(S="NEW")
    assert all(float(a["quantity"]) == pytest.approx(pos) for a in fx.algos.values()) and g.halted() is None


def test_partial_fill_that_stays_partial_protects_exactly_what_was_filled(tmp_path):
    fx = FakeExchange()
    fx.omit_price, fx.fill_ratio, fx.fill_final = True, 0.6, "partial"
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    leg = ex.legs["1:BTC"]
    pos = fx.positions[("BTCUSDT", "LONG")]
    assert pos < float(fx.posts()[0][2]["quantity"]) and float(leg["qty"]) == pytest.approx(pos)
    assert all(float(a["quantity"]) == pytest.approx(pos) for a in fx.algos.values()) and g.halted() is None
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))                              # and the exit closes exactly that size
    assert not fx.positions and ex.trades[-1]["qty"] == leg["qty"]


def test_partial_fills_visible_in_userTrades_only_in_part_still_close_correctly(tmp_path):
    fx = FakeExchange()
    fx.trades_partial = 0.5
    ex, fx, g = open_trade(tmp_path, fx=fx)
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    assert not fx.positions and ex.trades[-1]["pnl_source"] == "fills (incomplete)"   # labelled, not passed off as complete


@pytest.mark.parametrize("omit", [False, True])
def test_stop_loss_placement_failure_emergency_close_verified_flat_and_halted(tmp_path, omit):
    fx = FakeExchange()
    fx.omit_price, fx.reject_algo = omit, {"STOP_MARKET"}
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert not fx.positions and "1:BTC" not in ex.legs and g.halted()["source"] == "protection"
    assert _statuses(ex) == ["FLAT"] and ex.trades[-1]["reason"] == "protection_failed" and ex.trades[-1]["pnl_source"] == "fills"
    assert not any(a["algoStatus"] == "NEW" for a in fx.algos.values())


def test_protective_order_that_is_placed_but_never_shows_active_is_not_trusted(tmp_path):
    ex, fx, g = rig(tmp_path)
    orig = fx._route

    def route(method, path, q, orig=orig):
        if (method, path) == ("GET", ALGO) and q["clientAlgoId"].startswith("S-"):
            return httpx.Response(400, json=dict(code=-2013, msg="Order does not exist."))
        return orig(method, path, q)

    fx._route = route
    step(ex, T0, sig())
    assert not fx.positions and g.halted()["source"] == "protection" and "not confirmed active" in g.halted()["reason"]


def test_any_unexpected_exception_after_the_entry_triggers_the_emergency_close(tmp_path, monkeypatch):
    ex, fx, g = rig(tmp_path)
    monkeypatch.setattr(ex, "_apply_to_book", lambda p, leg: 1 / 0)
    step(ex, T0, sig())
    assert not fx.positions and "1:BTC" not in ex.legs and g.halted()["source"] == "protection" and "ZeroDivisionError" in g.halted()["reason"]
    assert _statuses(ex) == ["FLAT"]


def test_a_stop_distance_larger_than_the_price_is_caught_before_anything_is_sent(tmp_path):
    ex, fx, g = rig(tmp_path)
    step(ex, T0, sig(atr=40000.0))                                              # 1.5 x ATR = 60,000 > price: the stop would be negative
    assert not fx.positions and "1:BTC" not in ex.legs and g.halted()["source"] == "protection"
    assert "could not be computed" in g.halted()["reason"] and fx.posts(ALGO) == [] and _statuses(ex) == ["FLAT"]


def test_a_protective_request_refused_by_our_own_validation_is_a_clean_rejection_not_a_crash(tmp_path):
    """Regression of the first incident (InvalidOrder escaped _send and crashed the script with the position open)."""
    ex, fx, g = open_trade(tmp_path)
    leg = ex.legs["1:BTC"]
    leg["sl_price"] = "-672.4"
    leg["ids"]["S"] = "S-9-BTC-L-26122210-V2"
    assert ex._protect(leg) is False                                        # no exception
    rec = ex.journal.get("S-9-BTC-L-26122210-V2")
    assert rec["status"] == "REJECTED" and "not sent" in rec["error"] and "S-9-BTC-L-26122210-V2" not in fx.algos


def test_emergency_close_that_fails_leaves_the_leg_closing_halted_not_flat_and_keeps_retrying(tmp_path):
    fx = FakeExchange()
    fx.reject_algo, fx.reject_exit = {"STOP_MARKET"}, True
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert fx.positions and ex.legs["1:BTC"]["state"] == "CLOSING"               # still open on the exchange, and we know it
    assert g.halted()["source"] == "protection" and _statuses(ex) == ["NOT_FLAT"]
    assert ex.journal.get("V-E-1-BTC-L-26122210-V2")["why"]
    fx.reject_exit = False                                                       # exchange recovers: the pending exit is retried
    ex.retry_pending(T0 + pd.Timedelta(minutes=1))
    assert not fx.positions and "1:BTC" not in ex.legs and ex.trades[-1]["reason"] == "protection_failed"


def test_position_that_never_shows_flat_is_reported_not_flat_and_stays_halted(tmp_path):
    fx = FakeExchange()
    fx.reject_algo, fx.position_never_flat = {"STOP_MARKET"}, True
    ex, fx, g = rig(tmp_path, fx=fx)
    step(ex, T0, sig())
    assert _statuses(ex) == ["NOT_FLAT"] and g.halted()["source"] == "protection"       # first (root-cause) reason is the one kept
    assert ex.journal.get("V-E-1-BTC-L-26122210-V2")["status"] == "NOT_FLAT"


def test_first_test_trade_with_realistic_answers_confirms_before_the_hold_and_reports_real_fills(tmp_path):
    from src.live import first_trade as ft
    fx = FakeExchange()
    fx.omit_price, fx.slip = True, 0.0
    ex, fx, g = rig(tmp_path, fx=fx, max_order=200.0)
    out = ft.run(ex, 45000.0, T0, hold_seconds=60, sleep=lambda s: None, say=lambda *a: None)
    assert out["opened"] and out["closed"] and out["verify"]["ok"] and not out.get("aborted") and not fx.positions
    t = out["trade"]
    assert t["entry_price"] == 45000.0 and t["pnl_source"] == "fills" and t["fees"] > 0 and t["entry_order_id"] and t["exit_order_id"]
    st = ft.final_status(ex)
    assert st == dict(open_positions=[], open_orders=0, conditional_orders=0)


def test_first_test_trade_stops_before_the_hold_when_the_fill_price_is_unknowable(tmp_path):
    from src.live import first_trade as ft
    fx = FakeExchange()
    fx.omit_price, fx.trades_never, fx.slip = True, True, 0.0
    ex, fx, g = rig(tmp_path, fx=fx, max_order=200.0)
    slept = []
    out = ft.run(ex, 45000.0, T0, hold_seconds=300, sleep=slept.append, say=lambda *a: None)
    assert not out["opened"] and out["aborted"] and out["closed"] and not fx.positions and g.halted()["source"] == "protection"
    assert 300 not in slept and sum(slept) < 300


# ====================================================================== incident records are preserved; corrections are an overlay
def test_corrections_overlay_changes_reporting_but_never_the_original_records(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    step(ex, T0 + pd.Timedelta(hours=4), sig(w=0.0))
    raw = dict(ex.trades[-1])
    (ex.folder / "corrections.json").write_text(json.dumps(dict(corrections=[dict(
        match=dict(key="1:BTC", entry_order_id=raw["entry_order_id"]), set=dict(entry_price=45123.0, net_pnl=-1.5),
        note="verified against Binance userTrades")])))
    eff = ex.effective_trades()[-1]
    assert eff["entry_price"] == 45123.0 and eff["net_pnl"] == -1.5 and eff["corrected_from_exchange"] and eff["correction_note"]
    assert ex.trades[-1] == raw                                                  # original untouched in memory
    saved = json.loads(ex.legs_path.read_text())["trades"][-1]
    assert saved["entry_price"] == raw["entry_price"] and "corrected_from_exchange" not in saved       # ...and on disk
    assert ex.recent_trades()[0]["net_pnl"] == -1.5


# ------------------------------------------------------------------ readings taken during our own orders
def test_reading_from_before_or_during_our_orders_is_not_compared(tmp_path):
    ex, fx, g = open_trade(tmp_path)
    assert ex.last_write > 0
    assert not ex.reading_is_current(dict(read_started=ex.last_write - 1))
    assert not ex.reading_is_current(dict(read_started=ex.last_write + exm.SETTLE_SECONDS - 1))
    assert ex.reading_is_current(dict(read_started=ex.last_write + exm.SETTLE_SECONDS))


@pytest.mark.parametrize("age, halted", [(-1.0, False), (60.0, True)])
def test_monitor_halts_on_a_mismatch_only_from_a_current_reading(tmp_path, age, halted):
    ex, fx, g = open_trade(tmp_path)
    exch = dict(fx.state(), ok=True, read_started=ex.last_write + age)
    exch["positions"] = {("BTCUSDT", "LONG"): 9.0}

    from src.live.monitor import Monitor
    from tests.test_live_demo import _NoFeed

    class Acct:
        def state(self):
            return dict(exchange=exch, checked_at=1.0, last_ok_at=None, futures={})

    m = Monitor(settings(state_dir=tmp_path / "state"), feed=_NoFeed(), demo=Acct(), executor=ex, safety=g)
    m._safety_tick = lambda: None
    ex.step = lambda *a, **k: None
    m._executor_cycle(T0, [], {}, True)
    assert bool(g.halted()) is halted
