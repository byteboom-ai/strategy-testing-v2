"""What the advisor is told beyond the one trade it is asked about (src/live/context.py). NO NETWORK, no real Claude.

The owner's requirement: Claude is asked only when a trigger asks for it, and then it must know everything the bot knows, not only the
one trade. Proven here: the wider picture (strategy, pair, other trades, account, market) is built from copies, reaches the question,
never stops a question when a part is missing, is not kept in the trigger record, and cannot send or change anything.
"""
import json
from pathlib import Path

import numpy as np
import pandas as pd

from src import strategies
from src.live import claude_advisor as ca
from src.live import context as cx
from src.live import explain
from src.live import manage_indicators as mi
from tests.p6_helpers import go, world6

ROOT = Path(__file__).resolve().parents[1]
NOW = pd.Timestamp("2026-12-30T12:00:30Z")


def trade(key, d=1, entry=100.0, qty="2", sl=95.0, hours=3.0, confirmed=True):
    sid, coin = key.split(":")
    return dict(id=f"E-{sid}-{coin}", key=key, coin=coin, dir=d, qty=qty, entry_price=entry, fill_time=(NOW - pd.Timedelta(hours=hours)).isoformat(),
                sl=sl, stop_confirmed=confirmed)


def candles(period, n=130, start=100.0, step=0.2):
    last = NOW.floor(period) - period                                # the newest COMPLETED candle
    idx = pd.date_range(end=last, periods=n, freq=period)
    close = start + step * np.arange(n) + np.sin(np.arange(n) / 3.0)
    return pd.DataFrame(dict(open=close - 0.1, high=close + 0.5, low=close - 0.5, close=close, volume=1000.0 + 10 * np.arange(n)), index=idx)


def reading(on=True, side="long"):
    return lambda st, coin: dict(on=on, side=side, weight=0.5, checks=[explain.check("MVRV", "1.20", "below 1.5 switches it on", True)],
                                 summary=f"{coin}: the figure is 1.20.", strength=70, candle="2026-12-29T00:00:00+00:00", since="2026-12-20T00:00:00+00:00", error="")


def build(t, trades, **more):
    args = dict(now=NOW, trades=trades, prices={"BTC": 110.0, "ETH": 90.0, "SOL": 50.0}, strategies=strategies.get(), reading=reading(), docs=explain.docs,
                candles_1h={"BTC": candles(mi.HOUR), "ETH": candles(mi.HOUR)}, candles_4h={"BTC": candles(cx.FOUR_HOURS), "ETH": candles(cx.FOUR_HOURS)},
                account=lambda: dict(open_trades=len(trades), loss_today_pct=0.4, daily_loss_limit_pct=2.0), hold_limit_hours=24.0)
    return cx.build(t, **dict(args, **more))


# ====================================================================== the strategy behind the trade
def test_the_advisor_is_told_which_strategy_opened_the_trade_its_rules_and_what_it_reads_now():
    t = trade("7:BTC")
    c = build(t, [t])
    s, st = c["strategy"], next(x for x in strategies.get() if x.id == 7)
    assert s["id"] == 7 and s["name"] == st.name and s["timeframe"] == st.timeframe
    assert s["idea"] and s["entry"] and s["exit"] == explain.docs(st)["exit"]            # the strategy's OWN exit rule, in words
    assert "24 hours" in s["other_exits"] and "stop-loss" in s["other_exits"]
    r = s["reading_now"]
    assert r["signal_on"] is True and r["still_wants_this_trade"] is True and r["checks"][0]["label"] == "MVRV" and r["summary"]
    json.dumps(c)                                                                        # everything in it can go into a question as it is


def test_a_signal_that_has_gone_or_points_the_other_way_is_said_plainly():
    t = trade("7:BTC")
    assert build(t, [t], reading=reading(on=False, side="flat"))["strategy"]["reading_now"]["still_wants_this_trade"] is False
    assert build(t, [t], reading=reading(on=True, side="short"))["strategy"]["reading_now"]["still_wants_this_trade"] is False
    unknown = lambda st, coin: dict(on=None, side=None, checks=[], summary="", strength=None, candle=None, since=None, error="Readings not available")  # noqa: E731
    r = build(t, [t], reading=unknown)["strategy"]["reading_now"]
    assert r["still_wants_this_trade"] is None and r["problem"] == "Readings not available"       # unknown stays unknown, never "no"


# ====================================================================== a hedge is judged as a hedge
def test_one_side_of_a_pair_is_shown_with_the_other_side_and_the_result_of_both():
    eth, btc = trade("10:ETH", d=1, entry=100.0, qty="2"), trade("10:BTC", d=-1, entry=100.0, qty="1")
    other = trade("7:BTC", d=1)
    p = build(eth, [eth, btc, other])["pair"]
    assert [r["strategy_coin"] for r in p["other_side"]] == ["10:BTC"] and p["other_side"][0]["side"] == "short"
    assert p["this_side_unrealized_pnl_usd"] == -20.0 and p["other_side"][0]["unrealized_pnl_usd"] == -10.0 and p["both_sides_unrealized_pnl_usd"] == -30.0
    assert "unhedged" in p["note"] and "ONE side" in p["note"]
    assert build(btc, [eth, btc, other])["pair"]["other_side"][0]["strategy_coin"] == "10:ETH"     # seen from the other side too


def test_an_ordinary_trade_and_a_basket_in_one_direction_are_not_a_pair():
    a, b, c = trade("9:BTC"), trade("9:ETH"), trade("9:SOL")
    out = build(a, [a, b, c])
    assert out["pair"] is None and [r["strategy_coin"] for r in out["other_trades"]] == ["9:ETH", "9:SOL"]
    assert build(a, [a])["pair"] is None and build(a, [a])["other_trades"] == []


def test_a_pair_whose_other_side_has_no_price_gives_no_combined_figure():
    eth, btc = trade("10:ETH"), trade("10:BTC", d=-1)
    p = build(eth, [eth, btc], prices={"ETH": 90.0})["pair"]
    assert p["other_side"][0]["price"] is None and p["both_sides_unrealized_pnl_usd"] is None      # never a sum over a guess


# ====================================================================== the other trades and the account
def test_every_other_open_trade_is_listed_with_its_own_figures():
    a, b = trade("7:BTC"), trade("9:ETH", d=1, entry=100.0, sl=90.0, hours=5.0, confirmed=False)
    row = build(a, [a, b])["other_trades"][0]
    assert row["strategy_coin"] == "9:ETH" and row["side"] == "long" and row["profit"] == -0.1 and row["hours_held"] == 5.0
    assert row["confirmed_stop"] is None                                                 # a stop that is not confirmed is not shown as one
    assert row["strategy"] == next(x for x in strategies.get() if x.id == 9).name


def test_the_account_part_is_what_the_loop_gives_and_a_failure_there_is_only_that_part():
    t = trade("7:BTC")
    assert build(t, [t])["account"] == dict(open_trades=1, loss_today_pct=0.4, daily_loss_limit_pct=2.0)

    def broken():
        raise RuntimeError("state file unreadable")
    out = build(t, [t], account=broken)
    assert out["account"] == dict(unknown="could not be worked out (RuntimeError)") and out["strategy"]["id"] == 7 and "this_coin_4h" in out["market"]


# ====================================================================== the wider market
def test_four_hour_indicators_of_the_coin_and_btc_as_the_lead():
    e = trade("9:ETH")
    m = build(e, [e])["market"]
    assert m["this_coin_4h"]["ready"] and m["this_coin_4h"]["source"] == "production 4h candles, completed only"
    assert m["btc_1h"]["ready"] and m["btc_1h"]["source"] == "production 1h candles, completed only" and m["btc_4h"]["ready"]
    b = trade("7:BTC")
    assert set(build(b, [b])["market"]) == {"note", "this_coin_4h"}                      # BTC is not compared with itself


def test_four_hour_indicators_use_completed_four_hour_candles_only_and_the_hourly_default_is_unchanged():
    df = candles(cx.FOUR_HOURS)
    forming = pd.DataFrame(dict(open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0), index=[df.index[-1] + cx.FOUR_HOURS])
    with_forming = pd.concat([df, forming])
    assert mi.snapshot(with_forming, NOW, period=cx.FOUR_HOURS)["candle"] == df.index[-1].isoformat()   # the forming candle is not used
    assert mi.snapshot(df, NOW + pd.Timedelta(hours=13), period=cx.FOUR_HOURS)["ready"] is False          # too old = not ready
    h = candles(mi.HOUR)
    assert mi.snapshot(h, NOW) == mi.snapshot(h, NOW, period=mi.HOUR) and mi.snapshot(h, NOW)["source"] == "production 1h candles, completed only"
    assert mi.snapshot(None, NOW, period=cx.FOUR_HOURS) == dict(ready=False, why="no candles")


def test_missing_candles_and_an_unknown_strategy_are_said_and_nothing_raises():
    t = trade("77:XRP")
    out = cx.build(t, now=NOW, trades=None, prices=None, strategies=None, reading=None, docs=None)
    assert out["strategy"] == dict(unknown="the strategy of this trade is not in the active list") and out["pair"] is None and out["other_trades"] == []
    assert out["account"] == dict(unknown="not given") and out["market"]["this_coin_4h"] == dict(ready=False, why="no candles")
    assert cx.strategy_id("7:BTC") == 7 and cx.strategy_id("x") is None and cx.strategy_id(None) is None
    bad = build(trade("7:BTC"), [trade("7:BTC")], reading=lambda st, coin: 1 / 0)
    assert bad["strategy"] == dict(unknown="could not be worked out (ZeroDivisionError)") and bad["market"]["this_coin_4h"]["ready"]


# ====================================================================== it reaches the question, through the real loop
def test_a_question_asked_by_the_running_bot_carries_the_wider_picture(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"), second_trade=True)
    go(w, price=45500)
    req = w.said.asked[0]
    c = req["picture"]["context"]
    assert set(c) == {"strategy", "pair", "other_trades", "account", "market"}
    assert [r["strategy_coin"] for r in c["other_trades"]] == [k for k in ("1:BTC", "2:BTC") if k != req["picture"]["position"]["strategy_coin"]]
    assert c["account"]["open_trades"] == 2 and c["account"]["daily_loss_limit_pct"] == 2.0 and c["account"]["halted"] is False
    doc = json.loads(ca.question(req))
    assert doc["context"] == json.loads(json.dumps(c, default=str)) and doc["trade"] and doc["rules"]       # the model reads it, beside what it read before


def test_the_wider_picture_is_worked_out_for_a_question_only_and_is_not_kept_in_the_trigger_record(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"))
    calls = []
    real = w.m._advisor_context
    w.m._advisor_context = lambda t, now: calls.append(t["id"]) or real(t, now)
    w.cycle()
    w.cycle()
    assert calls == []                                                                   # no trigger, no question: nothing is worked out
    go(w, price=45500)
    assert len(calls) == len(w.said.asked) == 1
    kept = [json.loads(line) for f in (tmp_path / "state").glob("*.jsonl") for line in f.read_text(encoding="utf-8").splitlines() if '"kind": "trigger"' in line or '"kind":"trigger"' in line]
    assert kept and all("context" not in (r.get("picture") or {}) for r in kept)


def test_a_wider_picture_that_fails_never_stops_the_question(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"))

    def broken(t, now):
        raise RuntimeError("boom")
    w.m._advisor_context = broken
    go(w, price=45500)
    assert len(w.said.asked) == 1 and w.said.asked[0]["picture"]["context"] == dict(unknown="could not be worked out (RuntimeError)")
    assert any("wider picture" in x for x in w.manager.warnings) and not w.m.manage_error
    assert json.loads(ca.question(dict(picture={})))["context"] == dict(unknown="not given")


# ====================================================================== the model is told how to read it, and it cannot act
def test_the_instructions_explain_every_part_and_the_one_sided_exit_of_a_pair():
    for part in ('"context.strategy"', '"context.pair"', '"context.other_trades"', '"context.account"', '"context.market"'):
        assert part in ca.SYSTEM
    assert "still_wants_this_trade" in ca.SYSTEM and "unhedged" in ca.SYSTEM and "both_sides_unrealized_pnl_usd" in ca.SYSTEM
    from src.live import claude_code_advisor as cc
    assert cc.SYSTEM is ca.SYSTEM and cc.question is ca.question                         # both doors ask the same question


def test_the_context_file_only_reads_and_the_loop_is_its_only_user():
    text = (ROOT / "src/live/context.py").read_text(encoding="utf-8")
    code = "\n".join(line.split("#")[0] for line in text.split('"""', 2)[2].splitlines())
    for word in ("import requests", "httpx", "DemoClient", "open(", "write", "replace_stop", "close_by", "place_", "cancel", "signed(", "subprocess", "environ"):
        assert word not in code, word
    assert [line for line in text.splitlines() if line.startswith(("import ", "from "))] == ["from __future__ import annotations", "import pandas as pd", "from . import manage_indicators as mi"]
    users = sorted(p.name for p in (ROOT / "src").rglob("*.py") if "context.build(" in p.read_text(encoding="utf-8"))
    assert users == ["monitor.py"]
    mon = (ROOT / "src/live/monitor.py").read_text(encoding="utf-8")
    body = mon.split("def _advisor_context", 1)[1].split("\n    def ", 1)[0].split('"""', 2)[2]      # the code, without its description
    for word in ("replace_stop", "close_by", ".halt(", "send", "append(", ".save("):
        assert word not in body, word
