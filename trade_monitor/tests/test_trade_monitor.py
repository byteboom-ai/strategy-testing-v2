"""The trade monitor on made-up records and a Discord that only exists in the test. No network, no exchange, no Claude, no order."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from trade_monitor import __main__ as cli
from trade_monitor import collect, config, discord, report, service, store, story, util
from trade_monitor.config import Webhook
from trade_monitor.tests.fake_v2 import HOOK, FakeV2, Rig, embed, iso, ms, table, text, timeline

NO_LINK = discord.Outcome(discord.LATER, "no connection to Discord (ConnectionRefusedError)")
FOLDER = Path(config.__file__).parent


@pytest.fixture
def rig(tmp_path):
    made = []

    def make(*a, **k):
        made.append(Rig(tmp_path, *a, **k))
        return made[-1]
    yield make
    for r in made:
        r.stop()


def whole_story(r):
    """The user's example: opened 12:00, HOLD, HOLD with new prices, a rejected answer, a failed one, HOLD not carried out, CLOSE at 14:35."""
    v = r.v2
    t = v.open()
    r.at(1)
    v.trigger(t, 1, 20, "sharp_pullback")
    v.ask(t, 1, 20)
    v.answer(t, 1, 20.2, "HOLD")
    v.acted(t, 1, 20.3, "HOLD", result="kept", stop_from="49000", target_from=52_000.0, atr=333.3)
    r.at(21)
    v.hold(t, 2, 50, 50_000.0, 53_000.0, "49000", 52_000.0)
    r.at(51)
    v.trigger(t, 3, 70, "momentum_weakening")
    v.ask(t, 3, 70)
    v.answer(t, 3, 70.2, "HOLD", outcome="rejected", code="names_a_price", why="the answer names a price", reason="Move it to 51000.")
    v.trigger(t, 4, 90, "near_target")
    v.ask(t, 4, 90)
    v.answer(t, 4, 91, None, outcome="failed", code="timeout", why="no answer after 60 seconds", reason="")
    v.trigger(t, 5, 110, "unusual_volatility")
    v.ask(t, 5, 110)
    v.answer(t, 5, 110.2, "HOLD")
    v.acted(t, 5, 110.3, "HOLD", done=False, result="not_done", code="no_price", why="the demo price could not be read at this moment", start=False)
    r.at(120)
    v.trigger(t, 6, 155, dict(type="milestone", milestone="M2"), "momentum_weakening")
    v.ask(t, 6, 155)
    v.answer(t, 6, 155.2, "EXIT", reason="The upward move has ended.")
    v.close(t, 155.4, 51_000.0, reason="ai", by="bot market order", fees=0.081, funding=-0.004, checked=170)
    v.acted(t, 6, 155.4, "EXIT", result="closed", stop_from="50000")
    return t


# ====================================================================== the life of a trade
def test_an_open_trade_is_collected_in_silence(rig):
    r = rig()
    t = r.v2.open()
    r.at(1, rounds=3)
    r.v2.hold(t, 1, 30, 49_800.0, 52_800.0, "49000", 52_000.0)
    r.at(31, rounds=3)
    row = r.store.trade("DEMO", t)
    assert (row["status"], row["key"], r.discord.calls, r.store.counts()) == ("open", "9:BTC", 0, {})
    kept = r.store.records("DEMO", t)
    assert {k: len(v) for k, v in kept.items()} == dict(opened=1, order=3, stop_move=1, target_move=1, trigger=1, ask=1, decision=1, action_start=1, action=1)


def test_one_trade_one_message_with_its_whole_story(rig):
    r = rig()
    t = whole_story(r)
    r.at(156, rounds=1)
    assert r.discord.calls == 0                                                 # just closed: the last records may still be on their way
    r.at(158, rounds=5)
    assert r.discord.ids() == [t] and r.discord.calls == 1 and r.status(t) == "sent"
    m, file = r.discord.got[0]
    e = embed(m)
    assert e["color"] == report.GREEN and e["title"] == "TRADE COMPLETED  ·  PROFIT" and m["allowed_mentions"] == dict(parse=[])
    assert e["description"].split("\n") == ["# +$1.92", "**BTCUSDT · LONG · BINANCE DEMO**", "Strategy: Top-3 coins (cross-sectional momentum)",
                                            "Closed because: **AI CLOSE: Claude said CLOSE and the bot closed it** (market order of the bot)"]
    assert table(m, "Opening") == {"Entry price": "50,000.00", "Quantity": "0.002", "Position size": "$100.00", "Leverage": "1x", "Date": "31 Dec 2026", "Time (UTC)": "12:00:00"}
    assert table(m, "Closing") == {"Exit price": "51,000.00", "Date": "31 Dec 2026", "Time (UTC)": "14:35:24", "Holding time": "2h 35m"}
    assert table(m, "Stop-loss and take-profit") == {"Initial SL": "49,000.00", "Final SL": "50,000.00", "Initial TP": "52,000.00", "Final TP": "53,000.00"}
    assert table(m, "Result") == {"Gross PnL": "+$2.00", "Trading fees": "-$0.08", "Funding": "-$0.0040", "Net realized PnL": "+$1.92", "Net PnL %": "+1.92%"}
    assert table(m, "Claude AI activity") == {
        "Total Claude calls": "6", "HOLD": "4", "CLOSE": "1", "MOVE SL": "0", "No answer": "1", "Answers accepted": "4", "Answers rejected": "1",
        "SL/TP updates planned": "1", "SL updates executed": "1", "TP updates executed": "1", "Closings executed": "1", "Failed actions": "1"}
    lines = [re.sub(r"\.? Its reason: .*|\. The (trade|bot) .*", "", x) for x in timeline(m)]
    assert lines == [
        "`12:00` Trade opened: LONG at 50,000.00 with SL 49,000.00 and TP 52,000.00",
        "`12:20` Claude called (sharp pullback): HOLD, SL and TP kept (new ones would not have been better)",
        "`12:50` Claude called (+2% profit): HOLD",
        "`12:50` Moved SL 49,000.00 → 50,000.00, TP 52,000.00 → 53,000.00 (after Claude's HOLD)",
        "`13:10` Claude called (momentum weakening): HOLD, not used (the answer names a price)",
        "`13:30` Claude called (close to the take-profit): no answer (time limit)",
        "`13:50` Claude called (unusual volatility): HOLD",
        "`13:50` New SL/TP not set: the demo price could not be read at this moment",
        "`14:35` Claude called (+2% profit and momentum weakening): CLOSE",
        "`14:35` Trade closed at 51,000.00: AI CLOSE: Claude said CLOSE and the bot closed it (market order of the bot)"]
    assert 'Its reason: "The upward move has ended."' in text(m) and e["fields"][-1]["value"] == "**+$1.92** (+1.92%)" and file is None
    assert e["footer"]["text"] == f"Trade ID {t} · Figures: Binance's own fills and fees of this trade"


def test_claude_never_called_means_zero_calls(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.trigger(t, 1, 10, "near_stop")                                         # a trigger alone is not a call
    r.v2.log("decisions.jsonl", dict(id=f"{t}:T1:D1", kind="decision", trigger=f"{t}:T1", attempt=1, trade=t, time=iso(10), mode="real", outcome="skipped",
                                     code="budget", why="the daily budget is used up", decision=None, trigger_reasons=["near_stop"]))
    r.v2.ask(t, 2, 11, mode="mock")                                             # the bot's own test advisor is not Claude
    r.v2.answer(t, 2, 11, "HOLD", mode="mock")
    r.v2.close(t, 30, 49_000.0)
    r.at(32, rounds=2)
    m, _ = r.discord.got[0]
    assert table(m, "Claude AI activity") == {"Total Claude calls": "0", "Not asked (limit)": "1"} and "Claude was never called for this trade." in text(m)
    assert embed(m)["color"] == report.RED and embed(m)["title"].endswith("LOSS") and "# -$2.08" in embed(m)["description"] and "Stop-loss (SL) reached" in text(m)
    assert "`12:10` Claude not asked (close to the stop-loss): daily budget used up" in timeline(m)


def test_a_suggestion_is_not_an_executed_change(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.ask(t, 1, 10)
    r.v2.answer(t, 1, 10, "UPDATE_STOP_LOSS", stop=49_500.0)
    r.v2.acted(t, 1, 10, "UPDATE_STOP_LOSS", done=False, result="failed", code="replace_failed", why="the old stop stayed", stop_from="49000", stop_to=49_500.0)
    r.v2.ask(t, 2, 20)
    r.v2.answer(t, 2, 20, "EXIT")
    r.v2.acted(t, 2, 20, "EXIT", done=False, result="not_done", code="exit_too_early", why="the trade is 0.33 hours old", start=False)
    r.v2.close(t, 40, 52_000.0, reason="tp", by="bot market order")
    r.at(42)
    m, _ = r.discord.got[0]
    a = table(m, "Claude AI activity")
    assert (a["MOVE SL"], a["CLOSE"], a["SL/TP updates planned"], a["SL updates executed"], a["Closings executed"], a["Failed actions"]) == ("1", "1", "1", "0", "0", "2")
    assert table(m, "Stop-loss and take-profit")["Final SL"] == "49,000.00" and "Take-profit (TP) reached" in text(m)
    assert any("Closing not carried out: the trade is 0.33 hours old" in x for x in timeline(m)) and any("MOVE SL to 49,500.00" in x for x in timeline(m))


def test_every_price_change_is_kept_even_when_the_bots_list_is_gone(rig):
    """The closed trade does not hold its stop moves. After a time without the monitor they come from the order journal and the action log."""
    r = rig()
    t = r.v2.open(d=-1, entry=50_000.0, sl=51_000.0, tp=48_000.0)
    r.at(1)
    r.stop()
    r.v2.hold(t, 1, 60, 50_200.0, 47_000.0, "51000", 48_000.0)
    r.v2.hold(t, 2, 90, 49_500.0, 46_500.0, "50200", 47_000.0)
    r.v2.close(t, 100, 49_500.0)
    r.minute = 200
    r.start()
    r.at(201)
    m, _ = r.discord.got[0]
    assert table(m, "Stop-loss and take-profit") == {"Initial SL": "51,000.00", "Final SL": "49,500.00", "Initial TP": "48,000.00", "Final TP": "46,500.00"}
    moved = [x for x in timeline(m) if "Moved" in x]
    assert len(moved) == 2 and "SL 51,000.00 → 50,200.00, TP 48,000.00 → 47,000.00" in moved[0] and "SL 50,200.00 → 49,500.00, TP 47,000.00 → 46,500.00" in moved[1]
    assert "· SHORT ·" in text(m) and table(m, "Result")["Gross PnL"] == "+$1.00"


# ====================================================================== several trades, three environments
def test_several_trades_at_the_same_time_are_kept_apart(rig):
    r = rig()
    a, b, c = r.v2.open(9, "BTC"), r.v2.open(1, "ETH", -1, entry=3000.0, sl=3100.0, tp=2800.0, qty=0.03), r.v2.open(3, "BTC")
    r.at(1)
    r.v2.ask(b, 1, 10)
    r.v2.answer(b, 1, 10, "HOLD")
    r.v2.move(c, 20, stop=49_500.0)
    r.v2.close(b, 30, 3100.0)
    r.at(32, rounds=3)
    assert r.discord.ids() == [b] and {r.store.trade("DEMO", x)["status"] for x in (a, c)} == {"open"}
    r.v2.close(a, 40, 52_000.0, reason="tp")
    r.v2.close(c, 40, 49_500.0)
    r.at(42, rounds=6)
    assert sorted(r.discord.ids()[1:]) == sorted([a, c]) and len(r.discord.got) == 3
    by = dict(zip(r.discord.ids(), (m for m, _ in r.discord.got)))
    assert [table(by[x], "Claude AI activity")["Total Claude calls"] for x in (a, b, c)] == ["0", "1", "0"]
    assert [table(by[x], "Stop-loss and take-profit")["Final SL"] for x in (a, b, c)] == ["49,000.00", "3,100.00", "49,500.00"]
    assert "Moved" not in text(by[a]) and "ETHUSDT · SHORT" in text(by[b])


def test_the_same_strategy_and_coin_twice_are_two_trades(rig):
    r = rig()
    a = r.v2.open()
    r.at(1)
    r.v2.close(a, 10, 49_000.0)
    r.at(12)
    b = r.v2.open(minute=65)
    r.at(66)
    r.v2.close(b, 100, 52_000.0, reason="tp")
    r.at(102)
    assert r.discord.ids() == [a, b] and a != b and "PROFIT" in embed(r.discord.got[1][0])["title"]


def test_demo_and_live_are_separate(rig, tmp_path):
    r = rig(report=("DEMO", "LIVE"))
    live = FakeV2(tmp_path / "state_v2", "live_exec")
    d, x = r.v2.open(1, "BTC"), live.open(1, "BTC")
    r.at(1)
    assert {e: r.store.ids(e) for e in config.ENVIRONMENTS} == dict(DEMO={d}, LIVE={x}) and d == x
    live.ask(x, 1, 5)
    live.answer(x, 1, 5, "HOLD")
    r.v2.close(d, 30, 52_000.0, reason="tp")
    live.close(x, 30, 49_000.0)
    r.at(32, rounds=6)
    got = {embed(m)["description"].split("\n")[1].split(" · ")[2].strip("*"): m for m, _ in r.discord.got}
    assert set(got) == {"BINANCE DEMO", "LIVE"} and len(r.discord.got) == 2
    assert [table(got[k], "Result")["Net realized PnL"] for k in ("BINANCE DEMO", "LIVE")] == ["+$3.92", "-$2.08"]
    assert [table(got[k], "Claude AI activity")["Total Claude calls"] for k in ("BINANCE DEMO", "LIVE")] == ["0", "1"]


def test_the_old_simulated_trades_are_not_read_and_what_is_left_of_them_is_not_shown(rig, capsys, monkeypatch):
    """Until 31 December 2026 Version 2 also kept simulated ("paper") trades in live_state.json, and this monitor collected them."""
    r = rig()
    r.v2._put(r.v2.dir / "live_state.json", dict(closed=[], positions={"1:BTC": dict(key="1:BTC", sid=1, coin="BTC", dir=1, entry_time=iso(0), entry_price=50_000.0,
                                                                                     entry_key="1:BTC:1:2026-12-31T12:00:00+00:00")}))
    old_open, old_closed = "P-2-BTC-L-26123008", "P-1-BTC-L-26123008"                       # rows that an earlier monitor stored
    r.store.saw_open("PAPER", old_open, "2:BTC", ms(0))
    r.store.saw_open("PAPER", old_closed, "1:BTC", ms(0))
    r.store.saw_closed("PAPER", old_closed, "1:BTC", ms(0), ms(0))
    t = r.v2.open()
    r.at(1, rounds=2)
    r.v2.close(t, 30, 51_000.0)
    r.at(40, rounds=3)
    assert r.store.ids("PAPER") == {old_open, old_closed} and r.discord.ids() == [t] and r.store.counts() == dict(sent=1) and not r.store.unreported()
    for args in (["status"], ["preview", old_closed], ["resend", old_closed]):
        monkeypatch.setattr(cli, "load", lambda: r.cfg)
        assert cli.main(args) == (0 if args == ["status"] else 1)
    shown = capsys.readouterr()
    assert "PAPER" not in shown.out and "BINANCE DEMO        : 0 open, 1 closed" in shown.out and "muted" not in shown.out and r.discord.calls == 1


# ====================================================================== closing, holding time, money
@pytest.mark.parametrize("minutes, shown", [(0.5, "30s"), (59.99, "59m"), (155, "2h 35m"), (24 * 60 + 61, "1d 1h 1m")])
def test_the_holding_time_is_from_fill_to_fill(rig, minutes, shown):
    r = rig()
    t = r.v2.open(minute=3)
    r.at(4)
    r.v2.close(t, 3 + minutes, 51_000.0, checked=3 + minutes + 90)
    r.at(3 + minutes + 2)
    assert table(r.discord.got[0][0], "Closing")["Holding time"] == shown


def test_the_money_is_version_2s_own_from_binances_fills(rig):
    """Never worked out again from prices: a partly filled exit, fees in another coin or funding would make that wrong."""
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 50, 51_000.0, gross=1.7311, fees=0.0912, funding=-0.0021, net_pnl=1.6378, closings=[dict(id="X1", qty=0.001, px=50_900.0, ms=ms(49)), dict(id="X2", qty=0.001, px=51_100.0, ms=ms(50))])
    r.at(52)
    m, _ = r.discord.got[0]
    assert table(m, "Result") == {"Gross PnL": "+$1.73", "Trading fees": "-$0.09", "Funding": "-$0.0021", "Net realized PnL": "+$1.64", "Net PnL %": "+1.64%"}
    assert "`12:49` Part closed: 0.001 at 50,900.00" in timeline(m)


def test_money_that_is_not_known_is_never_shown_as_zero(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 50, 51_000.0)
    r.v2.trades[-1].update(exit_price=None, gross_pnl=None, net_pnl=None, fees=None, funding=None, pnl_source="unavailable", reason="unexplained", closed_by="unknown")
    r.v2.save()
    r.at(52)
    m, _ = r.discord.got[0]
    assert set(table(m, "Result").values()) == {"n/a"} and embed(m)["color"] == report.GREY and "RESULT NOT KNOWN" in text(m) and "PnL not known" in text(m)
    assert "Gone from Binance without an order that explains all of it" in text(m)


def test_a_correction_checked_against_the_exchange_is_used(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2._put(r.v2.exec / "corrections.json", dict(corrections=[dict(match=dict(trade_id=t), set=dict(net_pnl=-3.5), note="read again from Binance")]))
    r.v2.close(t, 50, 51_000.0)
    r.at(52)
    assert table(r.discord.got[0][0], "Result")["Net realized PnL"] == "-$3.50" and "read again from Binance" in text(r.discord.got[0][0])


def test_the_report_waits_for_the_last_funding_payment(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 61, 51_000.0, checked=58)                                     # over 13:00, and Version 2 has read the funding until 12:58
    r.at(64, rounds=2)
    assert r.discord.calls == 0
    r.v2.trades[-1].update(funding=-0.5, net_pnl=1.42)
    r.v2.funding["checked_until"] = ms(66)
    r.v2.save()
    r.at(67)
    assert table(r.discord.got[0][0], "Result")["Net realized PnL"] == "+$1.42" and "funding payment may" not in text(r.discord.got[0][0])


def test_the_report_does_not_wait_for_ever(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.ask(t, 1, 60)                                                          # its answer never comes
    r.v2.close(t, 61, 51_000.0, checked=58)
    r.at(62)
    r.at(85)
    assert r.discord.calls == 0
    r.at(93)
    m, _ = r.discord.got[0]
    assert "A last funding payment may still be missing" in text(m) and table(m, "Claude AI activity")["No answer"] == "1" and "no answer was recorded" in text(m)


def test_the_answer_that_is_written_after_the_closing_is_in_the_report(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.ask(t, 1, 29.9)
    r.v2.close(t, 30, 49_000.0)
    r.at(32)
    assert r.discord.calls == 0
    r.v2.answer(t, 1, 32, "HOLD", outcome="rejected", code="trade_closed", why="the trade is no longer open")
    r.at(33)
    assert any("HOLD, not used (the trade had already closed)" in x for x in timeline(r.discord.got[0][0]))


# ====================================================================== exactly one report, restarts, Discord away
def test_a_report_is_sent_once_however_often_the_monitor_looks_or_starts(rig):
    r = rig()
    t = whole_story(r)
    r.at(158, rounds=10)
    for _ in range(3):
        r.restart()
        r.v2.trades[-1]["funding_final"] = True                                 # Version 2 still writes into the record of a closed trade
        r.v2.save()
        r.at(r.minute + 30, rounds=3)
    assert r.discord.calls == 1 and r.discord.ids() == [t]


def test_two_monitors_cannot_work_on_the_same_data(tmp_path):
    one = service.OnlyOne(tmp_path)
    with pytest.raises(service.AlreadyRunning):
        service.OnlyOne(tmp_path)
    one.release()
    service.OnlyOne(tmp_path).release()


def test_only_one_can_claim_a_report(tmp_path):
    a, b = store.Store(tmp_path), store.Store(tmp_path)
    assert a.add_report("DEMO", "E-1", "pending", 1, 1, {}) and not b.add_report("DEMO", "E-1", "pending", 1, 1, {})
    assert a.claim("DEMO", "E-1") and not b.claim("DEMO", "E-1") and not a.claim("DEMO", "E-1")
    a.close(), b.close()


def test_the_history_survives_a_restart_and_what_happened_meanwhile_is_found(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    r.v2.hold(t, 1, 10, 49_500.0, 52_500.0, "49000", 52_000.0)
    r.at(11)
    r.stop()
    r.v2.hold(t, 2, 40, 50_100.0, 53_100.0, "49500", 52_500.0)                  # while the monitor is off
    missed = r.v2.open(3, "SOL", minute=45, entry=200.0, sl=190.0, tp=220.0, qty=0.5)
    r.v2.close(missed, 70, 220.0, reason="tp", checked=80)                      # opened AND closed while it is off
    r.minute = 90
    r.start()
    r.at(91, rounds=3)
    assert r.discord.ids() == [missed]
    r.v2.close(t, 100, 50_100.0)
    r.at(102, rounds=2)
    m = r.discord.got[1][0]
    assert r.discord.ids() == [missed, t] and table(m, "Claude AI activity")["Total Claude calls"] == "2" and sum("Moved" in x for x in timeline(m)) == 2


def test_trades_from_before_the_first_start_are_not_sent(rig, tmp_path):
    v = FakeV2(tmp_path / "state_v2")
    old, still_open = v.open(1, "BTC", minute=-300), v.open(3, "ETH", minute=-200)
    v.hold(still_open, 1, -100, 49_500.0, 52_500.0, "49000", 52_000.0)
    v.close(old, -120, 51_000.0)
    r = Rig.__new__(Rig)
    saved = (dict(v.legs), list(v.trades), list(v.journal))
    r.__init__(tmp_path, start=0)
    r.v2.legs, r.v2.trades, r.v2.journal = saved
    r.v2.save()
    r.at(1, rounds=5)
    assert r.discord.calls == 0 and r.status(old) == "old"
    r.v2.close(still_open, 30, 52_500.0, reason="tp")                            # open at the first start: reported, with what happened before it
    r.at(32, rounds=2)
    m, _ = r.discord.got[0]
    assert r.discord.ids() == [still_open] and any("Moved SL 49,000.00 → 49,500.00" in x for x in timeline(m))
    r.stop()


def test_more_trades_closed_in_a_downtime_than_the_file_holds(rig):
    r = rig()
    r.at(-9)
    r.stop()
    ids = []
    for i in range(310):
        ids.append(r.v2.open(9, "BTC", minute=60 * i))
        r.v2.close(ids[-1], 60 * i + 30, 51_000.0)
    r.v2.database(r.v2.trades)
    r.minute = 60 * 320
    r.start()
    assert r.store.ids("DEMO", "closed") == set(ids) and len(r.v2.trades[-300:]) == 300
    before = (r.v2.exec / "trades.db").read_bytes()
    r.at(r.minute + 1)
    assert (r.v2.exec / "trades.db").read_bytes() == before and len(r.store.pending()) >= 308


def test_discord_down_for_an_hour_then_every_report_once(rig):
    r = rig(*[NO_LINK] * 100)
    a, b = r.v2.open(9, "BTC"), r.v2.open(3, "ETH")
    r.at(1)
    r.v2.close(a, 10, 49_000.0)
    r.v2.close(b, 11, 52_000.0, reason="tp")
    for m in range(13, 73):
        r.at(m)
    assert r.discord.got == [] and 5 < r.discord.calls < 20 and {r.status(a), r.status(b)} == {"pending"}          # waits get longer: not hammered
    r.restart()                                                                 # and a restart in the middle of it
    r.discord.answers.clear()                                                   # Discord is back
    for m in range(73, 90):
        r.at(m, rounds=2)
    assert r.discord.ids() == [a, b] and {r.status(a), r.status(b)} == {"sent"}


def test_too_many_requests_waits_as_long_as_discord_says(rig):
    r = rig(discord.Outcome(discord.LATER, "slow down", wait_s=300.0))
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 10, 49_000.0)
    r.at(12)
    r.at(16)
    assert r.discord.calls == 1
    r.at(18)
    assert r.discord.ids() == [t]


@pytest.mark.parametrize("answer", [discord.Outcome(discord.UNSURE, "sent, but Discord's answer did not arrive (TimeoutError)"), RuntimeError("?")])
def test_a_message_that_may_have_arrived_is_not_sent_again(rig, answer):
    r = rig(answer)
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 10, 49_000.0)
    r.at(12, rounds=5)
    r.restart()
    r.at(60, rounds=5)
    assert r.discord.calls == 1 and r.status(t) == "unconfirmed"


def test_the_program_ends_while_a_report_is_being_sent(rig):
    r = rig(KeyboardInterrupt())                                                # stands for a crash between "sending" and the answer
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 10, 49_000.0)
    with pytest.raises(KeyboardInterrupt):
        r.at(12)
    assert r.status(t) == "sending"
    r.restart()
    r.at(60, rounds=5)
    assert r.discord.calls == 1 and r.status(t) == "unconfirmed"


def test_a_webhook_that_is_gone_stops_the_sending_and_keeps_the_reports(rig):
    r = rig(discord.Outcome(discord.CLOSED, "the webhook does not exist or its token is wrong (HTTP 404)"))
    t = r.v2.open()
    r.at(1)
    r.v2.close(t, 10, 49_000.0)
    r.at(12, rounds=9)
    assert r.discord.calls == 1 and r.status(t) == "pending"
    r.restart()                                                                 # with the setting put right
    r.at(60)
    assert r.discord.ids() == [t]


def test_without_a_webhook_everything_is_collected_and_waits(rig):
    r = rig(webhook=False)
    t = whole_story(r)
    r.at(158, rounds=5)
    assert r.discord.calls == 0 and r.status(t) == "pending"
    r.cfg = config.Config(r.cfg.state_dir, r.cfg.data_dir, r.cfg.report, 10.0, Webhook.parse(HOOK))
    r.restart()
    r.at(200)
    assert r.discord.ids() == [t]


def test_content_discord_refuses_does_not_hold_up_the_others(rig):
    r = rig(discord.Outcome(discord.REFUSED, "HTTP 400"))
    a, b = r.v2.open(9, "BTC"), r.v2.open(3, "ETH")
    r.at(1)
    r.v2.close(a, 10, 49_000.0)
    r.v2.close(b, 11, 49_000.0)
    r.at(13, rounds=3)
    assert r.status(a) == "failed" and r.discord.ids() == [b]


# ====================================================================== the records are only read, and damaged ones do no harm
def test_nothing_of_version_2_is_changed(rig):
    r = rig()
    whole_story(r)
    r.v2.database(r.v2.trades)
    files = lambda: {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in r.v2.dir.rglob("*") if p.is_file()}  # noqa: E731
    before = files()
    r.at(158, rounds=5)
    r.restart()
    r.at(200, rounds=3)
    assert files() == before and r.discord.calls == 1


def test_half_a_line_is_read_when_it_is_whole(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    line = json.dumps(dict(id=f"{t}:T1:A1", kind="ask", trigger=f"{t}:T1", attempt=1, trade=t, time=iso(5), mode="real")).encode()
    r.v2.log("decisions.jsonl", raw=b"\x00broken{\n" + line[:40])
    r.at(6)
    assert "ask" not in r.store.records("DEMO", t)
    r.v2.log("decisions.jsonl", raw=line[40:] + b"\n")
    r.at(7, rounds=3)
    assert len(r.store.records("DEMO", t)["ask"]) == 1


def test_a_log_that_starts_again_is_read_from_its_beginning(tmp_path):
    p = tmp_path / "x.jsonl"
    p.write_bytes(b'{"id":"a"}\n{"id":"b"}\n')
    recs, offset, head, more = collect.new_lines(p, 0, b"")
    assert [x["id"] for x in recs] == ["a", "b"] and not more and collect.new_lines(p, offset, head)[0] == []
    p.write_bytes(b'{"id":"c"}\n{"id":"d"}\n{"id":"e"}\n')
    assert [x["id"] for x in collect.new_lines(p, offset, head)[0]] == ["c", "d", "e"]


def test_a_file_that_cannot_be_read_now_is_read_later(rig):
    r = rig()
    t = r.v2.open()
    r.at(1)
    good = (r.v2.exec / "exec_legs.json").read_bytes()
    (r.v2.exec / "exec_legs.json").write_bytes(good[:50])
    r.at(2)
    assert r.store.trade("DEMO", t)["status"] == "open" and "cannot be read" in r.service.collector.source("DEMO").legs.problem
    r.v2.close(t, 10, 49_000.0)
    r.at(12)
    assert r.discord.ids() == [t]


def test_a_look_that_fails_in_the_middle_is_repeated_whole(rig, monkeypatch):
    r = rig()
    t = r.v2.open()
    real = store.Store.saw_open
    monkeypatch.setattr(store.Store, "saw_open", lambda *a: (_ for _ in ()).throw(OSError("disk full")))
    r.at(1)
    assert r.store.trade("DEMO", t) is None
    monkeypatch.setattr(store.Store, "saw_open", real)
    r.at(2)
    assert r.store.trade("DEMO", t)["status"] == "open" and set(r.store.records("DEMO", t)) == {"opened", "order"}


def test_only_version_2s_folder_is_read(rig):
    r = rig()
    t = r.v2.open()
    r.v2._put(r.v2.dir / "V2_INSTANCE.json", dict(instance="v1"))
    r.at(1)
    assert r.store.trade("DEMO", t) is None and "is not Version 2's state folder" in r.service.collector.problem


def test_a_planned_entry_is_not_a_trade(rig):
    r = rig()
    t = r.v2.open()
    r.v2.legs["9:BTC"].update(state="PLANNED", entry_price=None)
    r.v2.save()
    r.at(1)
    assert r.store.trade("DEMO", t) is None


# ====================================================================== the message fits, whatever the trade did
def busy(r, calls, reason="It is *very* strong_ and `clear`. " * 8):
    t = r.v2.open()
    r.at(1)
    sl, tp = 49_000.0, 52_000.0
    for n in range(1, calls + 1):
        r.v2.trigger(t, n, 20 * n, "momentum_weakening")
        r.v2.ask(t, n, 20 * n)
        r.v2.answer(t, n, 20 * n + 0.1, "HOLD", reason=reason)
        r.v2.move(t, 20 * n + 0.2, sl + 10, tp + 10)
        r.v2.acted(t, n, 20 * n + 0.2, "HOLD", stop_from=str(sl), stop_to=sl + 10, target_from=tp, target_to=tp + 10, atr=333.3)
        sl, tp = sl + 10, tp + 10
    r.v2.close(t, 20 * calls + 10, sl, checked=20 * calls + 90)
    r.at(20 * calls + 12, rounds=2)
    return r.discord.got[0]


@pytest.mark.parametrize("calls", [3, 12, 40, 150])
def test_a_long_trade_is_still_one_message_within_discords_limits(rig, calls):
    r = rig()
    m, file = busy(r, calls)
    e = embed(m)
    assert r.discord.calls == 1 and len(m["embeds"]) == 1 and len(e["fields"]) <= 25
    assert all(0 < report.size(f["name"]) <= 256 and 0 < report.size(f["value"]) <= 1024 for f in e["fields"]) and report.size(e["description"]) <= 4096
    total = sum(report.size(x) for x in [e["title"], e["description"], e["footer"]["text"]] + [f[k] for f in e["fields"] for k in ("name", "value")])
    assert total <= 6000
    lines = timeline(m)
    assert "Trade opened" in lines[0] + lines[1] and "Trade closed" in lines[-1]
    assert table(m, "Claude AI activity")["Total Claude calls"] == str(calls) == table(m, "Claude AI activity")["SL updates executed"]
    if calls >= 12:                                                             # nothing is lost: the complete story goes along in the same message
        name, body = file
        assert name.endswith(".txt") and body.count("Claude called") == calls == body.count("Moved SL") and "It is *very* strong_" in body


def test_text_of_claude_is_shown_as_text(rig):
    r = rig()
    m, _ = busy(r, 1, reason="**Buy** @everyone <@123> [x](http://e.x) `code`")
    assert r"\*\*Buy\*\* @everyone \<@123\> \[x\](http://e.x) \`code\`" in text(m) and m["allowed_mentions"] == dict(parse=[])


# ====================================================================== the delivery itself, against a web server inside the test
class Server:
    def __init__(self, status=200, body=b'{"id":"42"}', headers=(), drop=False):
        self.seen, outer = [], self

        class H(BaseHTTPRequestHandler):
            def _go(self):
                n = int(self.headers.get("Content-Length") or 0)
                outer.seen.append((self.command, self.path, dict(self.headers), self.rfile.read(n)))
                if drop:
                    self.connection.close()
                    return
                self.send_response(status)
                for k, v in headers:
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_POST = do_GET = _go

            def log_message(self, *a):
                pass
        self.http = HTTPServer(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    def connection(self, host):
        import http.client
        assert host == "discord.com"
        return http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.http.shutdown()
        self.http.server_close()


def post(file=None, **k):
    with Server(**k) as s:
        return discord.send(Webhook.parse(HOOK), dict(embeds=[dict(title="é")]), file, connection=s.connection), s.seen


def test_the_request_is_the_one_discord_describes():
    out, ((method, path, headers, body),) = post()
    assert out == discord.Outcome(discord.SENT, message_id="42") and method == "POST" and path == Webhook.parse(HOOK).path + "?wait=true"
    assert json.loads(body) == dict(embeds=[dict(title="é")]) and headers["Content-Type"] == "application/json" and headers["User-Agent"].startswith("DiscordBot (")
    out, ((_, _, headers, body),) = post(file=("demo_E-1.txt", "the → story"))
    assert out.state == discord.SENT and headers["Content-Type"].startswith("multipart/form-data; boundary=")
    assert b'name="files[0]"; filename="demo_E-1.txt"' in body and "the → story".encode() in body and b'"attachments": [{"id": 0, "filename": "demo_E-1.txt"}]' in body


@pytest.mark.parametrize("answer, state, wait", [
    (dict(status=204, body=b""), discord.SENT, None), (dict(status=429, body=b'{"retry_after": 12.5}'), discord.LATER, 12.5),
    (dict(status=429, body=b"", headers=(("Retry-After", "7"),)), discord.LATER, 7.0), (dict(status=503, body=b"x"), discord.LATER, None),
    (dict(status=504, body=b"x"), discord.UNSURE, None), (dict(drop=True), discord.UNSURE, None), (dict(status=400, body=b'{"code": 50035}'), discord.REFUSED, None),
    (dict(status=404, body=b"{}"), discord.CLOSED, None), (dict(status=401, body=b"{}"), discord.CLOSED, None), (dict(status=403, body=b"{}"), discord.LATER, 3600.0)])
def test_what_each_answer_means(answer, state, wait):
    out, _ = post(**answer)
    assert (out.state, out.wait_s) == (state, wait) and "TEST-not-a-real-token" not in repr(out)


def test_no_connection_is_certainly_not_sent():
    s = Server()
    s.__exit__()
    assert discord.send(Webhook.parse(HOOK), {}, connection=s.connection).state == discord.LATER


def test_the_check_sends_no_message():
    with Server() as s:
        assert discord.check(Webhook.parse(HOOK), connection=s.connection) == "" and [x[0] for x in s.seen] == ["GET"]
    with Server(status=404) as s:
        assert "does not exist" in discord.check(Webhook.parse(HOOK), connection=s.connection)


# ====================================================================== settings and commands
def test_the_webhook_comes_from_the_environment_and_is_never_shown(tmp_path):
    env = dict(DISCORD_WEBHOOK_URL=HOOK, TRADE_MONITOR_STATE_DIR=str(tmp_path / "s"), TRADE_MONITOR_DATA_DIR=str(tmp_path / "d"))
    c = config.load(env, tmp_path / "none")
    assert c.webhook.path in HOOK and "TEST-not-a-real-token" not in repr(c) and c.report == {"DEMO", "LIVE"}
    bad = config.load(dict(env, DISCORD_WEBHOOK_URL="https://evil.example/api/webhooks/1/secret-secret-secret"), tmp_path / "none")
    assert bad.webhook is None and bad.webhook_problem and "secret-secret" not in bad.webhook_problem
    (tmp_path / "e").write_text(f"# note\nDISCORD_WEBHOOK_URL='{HOOK}'\nTRADE_MONITOR_REPORT=LIVE\n", encoding="utf-8")
    c = config.load({}, tmp_path / "e")
    assert c.webhook.path in HOOK and c.report == {"LIVE"} and config.load(dict(TRADE_MONITOR_REPORT="demo"), tmp_path / "e").report == {"DEMO"}


@pytest.mark.parametrize("env", [dict(TRADE_MONITOR_REPORT="REAL"), dict(TRADE_MONITOR_REPORT="PAPER,DEMO"), dict(TRADE_MONITOR_POLL_SECONDS="0"), dict(TRADE_MONITOR_POLL_SECONDS="x"),
                                 dict(TRADE_MONITOR_DATA_DIR="state_v2/monitor"), dict(TRADE_MONITOR_DATA_DIR=".")])
def test_settings_that_cannot_work_are_refused(env, tmp_path):
    with pytest.raises(config.BadSetting):
        config.load(env, tmp_path / "none")


def test_the_commands(rig, monkeypatch, capsys):
    r = rig(discord.Outcome(discord.UNSURE, "sent, but Discord's answer did not arrive (TimeoutError)"))
    t = whole_story(r)
    r.at(158, rounds=2)
    monkeypatch.setattr(cli, "load", lambda: r.cfg)
    assert cli.main(["status"]) == 0
    out = capsys.readouterr().out
    assert f"unconfirmed  DEMO {t}" in out and "TEST-not-a-real-token" not in out and "BINANCE DEMO        : 0 open, 1 closed" in out
    assert cli.main(["preview", t]) == 0 and "Net realized PnL: +$1.92" in capsys.readouterr().out and r.discord.calls == 1
    assert cli.main(["resend", t]) == 0 and r.status(t) == "pending"
    r.at(170, rounds=3)
    assert r.discord.ids() == [t] and r.discord.calls == 2 and r.status(t) == "sent"
    assert cli.main(["preview", "E-none"]) == 1
    r.store.set_meta("last_look_ms", service.now_ms())
    assert cli.main(["health"]) == 0
    r.store.set_meta("last_look_ms", service.now_ms() - 600_000)
    assert cli.main(["health"]) == 1


def test_the_loop_ends_when_it_is_told_to(rig):
    r = rig()
    stop = threading.Event()
    seen = []
    r.service.step = lambda: (seen.append(1), stop.set())
    r.service.run(stop)
    assert seen == [1]


def test_another_programs_database_is_left_alone(tmp_path):
    import sqlite3
    c = sqlite3.connect(tmp_path / store.DB_FILE)
    c.execute("CREATE TABLE trades (x)")
    c.commit()
    c.close()
    before = (tmp_path / store.DB_FILE).read_bytes()
    with pytest.raises(store.NotOurFile):
        store.Store(tmp_path)
    assert (tmp_path / store.DB_FILE).read_bytes() == before


def test_numbers_and_times():
    assert [util.money(x, True) for x in (12.45, -3.2, 0, None, 0.0041, -0.00001)] == ["+$12.45", "-$3.20", "$0.00", "n/a", "+$0.0041", "$0.0000"]
    assert [util.price(x) for x in (0.123456789, 1.5, 51914.5, None)] == ["0.123457", "1.5000", "51,914.50", "n/a"]
    assert util.to_ms("2026-12-31T12:00:00.123456789+00:00") == ms() + 123 and util.to_ms("2026-12-31T12:00:00") == ms() and util.to_ms("x") is None
    assert story.LEVERAGE == 1


# ====================================================================== it can only watch
CODE = {p.name: p.read_text(encoding="utf-8") for p in sorted(FOLDER.glob("*.py"))}          # (Linux lists files in any order)


def test_it_has_no_way_to_reach_the_bot_the_exchange_or_claude():
    imports = {m for s in CODE.values() for m in re.findall(r"^\s*(?:from|import)\s+([\w.]+)", s, re.M)}
    outside = {m.split(".")[0] for m in imports if not m.startswith(".")}
    assert outside == {"__future__", "argparse", "contextlib", "dataclasses", "datetime", "fcntl", "http", "json", "logging", "math", "msvcrt", "os", "pathlib", "re",
                       "signal", "sqlite3", "ssl", "sys", "threading", "time", "uuid"}                              # Python's own parts only
    everything = "\n".join(CODE.values()).lower()
    for word in ("fapi", "binance.com", "api.anthropic", "api_secret", "api_key", "oauth", "subprocess", "os.system", "importlib", "eval("):
        assert word not in everything, word
    assert [n for n, s in CODE.items() if "http.client" in s] == ["discord.py"]


def test_it_writes_only_into_its_own_folder():
    writing = re.compile(r"write_text|write_bytes|os\.(?:replace|remove|unlink|rename)|\.unlink\(|shutil|open\(.*?[\"'][rb]*[wax]\+?b?[\"']")
    assert {(n, x) for n, s in CODE.items() for x in writing.findall(s)} == {("service.py", 'open(Path(folder) / LOCK_FILE, "a+b"')}
    assert [n for n, s in CODE.items() if "sqlite3.connect(" in s] == ["collect.py", "store.py"] and 'sqlite3.connect(":memory:")' in CODE["collect.py"]
    assert not re.search(r"discord(?:app)?\.com/api/webhooks/\d", "\n".join(CODE.values()))
