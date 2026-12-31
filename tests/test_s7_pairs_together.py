"""Pairs trading opens both sides or none, and a signal's exits come before its entries. Fake exchange, no network.

Pairs trading is long one coin and short the other. Before this, each side was checked and opened by itself: when the second side was
blocked (too small for Binance, over the total limit, not enough margin, coin not armed), the first was already open, and the "hedged"
trade was a plain one-directional bet. Now every check is made for both sides first, with nothing sent, the total limit and the margin
are checked for the sum, and one side that cannot be opened blocks both.

What no check can foresee is Binance refusing the second order after the first has filled. Then the open side is NOT closed by the
program (how long a trade must stay open is the manager's rule): new trades are halted and a person is told.
"""
import httpx
import pytest

from src.config import ExecConfig
from src.live import executor as exm
from src.live.book import Book
from tests.helpers import proven
from tests.test_live_orders import ALGO, H, ORDER, T0, arm
from tests.test_s3_ten_coins import TEN, atr, px, rig10, top3, writes

PX = {c: px(c) for c in ("BTC", "ETH", "SOL", "XRP", "BNB", "ADA")}
E, B = "10:ETH", "10:BTC"


def pair(eth=0.5, btc=-0.5, t=T0, fresh=True, was=None):
    """What 'Pairs trading' says: long the cheap coin, short the rich one (shares of its 200 USDT)."""
    return proven(10, "Pairs trading", "1d", {"ETH": eth, "BTC": btc}, {"ETH": atr("ETH"), "BTC": atr("BTC")}, t, was, fresh=fresh)


def run(ex, *sigs, now=T0):
    ex.step(now, list(sigs), PX, {}, prices_ok=True)


def blocked(ex):
    return {r["coin"]: r["reason"] for r in ex.journal.records if r["status"] == "BLOCKED"}


def entries(fx, since=0):
    return [q["symbol"] for m, p, q in writes(fx, since) if p == ORDER and q.get("newClientOrderId", "").startswith("E")]


# ====================================================================== both or none
def test_a_pair_that_passes_every_check_opens_both_sides_each_with_its_own_stop(tmp_path):
    ex, fx, g = rig10(tmp_path)
    run(ex, pair())
    assert sorted(ex.legs) == [B, E] and ex.legs[E]["dir"] == 1 and ex.legs[B]["dir"] == -1 and not blocked(ex) and not g.halted()
    assert 95 < float(ex.legs[E]["qty"]) * px("ETH") <= 100 and 95 < float(ex.legs[B]["qty"]) * px("BTC") <= 100
    assert sorted(a["symbol"] for a in fx.algos.values() if a["algoStatus"] == "NEW") == ["BTCUSDT", "ETHUSDT"]
    assert fx.positions[("ETHUSDT", "LONG")] > 0 and fx.positions[("BTCUSDT", "SHORT")] > 0


def test_a_btc_side_below_binances_smallest_order_blocks_the_eth_side_too(tmp_path):
    ex, fx, g = rig10(tmp_path)
    run(ex, pair(eth=0.77, btc=-0.23))                                                              # 154 USDT of ETH against 46 of BTC; BTC needs 50
    assert not ex.legs and not writes(fx) and not fx.positions and not g.halted()
    why = blocked(ex)
    assert "below the symbol's minimum size" in why["BTC"] and "both sides open together or not at all" in why["BTC"]
    assert why["ETH"].startswith("the other side of the pair cannot be opened (BTC: below the symbol's minimum size)") and "or not at all" in why["ETH"]
    assert [e["kind"] for e in ex.book.events].count("entry_dropped") == 2 and not ex.book.positions


def test_room_under_the_total_limit_for_one_side_only_opens_neither(tmp_path):
    ex, fx, g = rig10(tmp_path)
    arm(tmp_path, symbols=TEN, capital=200.0, max_order=210.0, max_total=150.0)                     # one side (100) fits, both (200) do not
    run(ex, pair())
    assert not ex.legs and not writes(fx)
    why = blocked(ex)
    assert "would exceed the total exposure cap" in why["BTC"] and "BTC: would exceed the total exposure cap" in why["ETH"]
    assert "would exceed" not in why["ETH"].split("the other side")[0]                              # ETH by itself would have fitted


def test_margin_for_one_side_only_opens_neither(tmp_path):
    ex, fx, g = rig10(tmp_path)
    fx.available = 150.0
    run(ex, pair())
    assert not ex.legs and not writes(fx) and "insufficient margin (150.00 available" in blocked(ex)["BTC"]
    fx.available = 5000.0
    run(ex, pair(t=T0 + H), now=T0 + H)                                                             # the next hour, with margin: both
    assert sorted(ex.legs) == [B, E]


def test_a_side_whose_coin_is_not_armed_blocks_the_other_side(tmp_path):
    ex, fx, g = rig10(tmp_path, symbols=("ETHUSDT", "SOLUSDT"))
    run(ex, pair())
    assert not ex.legs and not writes(fx) and "BTCUSDT not in armed symbols" in blocked(ex)["BTC"] and "BTC: BTCUSDT not in armed symbols" in blocked(ex)["ETH"]


def test_a_halt_or_a_missing_arm_file_blocks_both_sides_with_their_own_reason(tmp_path):
    ex, fx, g = rig10(tmp_path)
    ex.entry_block = "the account check found things on the account that V2 cannot match to its records"
    run(ex, pair())
    why = blocked(ex)
    assert not ex.legs and not writes(fx) and all("cannot match to its records" in why[c] for c in ("ETH", "BTC"))


def test_a_blocked_pair_is_not_asked_for_again_in_the_same_hour_and_is_tried_again_in_the_next(tmp_path):
    ex, fx, g = rig10(tmp_path)
    arm(tmp_path, symbols=TEN, capital=200.0, max_order=210.0, max_total=150.0)
    run(ex, pair())
    n, records = len(fx.requests), len(ex.journal.records)
    for i in range(5):
        run(ex, pair(), now=T0 + i * (H / 10))
    assert len(fx.requests) == n and len(ex.journal.records) == records == 2
    arm(tmp_path, symbols=TEN, capital=200.0, max_order=210.0, max_total=1600.0)
    run(ex, pair(t=T0 + H), now=T0 + H)
    assert sorted(ex.legs) == [B, E] and entries(fx) == ["ETHUSDT", "BTCUSDT"]


def test_the_account_settings_are_read_for_both_sides_before_anything_is_sent(tmp_path):
    ex, fx, g = rig10(tmp_path, check=True)
    fx.margin["BTCUSDT"] = "CROSSED"                                                                # not the way Version 2 was tested
    run(ex, pair())
    assert not ex.legs and not writes(fx) and "BTC:" in blocked(ex)["ETH"] and "ISOLATED" in blocked(ex)["BTC"]


# ====================================================================== what was not changed
def test_one_side_that_comes_back_alone_is_opened_alone_as_before(tmp_path):
    ex, fx, g = rig10(tmp_path)
    run(ex, pair())
    cid = ex.legs[B]["ids"]["S"]
    fx.trigger(cid)                                                                                 # the BTC side is stopped out
    ex.reconcile_and_repair(fx.state(), T0 + H / 2)                                                 # the account comparison books it
    run(ex, pair(), now=T0 + H / 2)
    assert sorted(ex.legs) == [E] and ex.trades[-1]["coin"] == "BTC"
    n = len(fx.requests)
    run(ex, pair(), now=T0 + 2 * H)                                                                 # the signal is still on: the BTC side is opened again, by itself
    assert sorted(ex.legs) == [B, E] and entries(fx, n) == ["BTCUSDT"] and not blocked(ex)


def test_a_strategy_that_is_long_in_three_coins_is_not_a_pair(tmp_path):
    ex, fx, g = rig10(tmp_path, symbols=("SOLUSDT", "XRPUSDT"))
    three = proven(9, "Top-3 coins", "4h", {"SOL": 1 / 3, "BNB": 1 / 3, "XRP": 1 / 3}, {c: atr(c) for c in ("SOL", "BNB", "XRP")}, T0)
    run(ex, three)
    assert sorted(ex.legs) == ["9:SOL", "9:XRP"] and list(blocked(ex)) == ["BNB"] and "together" not in blocked(ex)["BNB"]


def test_a_book_without_a_broker_and_a_broker_without_an_opinion_open_a_pair_as_before():
    class Quiet:                                                                                    # like the dry run: it is told, it never answers
        def __init__(self):
            self.seen = []

        def on_open(self, p, now):
            self.seen.append(p["coin"])

        def on_close(self, rec, now):
            pass

    for broker in (None, Quiet()):
        book = Book(ExecConfig(), None, 200.0, True, broker=broker)
        book.step(T0, [pair()], PX, {}, prices_ok=True)
        assert sorted(book.positions) == [B, E] and [e["kind"] for e in book.events] == ["entry", "entry"]
        assert broker is None or broker.seen == ["ETH", "BTC"]


def test_a_single_trade_never_asks_the_pair_question(tmp_path, monkeypatch):
    ex, fx, g = rig10(tmp_path)
    monkeypatch.setattr(ex, "open_together", lambda *a: (_ for _ in ()).throw(AssertionError("asked")))
    run(ex, top3("SOL"), pair(eth=0.5, btc=0.0))                                                    # one coin each: nothing to open together
    assert sorted(ex.legs) == [E, "9:SOL"]


# ====================================================================== Binance refuses the second order
def refuse_btc_entries(fx, monkeypatch):
    route = fx._route

    def r(m, p, q):
        if (m, p) == ("POST", ORDER) and q.get("symbol") == "BTCUSDT" and q.get("newClientOrderId", "").startswith("E"):
            return httpx.Response(400, json=dict(code=-2019, msg="Margin is insufficient."))
        return route(m, p, q)

    monkeypatch.setattr(fx, "_route", r)


def test_when_binance_refuses_the_second_side_the_first_stays_open_and_a_person_is_told(tmp_path, monkeypatch):
    ex, fx, g = rig10(tmp_path)
    refuse_btc_entries(fx, monkeypatch)
    run(ex, pair())
    assert sorted(ex.legs) == [E] and ex.legs[E]["state"] == "OPEN" and ex.legs[E]["protect"]["S"] == "NEW"
    assert fx.positions == {("ETHUSDT", "LONG"): float(ex.legs[E]["qty"])}                          # not closed by the program
    assert not [q for m, p, q in writes(fx) if p == ORDER and q.get("newClientOrderId", "").startswith("X")]
    h, alert = g.halted(), g.alerts()[E]["text"]
    assert h["source"] == "pair" and "ETH was opened but BTC was not" in alert and "one-sided" in alert and "a person decides" in alert
    assert ex.legs[E]["alert"] == alert and "pair_one_sided" in [e["kind"] for e in ex.book.events]
    assert sorted(ex.book.positions) == [E]


def test_the_one_sided_trade_keeps_its_stop_and_its_time_limit(tmp_path, monkeypatch):
    ex, fx, g = rig10(tmp_path)
    refuse_btc_entries(fx, monkeypatch)
    run(ex, pair())
    run(ex, pair(fresh=False), now=T0 + 24 * H + H / 60)                                            # the 24-hour limit closes it as usual
    assert not ex.legs and not fx.positions and ex.trades[-1]["reason"] == "time" and g.halted()["source"] == "pair"


def test_the_halt_for_a_one_sided_pair_is_not_cleared_by_the_program(tmp_path, monkeypatch):
    from src.live import safety as sf

    ex, fx, g = rig10(tmp_path)
    refuse_btc_entries(fx, monkeypatch)
    run(ex, pair())
    assert "pair" not in sf.SELF_CLEARING
    for i in range(8):
        g.check_reconciliation(sf.Reconciliation(checked_at=(T0 + i * (H / 30)).isoformat()))
    assert g.halted()["source"] == "pair"


# ====================================================================== exits before entries
@pytest.mark.parametrize("order", [("XRP", "SOL"), ("SOL", "XRP")])
def test_a_strategy_that_changes_coins_frees_its_room_before_it_uses_it(tmp_path, order):
    """Top-3 lets go of SOL and takes XRP in the same step. With little room under the total limit the new coin used to be blocked
    whenever the strategy named it before the one it let go of."""
    ex, fx, g = rig10(tmp_path)
    run(ex, top3("SOL"), top3("ADA"))
    arm(tmp_path, symbols=TEN, capital=200.0, max_order=210.0, max_total=140.0)                     # room for two thirds, not for three
    w = {"XRP": 1 / 3, "SOL": 0.0}
    change = proven(9, "Top-3 coins", "4h", {c: w[c] for c in order}, {c: atr(c) for c in order}, T0, {"SOL": 1 / 3, "XRP": 0.0})
    hold = top3("ADA")
    ex.step(T0 + 5 * H, [change, hold], PX, {}, prices_ok=True)
    assert sorted(ex.legs) == ["9:ADA", "9:XRP"] and not blocked(ex) and ex.trades[-1]["coin"] == "SOL" and ex.trades[-1]["reason"] == "signal"


def test_a_switch_from_one_coin_to_the_other_sells_first(tmp_path):
    """Dual momentum holds BTC or ETH, never both. Its switch sells the old coin before it buys the new one, in whatever order it names them."""
    ex, fx, g = rig10(tmp_path)
    ex.step(T0, [proven(6, "Dual momentum", "1d", {"ETH": 0.0, "BTC": 1.0}, {"ETH": atr("ETH"), "BTC": atr("BTC")}, T0)], PX, {}, prices_ok=True)
    assert sorted(ex.legs) == ["6:BTC"]
    arm(tmp_path, symbols=TEN, capital=200.0, max_order=210.0, max_total=250.0)                     # room for one such trade, not for two
    switch = proven(6, "Dual momentum", "1d", {"ETH": 1.0, "BTC": 0.0}, {"ETH": atr("ETH"), "BTC": atr("BTC")}, T0, {"ETH": 0.0, "BTC": 1.0})
    n = len(fx.requests)
    ex.step(T0 + 30 * H, [switch], PX, {}, prices_ok=True)
    assert sorted(ex.legs) == ["6:ETH"] and not blocked(ex)
    sent = [(q["symbol"], q["newClientOrderId"][0]) for m, p, q in writes(fx, n) if p == ORDER]
    assert sent == [("BTCUSDT", "X"), ("ETHUSDT", "E")]
