"""Made-up records in the shapes Version 2 writes them, and a Discord that only exists inside the test. No network, no order, no bot."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from trade_monitor import discord
from trade_monitor.config import Config, Webhook
from trade_monitor.service import Service
from trade_monitor.store import Store

T0 = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
HOOK = "https://discord.com/api/webhooks/123456789012345678/TEST-not-a-real-token-abcdefghijklmnopqrstuvwxyz"


def at(minutes=0.0):
    return T0 + timedelta(minutes=minutes)


def ms(minutes=0.0):
    return int(at(minutes).timestamp() * 1000)


def iso(minutes=0.0):
    return at(minutes).isoformat()


class FakeV2:
    """A state folder. Times are minutes after 12:00 UTC on 31 Dec 2026."""

    def __init__(self, folder, exec_folder="demo_exec"):
        self.dir, self.exec = folder, folder / exec_folder
        self.exec.mkdir(parents=True, exist_ok=True)
        self.logs = folder if exec_folder == "demo_exec" else self.exec
        self.legs, self.trades, self.journal, self.funding = {}, [], [], dict(seen={}, checked_until=ms(-5), unallocated=[], error=None)
        self.paper = dict(positions={}, closed=[])
        self._put(folder / "V2_INSTANCE.json", dict(instance="v2"))
        self.save()

    @staticmethod
    def _put(path, data):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, path)

    def save(self):
        self._put(self.exec / "exec_legs.json", dict(legs=self.legs, trades=self.trades[-300:], funding=self.funding))
        self._put(self.exec / "exec_journal.json", dict(records=self.journal))

    def save_paper(self):
        self._put(self.dir / "live_state.json", self.paper)

    def log(self, name, *recs, raw=None):
        with open(self.logs / name, "ab") as f:
            for r in recs:
                f.write(json.dumps(r).encode() + b"\n")
            if raw is not None:
                f.write(raw)

    # ------------------------------------------------------------------ a trade with orders
    def open(self, sid=9, coin="BTC", d=1, minute=0.0, entry=50_000.0, sl=49_000.0, tp=52_000.0, qty=0.002, name="Top-3 coins (cross-sectional momentum)"):
        when = at(minute)
        rest = f"{sid}-{coin}-{'L' if d > 0 else 'S'}-{when:%y%m%d%H}-V2"
        key, tid = f"{sid}:{coin}", "E-" + rest
        self.legs[key] = dict(key=key, sid=sid, name=name, coin=coin, symbol=coin + "USDT", dir=d, ids=dict(E=tid, S="S-" + rest, X="X-" + rest), state="OPEN",
                              pside="LONG" if d > 0 else "SHORT", qty=str(qty), remaining=str(qty), entry_price=entry, entry_time=iso(minute), entry_ms=ms(minute),
                              sl_price=str(sl), tp_price=None if tp is None else str(tp), stop_moves=[], target_moves=[])
        side = "BUY" if d > 0 else "SELL"
        self.journal += [dict(time=iso(minute), client_id=tid, kind="entry", request=dict(symbol=coin + "USDT", side=side, quantity=str(qty)), status="FILLED"),
                         dict(time=iso(minute), client_id="S-" + rest, kind="stop_loss", request=dict(triggerPrice=str(sl), quantity=str(qty)), status="ACK")]
        self.save()
        return tid

    def move(self, tid, minute, stop=None, target=None):
        g = next(g for g in self.legs.values() if g["ids"]["E"] == tid)
        if stop is not None:
            old, old_id, n = g["sl_price"], g["ids"]["S"], len(g["stop_moves"]) + 1
            g["ids"]["S"], g["sl_price"] = f"S{n}-{tid[2:]}", str(stop)
            g["stop_moves"].append(dict(time=iso(minute), old=old, new=str(stop), old_id=old_id, new_id=g["ids"]["S"], uncovered_s=0.4))
            self.journal.append(dict(time=iso(minute), client_id=g["ids"]["S"], kind="stop_loss", request=dict(triggerPrice=str(stop)), status="ACK",
                                     note=f"replaces {old_id} ({old} -> {stop}), 0.4s without a stop"))
        if target is not None:
            g["target_moves"].append(dict(time=iso(minute), old=g["tp_price"], new=str(target)))
            g["tp_price"] = str(target)
        self.save()

    def close(self, tid, minute, exit_price, reason="sl", by="exchange order", gross=None, fees=0.08, funding=0.0, checked=None, **more):
        key, g = next((k, g) for k, g in self.legs.items() if g["ids"]["E"] == tid)
        del self.legs[key]
        gross = round(g["dir"] * (exit_price - g["entry_price"]) * float(g["qty"]), 6) if gross is None else gross
        self.trades.append(dict(dict(
            time=iso(minute), key=key, trade_id=tid, sid=g["sid"], strategy=g["name"], coin=g["coin"], symbol=g["symbol"], pside=g["pside"], dir=g["dir"],
            side="long" if g["dir"] > 0 else "short", qty=float(g["qty"]), entry_time=g["entry_time"], entry_price=g["entry_price"], exit_price=exit_price,
            sl=float(g["sl_price"]), tp=None if g["tp_price"] is None else float(g["tp_price"]), gross_pnl=gross, entry_fee=fees / 2, exit_fee=fees / 2, fees=fees,
            funding=funding, funding_events=[], funding_final=False, net_pnl=round(gross - fees + funding, 6), reason=reason, closed_by=by, pnl_source="fills",
            entry_ms=g["entry_ms"], exit_ms=ms(minute), closings=[]), **more))
        self.funding["checked_until"] = ms(minute if checked is None else checked)
        self.save()

    # ------------------------------------------------------------------ Claude
    def trigger(self, tid, n, minute, *reasons, price=50_500.0, profit=0.01):
        self.log("triggers.jsonl", dict(id=f"{tid}:T{n}", kind="trigger", trade=tid, time=iso(minute), reasons=[dict(type=r) if isinstance(r, str) else r for r in reasons],
                                        picture=dict(observed=dict(price=price, profit=profit))))

    def ask(self, tid, n, minute, attempt=1, mode="real"):
        self.log("decisions.jsonl", dict(id=f"{tid}:T{n}:A{attempt}", kind="ask", trigger=f"{tid}:T{n}", attempt=attempt, trade=tid, time=iso(minute), mode=mode))

    def answer(self, tid, n, minute, said, outcome="accepted", attempt=1, code="", why="", reason="The trend is intact.", mode="real", act=True, stop=None):
        self.log("decisions.jsonl", dict(id=f"{tid}:T{n}:D{attempt}", kind="decision", trigger=f"{tid}:T{n}", attempt=attempt, trade=tid, time=iso(minute),
                                         answered_at=iso(minute), mode=mode, outcome=outcome, code=code, why=why, decision=said, stop_price=stop, model_reason=reason,
                                         trigger_reasons=[], act=act))

    def acted(self, tid, n, minute, said, done=True, result="moved", code="", why="", attempt=1, start=True, **prices):
        base = dict(trigger=f"{tid}:T{n}", attempt=attempt, trade=tid, time=iso(minute), mode="real", decision=said, **prices)
        if start:
            self.log("actions.jsonl", dict(base, id=f"{tid}:T{n}:X{attempt}", kind="action_start", price=50_500.0))
        self.log("actions.jsonl", dict(base, id=f"{tid}:T{n}:R{attempt}", kind="action", decision_id=f"{tid}:T{n}:D{attempt}", done=done, result=result, code=code, why=why))

    def hold(self, tid, n, minute, stop, target, stop_from, target_from):
        """Claude says HOLD and the bot moves both prices."""
        self.trigger(tid, n, minute, dict(type="milestone", milestone=f"M{n}"))
        self.ask(tid, n, minute)
        self.answer(tid, n, minute + 0.2, "HOLD")
        self.move(tid, minute + 0.5, stop, target)
        self.acted(tid, n, minute + 0.5, "HOLD", stop_from=stop_from, stop_to=stop, target_from=target_from, target_to=target, atr=333.3)

    # ------------------------------------------------------------------ paper
    def paper_open(self, sid=1, coin="BTC", d=1, minute=0.0, entry=50_000.0):
        key, slot = f"{sid}:{coin}", at(minute).replace(minute=0).isoformat()
        self.paper["positions"][key] = dict(key=key, sid=sid, name="Trend following", coin=coin, dir=d, side="long" if d > 0 else "short", entry_time=iso(minute),
                                            entry_price=entry, notional=100.0, sl=49_000.0, tp=52_000.0, entry_key=f"{sid}:{coin}:{d}:{slot}")
        self.save_paper()
        return key

    def paper_close(self, key, minute, exit_price, gross, net, reason="signal"):
        p = self.paper["positions"].pop(key)
        self.paper["closed"].append(dict(p, exit_time=iso(minute), exit_price=exit_price, reason=reason, gross_pnl=gross, net_pnl=net))
        self.save_paper()

    def database(self, trades):
        """Version 2's permanent copy, as src/live/tradedb.py lays it out."""
        with closing(sqlite3.connect(self.exec / "trades.db")) as c:
            c.execute(f"PRAGMA application_id = {0x56325444}")
            c.execute("CREATE TABLE trades (closed_at TEXT, raw_json TEXT)")
            c.executemany("INSERT INTO trades VALUES (?,?)", [(t["time"], json.dumps(t)) for t in trades])
            c.commit()


class FakeDiscord:
    """Takes the place of discord.send. `answers` = what the next deliveries do; when they are used up, everything arrives."""

    def __init__(self, *answers):
        self.answers, self.got, self.calls = list(answers), [], 0

    def __call__(self, hook, message, file=None):
        self.calls += 1
        a = self.answers.pop(0) if self.answers else None
        if isinstance(a, BaseException):
            raise a
        if a is not None:
            return a
        self.got.append((message, file))
        return discord.Outcome(discord.SENT, message_id=str(1000 + len(self.got)))

    def ids(self):
        return [m["embeds"][0]["footer"]["text"].split(" · ")[0].removeprefix("Trade ID ") for m, _ in self.got]


class Rig:
    """The monitor on a fake state folder, with a clock the test moves (minutes after 12:00)."""

    def __init__(self, tmp_path, *answers, report=("DEMO", "LIVE"), webhook=True, start=-10.0):
        self.v2, self.discord, self.minute, self.tmp = FakeV2(tmp_path / "state_v2"), FakeDiscord(*answers), start, tmp_path
        self.cfg = Config(tmp_path / "state_v2", tmp_path / "monitor", frozenset(report), 10.0, Webhook.parse(HOOK) if webhook else None, "" if webhook else "DISCORD_WEBHOOK_URL is not set")
        self.store = self.service = None
        self.start()

    def start(self):
        self.store = Store(self.cfg.data_dir)
        self.store.db.execute("PRAGMA synchronous = OFF")                       # only makes the tests faster
        self.service = Service(self.cfg, self.store, send=self.discord, clock=lambda: ms(self.minute))
        self.service.step()

    def stop(self):
        self.store.close()

    def restart(self):
        self.stop()
        self.start()

    def at(self, minute, rounds=1):
        """The clock shows `minute`; the monitor makes so many rounds, a few seconds apart."""
        self.minute = minute
        for _ in range(rounds):
            self.service.step()
            self.minute += 0.1

    def status(self, tid, env="DEMO"):
        r = self.store.report(env, tid)
        return None if r is None else r["status"]


def embed(message):
    return message["embeds"][0]


def text(message):
    """Everything the message shows, as one text."""
    e = embed(message)
    return "\n".join([e["title"], e["description"]] + [f["name"] + "\n" + f["value"] for f in e["fields"]] + [e["footer"]["text"]])


def table(message, name):
    """The rows of one table of the message: {label: value}."""
    value = next(f["value"] for f in embed(message)["fields"] if f["name"] == name)
    rows = value.split("```")[1].strip("\n").split("\n")
    return {r[: len(r) - len(r.split("  ")[-1])].strip(): r.split("  ")[-1].strip() for r in rows}


def timeline(message):
    e = embed(message)["fields"]
    i = next(i for i, f in enumerate(e) if f["name"].startswith("Trade timeline"))
    out = []
    for f in e[i:]:
        if f["name"].startswith("Trade timeline") or f["name"] == "\u200b":
            out += f["value"].split("\n")
    return out
