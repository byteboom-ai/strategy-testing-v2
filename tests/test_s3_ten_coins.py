"""All ten coins, on the FAKE exchange only: nothing here touches the network, arms anything real or changes a setting.

The fake exchange gets the REAL size rules of the ten coins, as the Binance DEMO showed them in December 2026 (price step, quantity
step, smallest order in USDT), and prices and stop distances that are deliberately not round, so every rounding rule is really used.

Covers, for every coin and for a long and a short trade: the order quantity, the smallest order, the stop-loss price step and side,
moving the stop, the signal exit, a fired stop, a refused stop (emergency close), and close-all. Then: the settings Version 2 reads
before a new trade (hedge mode, leverage, margin type), Binance's market-order size rules, the readiness report, and arming.
"""
import importlib.util
import re
from decimal import Decimal
from pathlib import Path

import httpx
import pandas as pd
import pytest

from src.config import UNIVERSE, ExecConfig
from src.live import close_all as ca
from src.live import demo_setup as ds
from src.live import executor as exm
from src.live import orders as od
from src.live import readiness as rd
from src.live.execution import SymbolRules
from src.live.safety import SafetyGuard
from tests.helpers import proven
from tests.test_live_demo import settings
from tests.test_live_orders import ALGO, ORDER, T0, FakeExchange, arm
from tests.test_v2_separation import reading

ROOT = Path(__file__).resolve().parents[1]
M, H = pd.Timedelta(minutes=1), pd.Timedelta(hours=1)
CAPITAL = 200.0                      # what is armed today, per strategy
#        price step  qty step  smallest order   price      ATR        slip (what a market order pays over / under the price)
COINS = {
    "BTC": ("0.10", "0.0001", "50", 45123.4, 512.345, 10.0),
    "ETH": ("0.01", "0.001", "20", 3017.26, 41.337, 1.03),
    "BNB": ("0.010", "0.01", "5", 611.37, 8.123, 0.21),
    "XRP": ("0.0001", "0.1", "5", 0.6123, 0.00917, 0.0003),
    "SOL": ("0.01", "0.01", "5", 151.83, 2.531, 0.05),
    "ADA": ("0.0001", "1", "5", 0.5217, 0.00813, 0.0002),
    "DOGE": ("0.00001", "1", "5", 0.15231, 0.002531, 0.00005),
    "LINK": ("0.001", "0.01", "5", 15.137, 0.2531, 0.005),
    "LTC": ("0.01", "0.001", "5", 81.47, 1.337, 0.03),
    "AVAX": ("0.001", "1", "5", 31.283, 0.5537, 0.012),
}
TEN = [f"{c}USDT" for c in COINS]
RULES10 = {f"{c}USDT": SymbolRules(f"{c}USDT", Decimal(v[0]), Decimal(v[1]), Decimal(v[1]), Decimal(v[2])) for c, v in COINS.items()}
BOTH_WAYS = [(c, d) for c in COINS for d in (1, -1)]
IDS = [f"{c}-{'long' if d > 0 else 'short'}" for c, d in BOTH_WAYS]
CROSSED_TODAY = ("BNBUSDT", "LTCUSDT", "AVAXUSDT")       # what the demo account showed in December 2026; the other seven were ISOLATED


def px(coin):
    return COINS[coin][3]


def atr(coin):
    return COINS[coin][4]


def whole(value, unit) -> bool:
    """Is this number a whole count of `unit` (a price step or a quantity step)?"""
    return Decimal(str(value)) % Decimal(str(unit)) == 0


class Ten(FakeExchange):
    """The fake exchange with all ten coins, and the account settings Version 2 reads before a new trade."""

    def __init__(self):
        super().__init__()
        self.price = {f"{c}USDT": v[3] for c, v in COINS.items()}
        self.leverage = {s: 1 for s in TEN}
        self.margin = {s: "ISOLATED" for s in TEN}
        self.hedge, self.multi, self.settings_down = True, False, False

    def _route(self, method, path, q):
        if path in (rd.MODE, rd.MULTI, rd.CONFIG):
            if self.settings_down:
                return httpx.Response(500, json=dict(code=-1000, msg="internal error"))
            if path == rd.MODE:
                return httpx.Response(200, json=dict(dualSidePosition=self.hedge))
            if path == rd.MULTI:
                return httpx.Response(200, json=dict(multiAssetsMargin=self.multi))
            return httpx.Response(200, json=[dict(symbol=s, leverage=self.leverage[s], marginType=self.margin[s], isAutoAddMargin=False)
                                             for s in TEN] + [dict(symbol="TRXUSDT", leverage=20, marginType="CROSSED")])
        if q.get("symbol") in self.price:
            self.slip = COINS[q["symbol"][:-4]][5]
        return super()._route(method, path, q)

    def settings_reads(self):
        return [p for m, p, _ in self.requests if p in (rd.MODE, rd.MULTI, rd.CONFIG)]


def rig10(tmp_path, fx=None, capital=CAPITAL, check=False, rules=None, symbols=TEN):
    fx = fx or Ten()
    state = tmp_path / "state"
    arm(tmp_path, symbols=symbols, capital=capital, max_order=round(capital * 1.05, 2), max_total=1600.0)       # a temporary folder: nothing real is armed
    g = SafetyGuard(state)
    ex = exm.DemoExecutor(state / "demo_exec", ExecConfig(), rules or RULES10,
                          lambda gate: od.OrderClient(settings(execution_mode="demo"), gate, transport=httpx.MockTransport(fx.handler)),
                          state, g, sleep=lambda s: None, settings_check=check)
    return ex, fx, g


def top3(coin, d=1, share=1 / 3, t=T0, a=None):
    """What 'Top-3 coins' says: a third of its capital in this coin, long or short. The only strategy that trades the eight newer coins."""
    if not share:                                                 # the strategy lets go of the coin it held (long or short)
        return proven(9, "Top-3 coins", "4h", {coin: 0.0}, {coin: a or atr(coin)}, t, {coin: d / 3})
    return proven(9, "Top-3 coins", "4h", {coin: d * share}, {coin: a or atr(coin)}, t)


def go(ex, coin, d=1, now=T0, price=None, **kw):
    ex.step(now, [top3(coin, d, **kw)], {coin: price or px(coin)}, {}, prices_ok=True)
    return ex.legs.get(f"9:{coin}")


def writes(fx, since=0):
    return [(m, p, q) for m, p, q in fx.requests[since:] if m in ("POST", "DELETE")]


# ====================================================================== the rules themselves
def test_the_ten_coins_are_the_ones_version_2_knows_and_nothing_else_can_be_ordered():
    assert set(COINS) == set(UNIVERSE) and tuple(TEN) == od.SYMBOLS == ds.SYMBOLS == rd.SYMBOLS
    for sym in TEN:
        coin = sym[:-4]
        assert od.validate_request("POST", ORDER, dict(symbol=sym, side="BUY", positionSide="LONG", type="MARKET", quantity="1",
                                                       newOrderRespType="RESULT", newClientOrderId=f"E-9-{coin}-L-26122210-V2")) == "entry"
        assert od.validate_request("POST", ALGO, dict(algoType="CONDITIONAL", symbol=sym, side="BUY", positionSide="SHORT", type="STOP_MARKET",
                                                      quantity="1", triggerPrice="1", workingType="MARK_PRICE",
                                                      clientAlgoId=f"S12-10-{coin}-S-26122210-V2")) == "stop"
        assert od.validate_request("DELETE", ALGO, dict(symbol=sym, clientAlgoId=f"S-9-{coin}-L-26122210-V2")) == "cancel"
    with pytest.raises(od.InvalidOrder):
        od.validate_request("POST", ORDER, dict(symbol="TRXUSDT", side="BUY", positionSide="LONG", type="MARKET", quantity="1",
                                                newOrderRespType="RESULT", newClientOrderId="E-9-TRX-L-26122210-V2"))


def test_no_code_in_version_2_can_change_a_margin_type_or_a_leverage_other_than_1x():
    for sym in TEN:
        with pytest.raises(ds.ReadOnlyViolation):
            ds.validate_setting("/fapi/v1/marginType", dict(symbol=sym, marginType="ISOLATED"))
        with pytest.raises(ds.ReadOnlyViolation):
            ds.validate_setting("/fapi/v1/leverage", dict(symbol=sym, leverage="2"))
    src = (ROOT / "src" / "live" / "readiness.py").read_text(encoding="utf-8")
    assert not re.search(r"\bPOST\b|\bDELETE\b|post_setting|\.request\(|httpx", src.split('"""', 2)[2])       # the readiness check only reads


# ====================================================================== entry: quantity, sides, the stop-loss
@pytest.mark.parametrize("coin,d", BOTH_WAYS, ids=IDS)
def test_a_trade_on_any_coin_has_a_valid_quantity_and_a_stop_on_the_right_side_and_price_step(tmp_path, coin, d):
    ex, fx, g = rig10(tmp_path)
    leg = go(ex, coin, d)
    sym, r, want = f"{coin}USDT", RULES10[f"{coin}USDT"], CAPITAL / 3
    assert leg and leg["state"] == "OPEN" and leg["protect"] == dict(S="NEW") and g.halted() is None
    (m1, p1, entry), (m2, p2, stop) = writes(fx)
    assert (m1, p1, m2, p2) == ("POST", ORDER, "POST", ALGO) and len(writes(fx)) == 2
    # the entry: a whole number of quantity steps, as large as the plan allows and never larger
    qty = Decimal(entry["quantity"])
    assert whole(qty, r.step) and qty >= r.min_qty and entry["quantity"] == leg["qty"]
    assert want - float(r.step) * px(coin) < float(qty) * px(coin) <= want and float(qty) * px(coin) >= float(r.min_notional)
    assert (entry["side"], entry["positionSide"]) == (("BUY", "LONG") if d > 0 else ("SELL", "SHORT")) and entry["symbol"] == sym
    assert od.CID.match(entry["newClientOrderId"]).group(4) == coin
    assert fx.positions == {(sym, "LONG" if d > 0 else "SHORT"): float(qty)}
    # the stop-loss: for exactly what filled, on the closing side, 1.5 ATR beyond the real fill, on a whole price step
    fill = leg["entry_price"]
    assert fill == pytest.approx(px(coin) + d * COINS[coin][5])
    trigger = Decimal(stop["triggerPrice"])
    assert stop["quantity"] == leg["qty"] and (stop["side"], stop["positionSide"]) == (("SELL", "LONG") if d > 0 else ("BUY", "SHORT"))
    assert whole(trigger, r.tick) and (fill - float(trigger)) * d > 0 and stop["triggerPrice"] == leg["sl_price"]
    assert abs(float(trigger) - (fill - d * 1.5 * atr(coin))) <= float(r.tick) / 2 + 1e-12
    assert stop["type"] == "STOP_MARKET" and stop["workingType"] == "MARK_PRICE" and "closePosition" not in stop and "reduceOnly" not in stop


@pytest.mark.parametrize("coin", list(COINS))
def test_an_order_below_the_coins_smallest_size_is_blocked_and_nothing_is_sent(tmp_path, coin):
    r = RULES10[f"{coin}USDT"]
    ex, fx, g = rig10(tmp_path, capital=3 * 0.9 * float(r.min_notional))               # a third of it is 10% under the coin's smallest order
    assert go(ex, coin) is None and writes(fx) == [] and not fx.positions and not ex.book.positions
    rec = ex.journal.records[-1]
    assert rec["status"] == "BLOCKED" and "minimum size" in rec["reason"]


@pytest.mark.parametrize("coin", ["ADA", "DOGE", "AVAX"])
def test_a_coin_traded_in_whole_coins_is_blocked_when_the_money_buys_less_than_one_step(tmp_path, coin):
    rules = dict(RULES10)
    rules[f"{coin}USDT"] = SymbolRules(f"{coin}USDT", RULES10[f"{coin}USDT"].tick, Decimal("1"), Decimal("1"), Decimal("0"))    # no USDT minimum at all
    ex, fx, g = rig10(tmp_path, capital=3 * 0.9 * px(coin), rules=rules)                 # a third of it buys 0.9 coins
    assert go(ex, coin) is None and writes(fx) == [] and "minimum size" in ex.journal.records[-1]["reason"]


def test_rounding_to_whole_coins_makes_the_trade_smaller_never_larger(tmp_path):
    ex, fx, g = rig10(tmp_path)
    leg = go(ex, "AVAX")
    assert leg["qty"] == "2" and float(leg["qty"]) * px("AVAX") == pytest.approx(62.566)     # 66.67 USDT was planned: 2.13 coins, so 2


def test_a_stop_closer_than_two_price_steps_blocks_the_entry_before_anything_is_sent(tmp_path):
    ex, fx, g = rig10(tmp_path)
    assert go(ex, "DOGE", a=0.00001) is None and writes(fx) == []                        # 1.5 x ATR is 1.5 price steps
    assert "closer than two price steps" in ex.journal.records[-1]["reason"]
    assert go(ex, "XRP", a=0.0002) is not None                                           # 3 price steps: fine


# ====================================================================== moving the stop, exits, failures
@pytest.mark.parametrize("coin,d", BOTH_WAYS, ids=IDS)
def test_the_stop_of_any_coin_can_be_moved_cancel_first_and_lands_on_a_whole_price_step(tmp_path, coin, d):
    ex, fx, g = rig10(tmp_path)
    leg = go(ex, coin, d)
    key, r, old, old_id, n = f"9:{coin}", RULES10[f"{coin}USDT"], float(leg["sl_price"]), leg["ids"]["S"], len(fx.requests)
    now, price = T0 + 30 * M, px(coin) + d * 2 * atr(coin)                               # the trade is two ATR in profit
    assert ex.replace_stop(key, old - d * 0.37 * atr(coin), now, price) == "refused"     # looser than before: never
    new = old + d * 0.731 * atr(coin)
    assert ex.replace_stop(key, new, now, price) == "replaced"
    (m1, p1, gone), (m2, p2, stop) = writes(fx, n)
    assert (m1, p1, m2, p2) == ("DELETE", ALGO, "POST", ALGO) and gone["clientAlgoId"] == old_id != stop["clientAlgoId"]       # the old one first
    trigger = Decimal(stop["triggerPrice"])
    assert whole(trigger, r.tick) and abs(float(trigger) - new) <= float(r.tick) / 2 + 1e-12 and (float(trigger) - old) * d > 0
    assert stop["quantity"] == leg["qty"] and stop["side"] == ("SELL" if d > 0 else "BUY")
    live = [a for a in fx.algos.values() if a["algoStatus"] == "NEW"]
    assert len(live) == 1 and live[0]["triggerPrice"] == stop["triggerPrice"] == ex.legs[key]["sl_price"] and ex.legs[key]["protect"] == dict(S="NEW")
    assert g.halted() is None and not ex.legs[key].get("replacing")


@pytest.mark.parametrize("coin,d", BOTH_WAYS, ids=IDS)
def test_the_signal_exit_of_any_coin_cancels_the_stop_and_closes_exactly_the_trades_quantity(tmp_path, coin, d):
    ex, fx, g = rig10(tmp_path)
    leg = dict(go(ex, coin, d))
    n = len(fx.requests)
    ex.step(T0 + 4 * H, [top3(coin, d, share=0.0)], {coin: px(coin)}, {}, prices_ok=True)
    (m1, p1, gone), (m2, p2, out) = writes(fx, n)
    assert (m1, p1, m2, p2) == ("DELETE", ALGO, "POST", ORDER) and out["quantity"] == leg["qty"]
    assert (out["side"], out["positionSide"]) == (("SELL", "LONG") if d > 0 else ("BUY", "SHORT"))
    assert not fx.positions and not ex.legs and not any(a["algoStatus"] == "NEW" for a in fx.algos.values())
    t = ex.trades[-1]
    assert t["reason"] == "signal" and t["pnl_source"] == "fills" and g.halted() is None
    assert t["gross_pnl"] == pytest.approx(-2 * COINS[coin][5] * float(leg["qty"]), abs=1e-6)       # bought and sold at the same price: only the slip, both ways


@pytest.mark.parametrize("coin,d", BOTH_WAYS, ids=IDS)
def test_a_stop_that_fires_on_binance_is_recorded_for_any_coin_without_a_second_order(tmp_path, coin, d):
    ex, fx, g = rig10(tmp_path)
    leg = dict(go(ex, coin, d))
    fx.now_ms = int((T0 + 20 * M).timestamp() * 1000)
    fx.trigger(leg["ids"]["S"])
    n = len(writes(fx))
    ex.step(T0 + 30 * M, [top3(coin, d)], {coin: float(leg["sl_price"]) - d * atr(coin)}, {}, prices_ok=True)
    assert len(writes(fx)) == n and not fx.positions and not ex.legs
    t = ex.trades[-1]
    assert t["reason"] == "sl" and t["closed_by"] == "exchange order" and t["exit_price"] == pytest.approx(float(leg["sl_price"]))


@pytest.mark.parametrize("coin,d", BOTH_WAYS, ids=IDS)
def test_a_refused_stop_loss_closes_the_new_position_of_any_coin_at_once_and_halts(tmp_path, coin, d):
    fx = Ten()
    fx.reject_algo = {"STOP_MARKET"}
    ex, fx, g = rig10(tmp_path, fx=fx)
    assert go(ex, coin, d) is None and not fx.positions and not ex.book.positions
    last = writes(fx)[-1][2]
    assert last["type"] == "MARKET" and last["side"] == ("SELL" if d > 0 else "BUY") and last["quantity"] == writes(fx)[0][2]["quantity"]
    assert g.halted()["source"] == "protection" and ex.trades[-1]["reason"] == "protection_failed"


def test_close_all_closes_a_trade_on_every_one_of_the_ten_coins_for_its_own_quantity(tmp_path):
    ex, fx, g = rig10(tmp_path)
    for i, coin in enumerate(COINS):
        assert go(ex, coin, 1 if i % 2 == 0 else -1) is not None                         # five long, five short
    own = {f"{k.split(':')[1]}USDT": v["qty"] for k, v in ex.legs.items()}
    assert len(own) == 10 and len(fx.positions) == 10
    n = len(fx.requests)
    ca.step(ex, g, T0 + M, {c: px(c) for c in COINS})
    sold = {q["symbol"]: q["quantity"] for m, p, q in writes(fx, n) if p == ORDER}
    assert sold == own and not fx.positions and not ex.legs and not any(a["algoStatus"] == "NEW" for a in fx.algos.values())
    rep = ca.survey(ex, reading(fx))
    assert rep["status"] == "done" and not rep["left"] and not rep["our_orders"] and g.halted()["source"] == "manual"
    assert [t["reason"] for t in ex.trades] == ["manual"] * 10


def test_ten_trades_on_ten_coins_stay_separate_and_inside_the_armed_limits(tmp_path):
    ex, fx, g = rig10(tmp_path)
    for coin in COINS:
        go(ex, coin)
    total = sum(float(v["qty"]) * v["entry_price"] for v in ex.legs.values())
    assert len(ex.legs) == 10 and total <= 10 * CAPITAL / 3 * 1.01 and g.halted() is None
    assert len([a for a in fx.algos.values() if a["algoStatus"] == "NEW"]) == 10         # one stop-loss per trade


SEVEN = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT"]      # armed on 30 December 2026
LEFT_OUT = ["BNB", "LTC", "AVAX"]                                                            # CROSSED margin on the demo account: not armed


def test_with_seven_coins_armed_each_of_them_trades_and_the_three_left_out_are_blocked_with_nothing_sent(tmp_path):
    ex, fx, g = rig10(tmp_path, symbols=SEVEN)
    for coin in COINS:
        before = len(fx.requests)
        leg = go(ex, coin)
        if coin in LEFT_OUT:
            assert leg is None and not writes(fx, before) and f"{coin}USDT not in armed symbols" in ex.journal.records[-1]["reason"]
        else:
            assert leg["state"] == "OPEN" and leg["protect"]["S"] == "NEW" and whole(leg["qty"], RULES10[f"{coin}USDT"].step)
    assert sorted(v["symbol"] for v in ex.legs.values()) == sorted(SEVEN) and g.halted() is None and not g.alerts()
    assert sorted(a["symbol"] for a in fx.algos.values() if a["algoStatus"] == "NEW") == sorted(SEVEN)          # one stop-loss per trade, none for the three


def test_a_coin_left_out_blocks_only_its_own_trade_top_3_keeps_the_other_two(tmp_path):
    ex, fx, g = rig10(tmp_path, symbols=SEVEN)
    picks = proven(9, "Top-3 coins", "4h", {"ADA": 1 / 3, "LINK": 1 / 3, "LTC": 1 / 3}, {c: atr(c) for c in ("ADA", "LINK", "LTC")}, T0)
    ex.step(T0, [picks], {c: px(c) for c in ("ADA", "LINK", "LTC")}, {}, prices_ok=True)
    assert sorted(ex.legs) == ["9:ADA", "9:LINK"] and all(v["state"] == "OPEN" for v in ex.legs.values()) and g.halted() is None
    assert not [q for m, p, q in writes(fx) if q.get("symbol") == "LTCUSDT"]


# ====================================================================== the account settings, read before a new trade
def test_with_the_tested_settings_the_trade_goes_out_after_three_reads(tmp_path):
    ex, fx, g = rig10(tmp_path, check=True)
    assert go(ex, "SOL") is not None and sorted(fx.settings_reads()) == sorted([rd.MODE, rd.MULTI, rd.CONFIG])
    first_write = next(i for i, (m, _, _) in enumerate(fx.requests) if m == "POST")
    assert all(i < first_write for i, (m, p, _) in enumerate(fx.requests) if p in (rd.MODE, rd.MULTI, rd.CONFIG))      # read BEFORE the order
    assert ex.journal.get("E-9-SOL-L-26122210-V2")["checks"]["account_settings"] == "as tested"


@pytest.mark.parametrize("change,why", [
    (lambda fx: fx.leverage.update(SOLUSDT=2), "leverage is 2x"),
    (lambda fx: fx.leverage.update(SOLUSDT=20), "leverage is 20x"),
    (lambda fx: fx.margin.update(SOLUSDT="CROSSED"), "margin type is CROSSED"),
    (lambda fx: setattr(fx, "hedge", False), "not in hedge mode"),
    (lambda fx: setattr(fx, "multi", True), "multi-assets mode is on"),
    (lambda fx: setattr(fx, "settings_down", True), "could not be read"),
], ids=["leverage-2x", "leverage-20x", "margin-crossed", "one-way-mode", "multi-assets", "read-fails"])
def test_a_setting_that_is_not_as_tested_blocks_the_new_trade_and_nothing_is_sent(tmp_path, change, why):
    fx = Ten()
    change(fx)
    ex, fx, g = rig10(tmp_path, fx=fx, check=True)
    assert go(ex, "SOL") is None and writes(fx) == [] and not fx.positions and not ex.book.positions
    rec = ex.journal.records[-1]
    assert rec["status"] == "BLOCKED" and why in rec["reason"] and "SOLUSDT" in rec["reason"]


def test_a_wrong_setting_on_one_coin_does_not_block_another_coin(tmp_path):
    fx = Ten()
    fx.margin.update({s: "CROSSED" for s in CROSSED_TODAY})                              # the demo account as it was in December 2026
    fx.leverage["XRPUSDT"] = 3
    ex, fx, g = rig10(tmp_path, fx=fx, check=True)
    opened = [c for c in COINS if go(ex, c) is not None]
    assert opened == ["BTC", "ETH", "SOL", "ADA", "DOGE", "LINK"]                        # not BNB, LTC, AVAX (crossed) and not XRP (3x)
    assert sorted(s for s, _ in fx.positions) == sorted(f"{c}USDT" for c in opened)


def test_an_entry_that_is_blocked_anyway_reads_no_settings(tmp_path):
    ex, fx, g = rig10(tmp_path, check=True, symbols=["BTCUSDT", "ETHUSDT"])               # armed as today: BTC and ETH only
    assert go(ex, "SOL") is None and fx.settings_reads() == [] and writes(fx) == []
    assert "SOLUSDT not in armed symbols" in ex.journal.records[-1]["reason"]


def test_settings_never_stand_in_the_way_of_an_exit_or_of_the_stop_loss(tmp_path):
    ex, fx, g = rig10(tmp_path, check=True)
    leg = dict(go(ex, "LINK", -1))
    fx.leverage["LINKUSDT"], fx.hedge, fx.settings_down = 5, False, True                 # everything about the settings goes wrong afterwards
    n = len(fx.requests)
    assert ex.replace_stop("9:LINK", float(leg["sl_price"]) - 0.1, T0 + 30 * M, px("LINK") - 0.5) == "replaced"
    ex.step(T0 + 4 * H, [top3("LINK", -1, share=0.0)], {"LINK": px("LINK")}, {}, prices_ok=True)
    assert not fx.positions and not ex.legs and ex.trades[-1]["reason"] == "signal"
    assert [p for m, p, _ in fx.requests[n:] if p in (rd.MODE, rd.MULTI, rd.CONFIG)] == []       # and they are not even asked for


def test_the_running_bot_is_always_built_with_the_settings_check(tmp_path):
    arm(tmp_path, symbols=["BTCUSDT"])
    s = settings(execution_mode="demo", state_dir=tmp_path / "state")
    ex = exm.maybe_build_executor(s, RULES10, SafetyGuard(tmp_path / "state"), transport=httpx.MockTransport(Ten().handler))
    assert ex is not None and ex.settings_check is True
    src = (ROOT / "scripts" / "run_live.py").read_text(encoding="utf-8")
    assert "maybe_build_executor(s, rules, guard, marks=marks)" in src and "DemoExecutor(" not in src      # the bot has no other way to an executor


# ====================================================================== Binance's size rules for market orders
def info(lot, market=None, tick="0.01", status="TRADING", notional="5"):
    filters = [dict(filterType="PRICE_FILTER", tickSize=tick), dict(filterType="LOT_SIZE", **lot), dict(filterType="MIN_NOTIONAL", notional=notional)]
    if market is not None:
        filters.append(dict(filterType="MARKET_LOT_SIZE", **market))
    return dict(symbols=[dict(symbol="SOLUSDT", status=status, contractType="PERPETUAL", filters=filters)])


LOT = dict(stepSize="0.01", minQty="0.01", maxQty="1000000")


@pytest.mark.parametrize("market,step,least,most", [
    (None, "0.01", "0.01", "1000000"),                                                   # no market rules given: the general ones
    (dict(stepSize="0.01", minQty="0.01", maxQty="5000"), "0.01", "0.01", "5000"),       # what Binance usually shows: same steps, a smaller maximum
    (dict(stepSize="0.1", minQty="0.1", maxQty="5000"), "0.1", "0.1", "5000"),           # market orders coarser: the coarser step
    (dict(stepSize="0.001", minQty="0.001", maxQty="2000000"), "0.01", "0.01", "1000000"),      # market orders finer: still the general step
    (dict(stepSize="0.03", minQty="0.03", maxQty="10"), "0.03", "0.03", "10"),           # 0.03 is three steps of 0.01: both rules hold
    (dict(stepSize="0", minQty="0", maxQty="0"), "0.01", "0.01", "1000000"),             # zeros mean 'no rule'
])
def test_the_stricter_of_the_general_and_the_market_order_size_rules_is_kept(market, step, least, most):
    r = SymbolRules.from_exchange_info(info(LOT, market))["SOLUSDT"]
    assert (r.step, r.min_qty, r.max_qty, r.tick, r.min_notional) == (Decimal(step), Decimal(least), Decimal(most), Decimal("0.01"), Decimal("5"))


def test_rules_that_cannot_be_understood_leave_the_coin_out_so_it_cannot_be_traded():
    two, three = dict(stepSize="0.02", minQty="0.02", maxQty="10"), dict(stepSize="0.03", minQty="0.03", maxQty="10")
    assert SymbolRules.from_exchange_info(info(two, three)) == {}                        # steps of 0.02 and 0.03 do not fit into each other
    assert SymbolRules.from_exchange_info(info(dict(stepSize="0", minQty="0", maxQty="10"))) == {}
    assert SymbolRules.from_exchange_info(info(LOT, status="BREAK")) == {}
    assert SymbolRules.from_exchange_info(info(LOT, tick="0")) == {}


def test_an_order_above_binances_largest_market_order_is_blocked(tmp_path):
    rules = dict(RULES10, SOLUSDT=SymbolRules("SOLUSDT", Decimal("0.01"), Decimal("0.01"), Decimal("0.01"), Decimal("5"), Decimal("0.4")))
    ex, fx, g = rig10(tmp_path, rules=rules)
    assert go(ex, "SOL") is None and writes(fx) == [] and "largest market order" in ex.journal.records[-1]["reason"]     # 0.43 SOL wanted
    assert SymbolRules("X", Decimal("1"), Decimal("1"), Decimal("1"), Decimal("5")).max_qty is None                      # old five-value rules still work


# ====================================================================== the readiness report
class Account:
    """A read-only client, as the readiness check sees it. It has no way to send anything."""

    def __init__(self, crossed=(), leverage=None, hedge=True, multi=False, down=(), prices=None, rules=None):
        self.crossed, self.leverage, self.hedge, self.multi, self.down = crossed, leverage or {}, hedge, multi, down
        self.prices, self.rules, self.asked = prices or {f"{c}USDT": v[3] for c, v in COINS.items()}, rules, []

    def _signed(self, venue, path, params=None):
        self.asked.append(path)
        if path in self.down:
            raise RuntimeError("no answer")
        if path == rd.MODE:
            return dict(dualSidePosition=self.hedge)
        if path == rd.MULTI:
            return dict(multiAssetsMargin=self.multi)
        if path == rd.CONFIG:
            return [dict(symbol=s, leverage=self.leverage.get(s, 1), marginType="CROSSED" if s in self.crossed else "ISOLATED") for s in TEN]
        return {"assets": [{"asset": "USDT", "walletBalance": "5049.51", "unrealizedProfit": "0"}]}

    def public(self, venue, path, params=None):
        self.asked.append(path)
        if path in self.down:
            raise RuntimeError("no answer")
        if path == rd.MARKS:
            return [dict(symbol=s, markPrice=str(p)) for s, p in self.prices.items()]
        assert path == rd.INFO
        return dict(symbols=[dict(symbol=s, status="TRADING", contractType="PERPETUAL", filters=[
            dict(filterType="PRICE_FILTER", tickSize=str(r.tick)), dict(filterType="LOT_SIZE", stepSize=str(r.step), minQty=str(r.min_qty), maxQty="10000000"),
            dict(filterType="MARKET_LOT_SIZE", stepSize=str(r.step), minQty=str(r.min_qty), maxQty="1000000"),
            dict(filterType="MIN_NOTIONAL", notional=str(r.min_notional))]) for s, r in (self.rules or RULES10).items()])


def test_the_demo_account_as_it_was_in_december_2026_has_seven_coins_ready_and_three_not():
    rep = rd.check(Account(crossed=CROSSED_TODAY), CAPITAL)
    assert rep["ready"] == ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "ADAUSDT", "DOGEUSDT", "LINKUSDT"] and rep["not_ready"] == ["BNBUSDT", "LTCUSDT", "AVAXUSDT"]
    assert not rep["account_problems"] and not rep["errors"] and rep["hedge"] is True and rep["multi_assets"] is False
    for sym in CROSSED_TODAY:
        assert rep["coins"][sym]["problems"] == ["margin type is CROSSED, Version 2 was tested with ISOLATED only"] and rep["coins"][sym]["leverage"] == 1
    assert rd.refusals(rep, ["BTCUSDT", "ETHUSDT"]) == [] and len(rd.refusals(rep, ["BTCUSDT", "BNBUSDT"])) == 1
    text = "\n".join(rd.lines(rep))
    assert "READY (7): BTCUSDT" in text and "NOT READY (3): BNBUSDT, LTCUSDT, AVAXUSDT" in text and "Nothing was changed" in text
    assert re.search(r"BNBUSDT\s+NOT READY\s+leverage 1x\s+margin CROSSED", text) and re.search(r"SOLUSDT\s+READY\s+leverage 1x\s+margin ISOLATED", text)


def test_with_all_ten_isolated_at_1x_all_ten_are_ready_and_every_size_passes():
    rep = rd.check(Account(), CAPITAL)
    assert rep["ready"] == TEN and not rep["not_ready"]
    for sym, c in rep["coins"].items():
        r = RULES10[sym]
        assert (c["tick"], c["step"], c["min_notional"], c["max_qty"]) == (str(r.tick), str(r.step), str(r.min_notional), "1000000")
        for o in c["orders"]:
            assert whole(o["qty"], r.step) and float(r.min_notional) <= o["real"] <= o["wanted"]
    assert any("AVAX" not in n and "6% smaller" in n for n in rep["coins"]["AVAXUSDT"]["notes"])      # 66.67 USDT buys 2 whole AVAX: 62.57
    assert rep["coins"]["BTCUSDT"]["smallest_order"] == 50.0 and rep["coins"]["SOLUSDT"]["smallest_order"] == 5.0


@pytest.mark.parametrize("account,sym,why", [
    (dict(leverage={"DOGEUSDT": 5}), "DOGEUSDT", "leverage is 5x, Version 2 needs 1x"),
    (dict(prices={f"{c}USDT": v[3] for c, v in COINS.items() if c != "LINK"}), "LINKUSDT", "no demo price"),
    (dict(rules={k: v for k, v in RULES10.items() if k != "LTCUSDT"}), "LTCUSDT", "not listed as a trading perpetual"),
])
def test_one_coin_with_a_problem_is_not_ready_and_says_why(account, sym, why):
    rep = rd.check(Account(**account), CAPITAL)
    assert rep["not_ready"] == [sym] and any(why in p for p in rep["coins"][sym]["problems"]) and len(rep["ready"]) == 9


def test_a_size_below_the_smallest_order_makes_the_coin_not_ready():
    rep = rd.check(Account(), 120.0)                                                     # a third is 40 USDT: under BTC's 50, fine for the rest
    assert rep["not_ready"] == ["BTCUSDT"] and "below Binance's smallest order" in rep["coins"]["BTCUSDT"]["problems"][0]


@pytest.mark.parametrize("account,why", [
    (dict(hedge=False), "the account is not in hedge mode"),
    (dict(multi=True), "multi-assets mode is on"),
    (dict(down=(rd.CONFIG,)), "account settings could not be read"),
    (dict(down=(rd.MODE,)), "account settings could not be read"),
])
def test_an_account_wide_problem_or_a_failed_read_means_no_coin_is_ready(account, why):
    rep = rd.check(Account(**account), CAPITAL)
    assert rep["ready"] == [] and any(why in p for p in rep["account_problems"]) and any(why in x for x in rd.refusals(rep, ["BTCUSDT"]))


@pytest.mark.parametrize("down", [(rd.INFO,), (rd.MARKS,), (rd.INFO, rd.MARKS, rd.CONFIG)])
def test_a_failed_read_of_rules_or_prices_never_counts_as_ready_and_never_raises(down):
    rep = rd.check(Account(down=down), CAPITAL)
    assert rep["ready"] == [] and rep["errors"] and len(rd.lines(rep)) > 10


def test_what_binance_shows_in_other_spellings_is_understood():
    class Odd(Account):
        def _signed(self, venue, path, params=None):
            if path == rd.MODE:
                return dict(dualSidePosition="true")
            if path == rd.CONFIG:
                return [dict(symbol=s, leverage="1", marginType="isolated" if s != "BNBUSDT" else "cross") for s in TEN]
            return super()._signed(venue, path, params)

    rep = rd.check(Odd(), CAPITAL)
    assert rep["not_ready"] == ["BNBUSDT"] and rep["coins"]["BNBUSDT"]["margin_type"] == "CROSSED" and rep["hedge"] is True
    assert rd.account_problems(dict(hedge=None, multi_assets=None)) == ["the position mode (hedge) could not be read", "the multi-assets mode could not be read"]


# ====================================================================== arming and the readiness script
@pytest.fixture
def state(tmp_path):
    """A temporary state folder, armed like the real one is today: BTC and ETH, 200 per strategy, limits 210 and 1,600."""
    arm(tmp_path, symbols=["BTCUSDT", "ETHUSDT"], capital=200.0, max_order=210.0, max_total=1600.0)
    return tmp_path / "state"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def script(monkeypatch, name, state_dir):
    """One of the scripts, pointed at a temporary state folder: the real settings file and the real state folder are never read."""
    m = load(name)
    monkeypatch.setattr(m, "LiveSettings", type("Settings", (), {"from_env": staticmethod(lambda: settings(state_dir=state_dir))}))
    return m


def arm_script(monkeypatch, account, written, state_dir):
    m = script(monkeypatch, "arm_execution", state_dir)
    monkeypatch.setattr(m, "DemoClient", lambda s: account)
    monkeypatch.setattr(m, "write_arm", lambda d, a: written.append(a))
    monkeypatch.setattr(m, "initialized", lambda d: True)
    return m


def test_arming_refuses_a_coin_that_is_not_ready_and_writes_nothing(monkeypatch, capsys, state):
    w = []
    m = arm_script(monkeypatch, Account(crossed=CROSSED_TODAY), w, state)
    assert m.main(["arm", "--symbols", "BTCUSDT,ETHUSDT,BNBUSDT", "--capital-per-strategy", "200", "--yes"]) == 1 and w == []
    out = capsys.readouterr().out
    assert "Not armed" in out and "BNBUSDT: margin type is CROSSED" in out and "Nothing was changed" in out


def test_arming_the_two_coins_of_today_still_works_when_they_are_ready(monkeypatch, state):
    w = []
    m = arm_script(monkeypatch, Account(crossed=CROSSED_TODAY), w, state)
    assert m.main(["arm", "--symbols", "BTCUSDT,ETHUSDT", "--capital-per-strategy", "200", "--max-order-notional", "210", "--max-total-notional", "1600", "--yes"]) == 0
    assert (w[0].symbols, w[0].capital_per_strategy, w[0].max_order_notional, w[0].max_total_notional) == (["BTCUSDT", "ETHUSDT"], 200.0, 210.0, 1600.0)


def test_arming_refuses_everything_when_the_settings_cannot_be_read(monkeypatch, capsys, state):
    w = []
    m = arm_script(monkeypatch, Account(down=(rd.CONFIG,)), w, state)
    assert m.main(["arm", "--symbols", "BTCUSDT", "--capital-per-strategy", "200", "--yes"]) == 1 and w == []
    assert "could not be read" in capsys.readouterr().out


def files_under(folder):
    return sorted((str(p.relative_to(folder)), p.stat().st_size, p.stat().st_mtime_ns) for p in Path(folder).rglob("*") if p.is_file())


def test_the_readiness_script_reports_and_changes_nothing(monkeypatch, state, capsys):
    m = script(monkeypatch, "coin_readiness", state)
    before, acct = files_under(state), Account(crossed=CROSSED_TODAY)
    assert m.main([], client=acct) == 1                                                   # three coins are not ready
    out = capsys.readouterr().out
    assert "COIN READINESS (read-only)" in out and "for 200.00 USDT per strategy" in out and "NOT READY (3): BNBUSDT, LTCUSDT, AVAXUSDT" in out
    assert "Armed now: BTCUSDT, ETHUSDT. This check arms nothing." in out and re.search(r"AVAXUSDT\s+Top-3 coins", out)
    assert "Total limit: 1,600.00 USDT. All 8 trading strategies" in out and "the last trade is blocked" in out
    assert files_under(state) == before and set(acct.asked) == {rd.MODE, rd.MULTI, rd.CONFIG, rd.INFO, rd.MARKS}        # five reads, no file written


def test_the_readiness_script_says_ready_for_the_coins_asked_for(monkeypatch, state, capsys):
    m = script(monkeypatch, "coin_readiness", state)
    assert m.main(["--symbols", "BTCUSDT,ETHUSDT", "--capital", "200"], client=Account(crossed=CROSSED_TODAY)) == 0
    assert "READY (2): BTCUSDT, ETHUSDT" in capsys.readouterr().out
    assert m.main(["--symbols", "TRXUSDT"], client=Account()) == 2 and m.main(["--capital", "abc"], client=Account()) == 2
