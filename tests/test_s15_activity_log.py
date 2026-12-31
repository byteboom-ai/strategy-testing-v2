"""The activity log of the dashboard: what happened, in plain sentences, from the records the bot keeps anyway. Display only.

The first part feeds activity.build() hand-made records (the shapes of decisions.jsonl, triggers.jsonl, actions.jsonl, the order journal and
the dashboard's trade rows). The second part runs the real executor, advisor and actor on the fake exchange (tests/p6_helpers) and reads the log
the monitor serves. No network, no real Claude."""
import ast
import json
from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient

from src.live import activity as av
from src.live.server import create_app
from tests.p6_helpers import go, world6
from tests.test_dashboard_ai_status import PAGE, UP, quiet

T = pd.Timestamp("2026-12-30 12:00", tz="UTC")
H, M = pd.Timedelta(hours=1), pd.Timedelta(minutes=1)
NAMES = {6: "Dual momentum", 9: "Top-3 coins (cross-sectional momentum)"}
iso = lambda t: t.isoformat()      # noqa: E731


def open_row(sid=9, coin="ETH", side="long", at=T, **kw):
    return dict(dict(id=f"open:{sid}:{coin}:{iso(at)}", sid=sid, strategy=NAMES[sid], coin=coin, side=side, entry_time=iso(at), entry_price=1579.37, notional=66.33,
                     pnl=1.5, at_entry=dict(summary="ETH is in the top 3 by 30-day return", error="")), **kw)


def closed_row(sid=6, coin="BTC", side="short", at=T, held=9.0, net=-4.98, **kw):
    end = at + pd.Timedelta(hours=held)
    return dict(dict(id=f"closed:{sid}:{coin}:{iso(end)}", sid=sid, strategy=NAMES[sid], coin=coin, side=side, entry_time=iso(at), exit_time=iso(end), entry_price=48603.7,
                     exit_price=49330.1, sl=49330.0, notional=199.3, held_hours=held, net=net, reason="sl", closed_by="stop order on Binance",
                     exit_text="Price reached the stop-loss.", at_entry=dict(summary="Over 30 days BTC returned -15.58% and ETH -3.58%.", error="")), **kw)


def trigger(key="9:ETH", n=1, at=T + 2 * H, reasons=(dict(type="milestone", milestone="M1"), dict(type="sharp_pullback")), profit=0.0123, price=1598.8, side="long"):
    return dict(id=f"E-{key}:T{n}", kind="trigger", key=key, time=iso(at), reasons=list(reasons),
                picture=dict(position=dict(side=side), observed=dict(profit=profit, price=price)))


def decision(trig, outcome="accepted", said="HOLD", attempt=1, **kw):
    return dict(dict(id=f"{trig['id']}:D{attempt}", kind="decision", trigger=trig["id"], attempt=attempt, key=trig["key"], time=trig["time"], outcome=outcome,
                     decision=said, stop_price=None, model_reason="The trend is intact and the stop is far enough.", why="", code="",
                     trigger_reasons=[r["type"] for r in trig["reasons"]], tokens_in=1200, tokens_out=300, cost=0.04, charged=0.04), **kw)


def action(dec, done=True, at=None, **kw):
    return dict(dict(id=f"{dec['trigger']}:R{dec['attempt']}", kind="action", decision_id=dec["id"], trigger=dec["trigger"], key=dec["key"],
                     time=at or dec["time"], decision=dec["decision"], stop_from=1555.0, stop_to=dec.get("stop_price"), done=done,
                     result="replaced" if done else "not_done", code="" if done else "price_moved", why="" if done else "the price has moved past the new stop"), **kw)


def by_id(*recs):
    return {r["id"]: r for r in recs}


def build(**kw):
    return av.build(names=NAMES, **kw)


def texts(out, kind=None):
    return [r["text"] for r in out["rows"] if kind is None or r["kind"] == kind]


# ====================================================================== trades
def test_an_open_trade_is_one_line_that_says_what_was_bought_and_why():
    out = build(open_rows=[open_row()])
    (r,) = out["rows"]
    assert (r["kind"], r["title"], r["trade"], r["coin"], r["side"], r["strategy"]) == ("trade", "Opened", open_row()["id"], "ETH", "long", "Top-3 coins")
    assert r["text"] == "Opened LONG (buy) ETH at 1,579.37, position $66.33. Why: ETH is in the top 3 by 30-day return."


def test_a_closed_trade_is_two_lines_and_the_close_says_the_result_and_the_reason():
    out = build(history=[closed_row()])
    close, opened = out["rows"]                                                     # newest first
    assert opened["title"] == "Opened" and "Opened SHORT (sell) BTC at 48,603.70" in opened["text"]
    assert close["title"] == "Closed" and close["tone"] == "down" and close["trade"] == closed_row()["id"]
    assert close["text"] == "Closed short BTC at 49,330.10 after 9h 00m: -$4.98 after fees. Price reached the stop-loss. Closed by: stop order on Binance."
    assert build(history=[closed_row(net=2.5)])["rows"][0]["tone"] == "up"


def test_a_close_right_after_a_stop_move_far_from_the_stop_is_not_called_a_stop_loss_that_was_reached():
    """The two trades of 30 and 31 Dec 2026: closed at market seconds after the stop was moved, far from it (fixed in book.py, see test_s14)."""
    t = closed_row(9, "ETH", "long", held=13.64, net=2.48, sl=1589.5, exit_price=1639.72, closed_by="bot market order")
    trig = trigger(at=T + pd.Timedelta(hours=13.63))
    dec = decision(trig, said="UPDATE_STOP_LOSS", stop_price=1589.5)
    out = build(history=[t], triggers=by_id(trig), decisions=by_id(dec), actions=by_id(action(dec)))
    close = next(r for r in out["rows"] if r["title"] == "Closed")
    assert "the price was not at the stop (1,589.50)" in close["text"] and "Price reached the stop-loss" not in close["text"] and close["tone"] == "up"
    plain = build(history=[t])["rows"][0]                                           # no stop move before it: the record is taken as it stands
    assert "Price reached the stop-loss." in plain["text"]
    near = build(history=[dict(t, exit_price=1589.4)], triggers=by_id(trig), decisions=by_id(dec), actions=by_id(action(dec)))
    assert "Price reached the stop-loss." in next(r for r in near["rows"] if r["title"] == "Closed")["text"]       # sold AT the new stop: a real stop-loss


# ====================================================================== the advisor
def test_a_hold_says_why_claude_was_asked_how_the_trade_stood_and_what_it_answered():
    trig = trigger()
    out = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(decision(trig)))
    r = out["rows"][0]
    assert (r["kind"], r["title"], r["trade"], r["coin"], r["side"], r["sent"], r["cost"]) == ("claude", "Claude: hold", open_row()["id"], "ETH", "long", True, 0.04)
    assert r["text"] == ("Claude was asked because it reached +1% profit and the price fell back sharply from its best. The trade stood at +1.23% (price 1,598.80). "
                         "It said HOLD: keep the trade as it is. Its reason: \"The trend is intact and the stop is far enough.\"")


def test_a_stop_move_says_whether_it_was_really_done():
    trig = trigger()
    dec = decision(trig, said="UPDATE_STOP_LOSS", stop_price=1589.5, act=True)
    done = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(dec), actions=by_id(action(dec)))["rows"][0]
    assert done["title"] == "Claude: move stop" and done["tone"] == "up"
    assert "It said: move the stop-loss to 1,589.50." in done["text"] and done["text"].endswith("Done: the stop-loss was moved from 1,555.00 to 1,589.50.")
    failed = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(dec), actions=by_id(action(dec, done=False)))["rows"][0]
    assert failed["tone"] == "warn" and failed["text"].endswith("NOT done: the price has moved past the new stop.")
    waiting = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(dec))["rows"][0]
    assert waiting["text"].endswith("Not carried out yet.")
    recorded = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(decision(trig, said="EXIT")))["rows"][0]
    assert recorded["title"] == "Claude: exit" and "It said: close the trade." in recorded["text"] and recorded["text"].endswith("Recorded only: nothing was done.")


def test_an_answer_that_was_not_used_a_failure_and_a_question_that_was_never_sent_each_say_so():
    trig = trigger()
    rej = build(triggers=by_id(trig), decisions=by_id(decision(trig, "rejected", "UPDATE_STOP_LOSS", code="below_breakeven", why="1560 is still on the losing side of breakeven")))["rows"][0]
    assert rej["title"] == "Claude: answer not used" and rej["tone"] == "warn" and rej["strategy"] == "Top-3 coins" and rej["side"] == "long"
    assert 'It answered "move the stop-loss", but the answer failed a check and was not used: 1560 is still on the losing side of breakeven. Nothing was changed.' in rej["text"]
    fail = build(triggers=by_id(trig), decisions=by_id(decision(trig, "failed", None, code="timeout", why="no answer after 45.0 seconds", tokens_in=0, tokens_out=0, charged=0.05)))["rows"][0]
    assert fail["title"] == "Claude: no answer" and "No usable answer came back (timeout): no answer after 45.0 seconds. Nothing was changed." in fail["text"] and fail["sent"]
    skip = build(triggers=by_id(trig), decisions=by_id(decision(trig, "skipped", None, code="call_cap", why="10 questions about this trade were already sent today; the limit is 10. No question was sent",
                                                                 tokens_in=0, tokens_out=0, cost=0.0, charged=0.0)))["rows"][0]
    assert skip["title"] == "Claude: not asked" and skip["sent"] is False and "but Claude was not asked: 10 questions about this trade were already sent today" in skip["text"]


def test_the_usage_is_counted_per_day_and_per_trade():
    a, b, c, d = (trigger(n=k, at=T + k * H) for k in (1, 2, 3, 13))                # three on 30 Dec, one on 31 Dec (UTC)
    up = decision(b, said="UPDATE_STOP_LOSS", stop_price=1589.5, act=True)
    recs = [decision(a), up, decision(c, "skipped", None, tokens_in=0, tokens_out=0, cost=0.0, charged=0.0, code="call_target", why="not important enough"),
            decision(d, "failed", None, code="timeout", why="no answer", tokens_in=0, tokens_out=0, charged=0.05)]
    out = build(open_rows=[open_row()], triggers=by_id(a, b, c, d), decisions=by_id(*recs), actions=by_id(action(up)))
    late, early = out["claude"]["days"]
    assert (early["day"], early["asked"], early["hold"], early["moved"], early["exit"], early["skipped"], early["done"], early["cost"]) == ("2026-12-30", 2, 1, 1, 0, 1, 1, 0.08)
    assert (late["day"], late["asked"], late["failed"], late["cost"]) == ("2026-12-31", 1, 1, 0.05)
    mine = out["claude"]["by_trade"][open_row()["id"]]
    assert (mine["asked"], mine["hold"], mine["moved"], mine["skipped"], mine["failed"], mine["done"]) == (3, 1, 1, 1, 1, 1)
    assert out["claude"]["total"]["asked"] == 3 and out["claude"]["total"]["cost"] == 0.13


def test_a_question_belongs_to_the_trade_that_was_open_at_that_moment():
    first, second = closed_row(6, "BTC", at=T, held=9.0), open_row(6, "BTC", "short", at=T + 11 * H)       # stopped out, opened again two hours later
    one, two, none = trigger("6:BTC", 1, T + 3 * H), trigger("6:BTC", 2, T + 12 * H), trigger("6:BTC", 3, T + 10 * H)
    out = build(open_rows=[second], history=[first], triggers=by_id(one, two, none), decisions=by_id(decision(one), decision(two), decision(none)))
    got = {r["time"]: r["trade"] for r in out["rows"] if r["kind"] == "claude"}
    assert got == {iso(T + 3 * H): first["id"], iso(T + 12 * H): second["id"], iso(T + 10 * H): None}


# ====================================================================== orders and the bot's own events
def test_the_same_blocked_entry_every_hour_is_one_line_with_a_count():
    orders = [dict(time=iso(T + k * H), strategy=NAMES[9], coin="BNB", kind="entry", status="BLOCKED", reason="BNBUSDT not in armed symbols") for k in range(14)]
    orders += [dict(time=iso(T), strategy=NAMES[9], coin="ETH", kind="entry", status="FILLED"), dict(time=iso(T), strategy=NAMES[9], coin="ETH", kind="stop_loss", status="ACK")]
    (r,) = build(orders=orders)["rows"]
    assert (r["kind"], r["title"], r["coin"], r["sid"], r["repeats"], r["time"]) == ("system", "Entry blocked", "BNB", 9, 14, iso(T + 13 * H))
    assert r["text"] == ("Top-3 coins wanted to open a trade in BNB, but the order was blocked: BNBUSDT not in armed symbols (this coin is not on the approved list, "
                         "so nothing was sent). This happened 14 times, first on 30 Dec 12:00 UTC.")


def test_an_order_binance_did_not_take_and_a_restart_are_lines_of_their_own():
    out = build(orders=[dict(time=iso(T), strategy=NAMES[6], coin="BTC", kind="stop_loss", status="REJECTED", error="Order would immediately trigger")],
                events=[dict(time=iso(T + H), kind="restart", text="state restored: 3 open position(s), 4 closed trade(s)"), dict(time=iso(T + H), kind="entry", text="x"),
                        dict(time=iso(T + 2 * H), kind="entry_dropped", text="Pairs BTC: entry was not executed")])
    assert [r["title"] for r in out["rows"]] == ["Entry not made", "Bot started", "Order problem"]
    assert out["rows"][2]["text"] == "The stop loss order for BTC (Dual momentum) ended as REJECTED: Order would immediately trigger." and out["rows"][2]["tone"] == "warn"
    assert out["rows"][1]["text"] == "The bot started (a restart or a new version): state restored: 3 open position(s), 4 closed trade(s)."


def test_an_entry_the_journal_shows_as_blocked_is_not_said_a_second_time_by_the_books_own_note():
    """Seen on the server: BNB was blocked every hour, and the book's "entry was not executed" note made 18 more lines of the same."""
    orders = [dict(time=iso(T + k * H), strategy=NAMES[9], coin="BNB", kind="entry", status="BLOCKED", reason="BNBUSDT not in armed symbols") for k in range(3)]
    events = [dict(time=iso(T + k * H), kind="entry_dropped", text=f"{NAMES[9]} BNB: entry was not executed") for k in range(3)]
    events += [dict(time=iso(T + k * H), kind="entry_dropped", text="Dual momentum SOL: entry was not executed") for k in range(2)]
    out = build(orders=orders, events=events)
    assert [(r["title"], r["repeats"]) for r in out["rows"]] == [("Entry blocked", 3), ("Entry not made", 2)]
    assert out["rows"][1]["text"] == "Dual momentum SOL: entry was not executed. This happened 2 times, first on 30 Dec 12:00 UTC."


# ====================================================================== the whole log
def test_the_log_is_newest_first_is_capped_and_its_version_changes_with_every_new_line():
    trig = trigger()
    one = build(open_rows=[open_row()])
    two = build(open_rows=[open_row()], triggers=by_id(trig), decisions=by_id(decision(trig)))
    assert [r["title"] for r in two["rows"]] == ["Claude: hold", "Opened"] and av.version(one) != av.version(two) and av.version(two) == av.version(two)
    many = build(history=[closed_row(at=T + k * H, held=0.5) for k in range(30)], limit=20)
    assert len(many["rows"]) == 20 and many["total"] == 60 and many["rows"][0]["time"] > many["rows"][-1]["time"]
    assert json.dumps(two) and build()["rows"] == [] and build()["claude"]["days"] == []


def test_records_it_cannot_read_are_left_out_and_never_raise():
    trig = trigger()
    out = build(open_rows=[open_row(), dict(id="x", sid=1, coin="BTC")], history=[dict(id="y")], orders=[dict(status="BLOCKED"), dict(time="nonsense", status="BLOCKED")],
                events=[dict(kind="restart")], triggers=by_id(trig), decisions=by_id(decision(trig), dict(id="z", kind="decision", time=None), dict(id="q", kind="decision", time=iso(T))))
    assert [r["title"] for r in out["rows"]].count("Opened") == 1 and len([r for r in out["rows"] if r["kind"] == "claude"]) == 2


def test_the_module_only_reads():
    """No file, network or exchange access in the log builder: it is given records and returns text."""
    src = Path(av.__file__).read_text(encoding="utf-8")
    names = {n.id for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Name)} | {n.attr for n in ast.walk(ast.parse(src)) if isinstance(n, ast.Attribute)}
    assert not names & {"open", "write_text", "write_bytes", "unlink", "request", "post", "delete", "replace_stop", "close_by_decision", "append", "save"} - {"append"}
    imports = [n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    mods = {a.name for n in imports if isinstance(n, ast.Import) for a in n.names} | {n.module or a.name for n in imports if isinstance(n, ast.ImportFrom) for a in n.names}
    assert mods <= {"__future__", "re", "pandas", "ai_usage", "decisions"}, mods


# ====================================================================== from the real records, through the monitor and the server
def test_the_monitor_builds_the_log_from_the_real_decision_and_action_records(tmp_path):
    w = world6(tmp_path, UP, mode="real", execute=True)
    go(w, price=46400.0, seconds=3600)
    desk = w.m.build_snapshot()["desk"]
    out = w.m.activity()
    assert desk["activity_version"] == av.version(out) and desk["error"] == ""
    (trade,) = desk["open"]
    claude = [r for r in out["rows"] if r["kind"] == "claude"]
    assert claude and claude[0]["trade"] == trade["id"] and claude[0]["title"] == "Claude: move stop" and claude[0]["coin"] == "BTC" and claude[0]["side"] == "long"
    assert "It said: move the stop-loss to 45,073.10." in claude[0]["text"] and "Done: the stop-loss was moved from 44,260.00 to 45,073.10." in claude[0]["text"]
    assert out["claude"]["by_trade"][trade["id"]]["moved"] == 1 and out["claude"]["by_trade"][trade["id"]]["done"] == 1 and out["claude"]["total"]["asked"] >= 1
    assert any(r["title"] == "Opened" and r["trade"] == trade["id"] for r in out["rows"])
    assert "1:BTC" in w.ex.legs and w.ex.legs["1:BTC"]["state"] == "OPEN"            # and the moved stop did not close the trade (test_s14)


def test_the_log_is_served_read_only_and_an_empty_bot_has_an_empty_log(tmp_path):
    m = quiet(tmp_path)
    c = TestClient(create_app(m, run_loop=False))
    assert c.get("/api/state").json()["desk"]["activity_version"] == av.version(av.build())
    got = c.get("/api/activity")
    assert got.status_code == 200 and got.json() == dict(rows=[], total=0, claude=dict(days=[], by_trade={}, total=av.build()["claude"]["total"]))
    assert c.post("/api/activity").status_code == 405


def test_a_log_that_cannot_be_built_never_stops_the_snapshot(tmp_path, monkeypatch):
    m = quiet(tmp_path)
    before = m.build_snapshot()["desk"]["activity_version"]
    monkeypatch.setattr(av, "build", lambda **kw: 1 / 0)
    desk = m.build_snapshot()["desk"]
    assert desk["error"] == "" and desk["activity_version"] == before and m.activity()["rows"] == []


# ====================================================================== the page
def test_the_page_has_the_log_tab_the_usage_table_and_the_story_of_each_trade():
    page = PAGE.read_text(encoding="utf-8")
    assert '["log", "Activity log"]' in page and "log:logTab" in page and 'fetch("/api/activity"' in page and "s.desk.activity_version" in page
    assert "Where the result comes from" in page and "How much Claude was used" in page and "What happened in this trade" in page and "storyPart(t)," in page
    assert "innerHTML" not in page                                                  # the log's text is set as text, never parsed as markup
