"""The trade monitor (folder trade_monitor/) on records that Version 2's REAL order code writes: the executor, the book, the decision layer and the actor
run on the fake exchange of the other tests; the monitor only gets to see the files. If one of these files ever changes its shape, this fails.

trade_monitor/tests holds the monitor's own tests. No network, no real order, no Claude (the advisor is a scripted stand-in), no Discord.
"""
import hashlib

from src.config import ExecConfig
from src.live import tradedb
from src.live.ai_actions import ACTION_FILE
from src.live.instance import MARKER_FILE as V2_MARKER
from src.live.readiness import EXPECTED_LEVERAGE
from src.live.safety import EVENT_FILE
from src.live.tracking import DECISION_FILE
from src.live.tracking import LOG_FILE as TRIGGER_FILE
from tests.p6_helpers import go, world6
from trade_monitor import collect, story
from trade_monitor.config import Config, Webhook
from trade_monitor.service import Service
from trade_monitor.store import Store
from trade_monitor.tests.fake_v2 import HOOK, FakeDiscord, embed, table, text, timeline
from trade_monitor.util import money


class Watching:
    """The monitor next to the running bot, on the bot's own (simulated) clock."""

    def __init__(self, w, tmp_path):
        self.w, self.folder, self.late = w, w.ex.folder.parent, 0
        self.store, self.discord = Store(tmp_path / "monitor"), FakeDiscord()
        cfg = Config(self.folder, tmp_path / "monitor", frozenset({"DEMO"}), 10.0, Webhook.parse(HOOK))
        self.service = Service(cfg, self.store, send=self.discord, clock=lambda: int(w.now.timestamp() * 1000) + self.late)
        self.service.collector.sources[0] = collect.OrderTrades("DEMO", w.ex.folder, self.folder, self.store)       # ("exec" in the tests, "demo_exec" on the server)

    def look(self, minutes_later=0):
        self.late = minutes_later * 60_000
        before = self.files()
        self.service.step()
        assert self.files() == before                                             # it reads, and leaves every file as it is

    def files(self):
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.folder.rglob("*") if p.is_file()}


def test_the_names_the_monitor_uses_are_version_2s():
    assert (collect.MARKER, set(collect.LOGS)) == (V2_MARKER, {TRIGGER_FILE, DECISION_FILE, ACTION_FILE}) and EVENT_FILE == "safety_events.json"
    assert collect.V2_DATABASE == tradedb.APP_ID
    assert story.LEVERAGE == EXPECTED_LEVERAGE == ExecConfig().leverage          # the report says 1x: no entry is made unless Binance shows exactly that


def test_a_trade_carried_by_two_holds_and_ended_by_claude(tmp_path):
    w = world6(tmp_path, dict(decision="HOLD"), dict(decision="HOLD"), dict(decision="EXIT"), prices_follow=True)
    m = Watching(w, tmp_path)
    m.look()
    for price in (45500.0, 46200.0):
        go(w, price=price, seconds=20 * 60)
        m.look()
    assert m.discord.calls == 0 and len(m.store.ids("DEMO", "open")) == 1
    go(w, price=46900.0, seconds=4 * 3600)                                        # an EXIT by judgement is allowed after 4 hours
    (t,) = w.ex.trades
    assert t["reason"] == "ai"
    for late in (1, 5, 40, 41, 42):
        m.look(late)
    assert m.discord.calls == 1 and m.discord.ids() == [t["trade_id"]]
    msg, _ = m.discord.got[0]
    assert "**BTCUSDT · LONG · BINANCE DEMO**" in embed(msg)["description"] and "AI CLOSE" in embed(msg)["description"]
    a = table(msg, "Claude AI activity")
    assert (a["Total Claude calls"], a["HOLD"], a["CLOSE"], a["Answers accepted"], a["Failed actions"]) == ("3", "2", "1", "3", "0")
    assert (a["SL/TP updates planned"], a["SL updates executed"], a["TP updates executed"], a["Closings executed"]) == ("2", "2", "2", "1")
    assert table(msg, "Stop-loss and take-profit") == {"Initial SL": "44,260.00", "Final SL": "45,450.00", "Initial TP": "46,510.00", "Final TP": "47,700.00"}
    r = table(msg, "Result")
    assert r["Net realized PnL"] == money(t["net_pnl"], True) and r["Gross PnL"] == money(t["gross_pnl"], True) and r["Trading fees"] == money(-float(t["fees"]), True)
    lines = timeline(msg)
    assert sum("Moved SL" in x and "after Claude's HOLD" in x for x in lines) == 2 and sum("Claude called" in x for x in lines) == 3
    assert "SL 44,260.00 → 44,750.00, TP 46,510.00 → 47,000.00" in text(msg) and "Trade opened: LONG at 45,010.00" in lines[0] and "Trade closed" in lines[-1]
    m.store.close()


def test_a_trade_that_ends_at_its_take_profit_without_claude(tmp_path):
    w = world6(tmp_path, prices_follow=True)
    m = Watching(w, tmp_path)
    m.look()
    w.manager.decider = w.layer.advisor = None                                    # nobody is asked
    w.m.actor = None
    go(w, price=46520.0, seconds=20 * 60)
    (t,) = w.ex.trades
    for late in (5, 40, 41):
        m.look(late)
    msg, _ = m.discord.got[0]
    assert t["reason"] == "tp" and m.discord.calls == 1 and "Take-profit (TP) reached" in text(msg)
    assert table(msg, "Claude AI activity")["Total Claude calls"] == "0" and table(msg, "Stop-loss and take-profit")["Final SL"] == "44,260.00"
    m.store.close()


def test_the_permanent_database_of_version_2_can_be_read_too(tmp_path):
    """The way back after a long time without the monitor: the trades that are no longer in the JSON file."""
    w = world6(tmp_path, dict(decision="HOLD"), prices_follow=True)
    m = Watching(w, tmp_path)
    m.look()
    m.store.set_meta("since:DEMO", 0)
    go(w, price=46520.0, seconds=20 * 60)
    go(w, price=47600.0, seconds=20 * 60)
    (t,) = w.ex.trades
    found = m.service.collector.source("DEMO")._from_database()
    assert [x["trade_id"] for x in found] == [t["trade_id"]] and found[0]["net_pnl"] == t["net_pnl"]
    m.store.close()
