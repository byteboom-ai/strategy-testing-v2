"""Reads Version 2's records and keeps what belongs to each trade. READ ONLY: every file is opened for reading, taken in one go and closed at once.

What Version 2 writes, and what is taken from it:

  demo_exec/exec_legs.json      open demo trades and the last 300 closed ones, with prices and fees from Binance's own fills
  demo_exec/exec_journal.json   every order: the first stop-loss, every moved stop-loss ("replaces ... (old -> new)"), exits
  demo_exec/corrections.json    corrections checked against the exchange, laid over the closed trades as the dashboard does
  demo_exec/trades.db           the complete list of closed trades. Only read when the monitor missed more than the file above holds
  decisions.jsonl               every question that was SENT to Claude ("ask") and what became of the answer ("decision")
  actions.jsonl                 what the bot then did, or why it did not
  triggers.jsonl                why a question was asked, and the profit milestones
  safety_events.json            alerts about a trade
  live_state.json               the PAPER book (simulated trades)

The logs are read from where the last look ended, and that place is saved together with what was read: after a restart nothing is missed and nothing is
counted twice. A file that cannot be read at this moment (it is being replaced, for example) is simply looked at again at the next look.
"""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from .store import Store
from .util import iso, to_ms

log = logging.getLogger("trade_monitor")
MARKER = "V2_INSTANCE.json"
KEPT_TRADES = 300                                  # so many closed trades does Version 2 keep in its JSON files
CHUNK = 16 << 20
V2_DATABASE = 0x56325444                           # the mark Version 2 puts into its own database files
LOGS = ("triggers.jsonl", "decisions.jsonl", "actions.jsonl")
ALERTS = ("CRITICAL", "stop-gap", "stop-gone")     # safety notices that are about one trade
_STOP_OR_EXIT = re.compile(r"[SX]\d*-(.+)")        # S-9-ETH-L-26123102-V2, S1-..., X-..., X2-...  -> the trade E-9-ETH-L-26123102-V2


class JsonFile:
    """One JSON file that its writer replaces as a whole. Read only when it changed; the last good content is kept."""

    def __init__(self, path: Path):
        self.path, self.data, self.problem, self._sig = Path(path), None, "", None

    def look(self) -> bool:
        """-> True when there is new content in .data."""
        try:
            st = self.path.stat()
            sig = (st.st_mtime_ns, st.st_size, st.st_ino)
            if sig == self._sig:
                return False
            data = json.loads(self.path.read_bytes())
        except FileNotFoundError:
            self.problem = "not there"
            return False
        except (OSError, ValueError) as e:                          # being replaced, or damaged: keep what was read before, look again
            self.problem = f"cannot be read ({type(e).__name__})"
            return False
        self.data, self.problem, self._sig = data, "", sig
        return True

    def again(self) -> None:
        """Take the content once more at the next look, also when the file has not changed."""
        self._sig = None


def new_lines(path: Path, offset: int, head: bytes) -> tuple[list[dict], int, bytes, bool]:
    """The complete lines after `offset` of a file that only grows. `head` = its first bytes at the last look: when they differ or the file is shorter,
    it is another file and is read from its start. -> (records, new offset, new head, is there more)."""
    with open(path, "rb") as f:
        first = f.read(80)
        size = f.seek(0, 2)
        if size < offset or not first.startswith(head):
            offset = 0
        f.seek(offset)
        raw = f.read(CHUNK)
    end = raw.rfind(b"\n") + 1                                       # an unfinished last line is left for the next look
    out = []
    for line in raw[:end].splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and isinstance(rec.get("id"), str):
            out.append(rec)
    return out, offset + end, first, end > 0 and offset + end < size


def _pick(d: dict, *names) -> dict:
    return {n: d[n] for n in names if d.get(n) is not None}


def trade_of_order(client_id: str) -> str | None:
    if client_id.startswith("V-"):                                    # V-E-...: the record of an emergency close
        client_id = client_id[2:]
    if client_id.startswith("E-"):
        return client_id
    m = _STOP_OR_EXIT.fullmatch(client_id)
    return None if m is None else "E-" + m.group(1)


def paper_id(entry_key: str) -> str:
    """9:ETH:1:2026-12-31T02:00:00+00:00 -> P-9-ETH-L-26123102, in the style of the demo trades' ids."""
    sid, coin, d, slot = str(entry_key).split(":", 3)
    when = iso(to_ms(slot)) or slot
    return f"P-{sid}-{coin}-{'L' if int(d) > 0 else 'S'}-{when[2:4]}{when[5:7]}{when[8:10]}{when[11:13]}"


def corrected(t: dict, fixes) -> dict:
    """Version 2's own rule: the first correction whose `match` fits is laid over the trade."""
    for c in (fixes or {}).get("corrections", []) if isinstance(fixes, dict) else []:
        m = c.get("match") or {}
        if m and all(t.get(k) == v for k, v in m.items()):
            return {**t, **(c.get("set") or {}), "correction_note": c.get("note", "")}
    return t


class OrderTrades:
    """Trades made with real orders on Binance: the DEMO account (LIVE has the same shape, if Version 2 ever gets such a folder)."""

    def __init__(self, env: str, folder: Path, logs: Path, store: Store):
        self.env, self.folder, self.logs, self.store = env, Path(folder), Path(logs), store
        self.legs, self.journal = JsonFile(self.folder / "exec_legs.json"), JsonFile(self.folder / "exec_journal.json")
        self.fixes, self.safety = JsonFile(self.folder / "corrections.json"), JsonFile(self.logs / "safety_events.json")
        self._orders: dict[str, str] = {}
        self._known: set[str] | None = None
        self._asked_database_ms = None

    def exists(self) -> bool:
        return self.folder.is_dir()

    def again(self) -> None:
        for f in (self.legs, self.journal, self.fixes, self.safety):
            f.again()
        self._orders, self._known = {}, None

    def funding_known_until(self) -> int | None:
        """Up to when Version 2 has read the funding payments of the account."""
        d = self.legs.data if isinstance(self.legs.data, dict) else {}
        return to_ms((d.get("funding") or {}).get("checked_until"))

    def look(self, now_ms: int) -> None:
        self._read_logs()
        fixed = self.fixes.look()
        if (self.legs.look() or fixed) and isinstance(self.legs.data, dict):
            self._read_trades(now_ms)
        known = self.store.ids(self.env)
        if (self.journal.look() or known != self._known) and isinstance(self.journal.data, dict):
            self._read_orders(known)
        self._known = known
        if self.safety.look() and isinstance(self.safety.data, list):
            for e in self.safety.data:
                if e.get("kind") in ALERTS:
                    self.store.put(self.env, "safety", f"{e.get('time')}|{e.get('kind')}|{e.get('text')}", None, to_ms(e.get("time")), _pick(e, "time", "kind", "text"))

    # ------------------------------------------------------------------ trades
    def _read_trades(self, now_ms: int) -> None:
        d = self.legs.data
        legs, closed = [g for g in (d.get("legs") or {}).values() if isinstance(g, dict)], [t for t in d.get("trades") or [] if isinstance(t, dict)]
        for g in legs:
            tid = (g.get("ids") or {}).get("E")
            if not tid or not g.get("entry_price"):                    # planned, or not known yet whether it filled: not a trade so far
                continue
            self.store.saw_open(self.env, tid, g.get("key"), now_ms)
            self.store.put(self.env, "opened", tid, tid, to_ms(g.get("entry_time")), _pick(
                g, "key", "sid", "name", "coin", "symbol", "dir", "qty", "entry_price", "entry_ms", "entry_time", "sl_price", "tp_price", "state", "manual"))
            for m in g.get("stop_moves") or []:
                self.store.put(self.env, "stop_move", str(m.get("new_id") or m.get("time")), tid, to_ms(m.get("time")), _pick(m, "time", "old", "new", "new_id"))
            for m in g.get("target_moves") or []:
                self.store.put(self.env, "target_move", f"{tid}|{m.get('time')}", tid, to_ms(m.get("time")), _pick(m, "time", "old", "new"))
        overflow = len(closed) >= KEPT_TRADES and self.store.trade(self.env, str(closed[0].get("trade_id"))) is None
        self._closed(closed, now_ms)
        # reconciliation: trades this monitor knows as open that the file does not show any more; or the oldest trade in a full file is new to the
        # monitor, so older ones may have dropped out of it since the last look
        open_now = {(g.get("ids") or {}).get("E") for g in legs}
        lost = self.store.ids(self.env, "open") - open_now
        if (lost or overflow) and (self._asked_database_ms is None or now_ms - self._asked_database_ms >= 600_000):
            self._asked_database_ms = now_ms
            self._closed(self._from_database(), now_ms, from_database=True)

    def _closed(self, trades: list[dict], now_ms: int, from_database: bool = False) -> None:
        for t in trades:
            tid = t.get("trade_id")
            exit_ms = t.get("exit_ms") or to_ms(t.get("time"))
            if not tid or exit_ms is None or self.store.report(self.env, tid) is not None:       # already reported: finished with
                continue
            if from_database and self.store.records(self.env, tid).get("closed"):                   # the JSON file is newer than the database copy
                continue
            t = corrected(t, self.fixes.data)
            self.store.put(self.env, "closed", tid, tid, exit_ms, {k: v for k, v in t.items() if k not in ("assumed_cost", "pside")})
            if self.store.saw_closed(self.env, tid, t.get("key"), int(exit_ms), now_ms):
                log.info("%s %s has closed", self.env, tid)

    def _from_database(self) -> list[dict]:
        """Every closed trade since the first start of the monitor, from Version 2's own database. Its bytes are read like any other file and opened in
        this program's memory: the file itself is never opened as a database, so no lock of ours can ever make the bot wait."""
        path, journal = self.folder / "trades.db", self.folder / "trades.db-journal"
        since = iso(int(self.store.meta(f"since:{self.env}") or 0))
        try:
            before, writing = path.stat(), journal.exists()
            raw = path.read_bytes()
            after = path.stat()
            if writing or journal.exists() or (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size):
                raise OSError("it is being written")
            with closing(sqlite3.connect(":memory:")) as c:
                c.deserialize(raw)
                if c.execute("PRAGMA application_id").fetchone()[0] != V2_DATABASE:
                    return []
                rows = c.execute("SELECT raw_json FROM trades WHERE closed_at >= ? ORDER BY closed_at", (since[:19],)).fetchall()
            return [json.loads(r[0]) for r in rows]
        except (sqlite3.Error, ValueError, OSError) as e:
            log.warning("Version 2's trade database could not be read now (%s); tried again later", type(e).__name__)
            return []

    # ------------------------------------------------------------------ orders
    def _read_orders(self, known: set[str]) -> None:
        for r in self.journal.data.get("records") or []:
            cid = str(r.get("client_id") or "")
            tid = trade_of_order(cid)
            if tid is None or tid not in known:
                continue
            rec = dict(_pick(r, "client_id", "kind", "time", "status", "reason", "note", "error", "why", "fill"),
                       **_pick(r.get("request") or {}, "quantity", "triggerPrice", "type"))
            text = json.dumps(rec, sort_keys=True, default=str)
            if self._orders.get(cid) != text:
                self.store.put(self.env, "order", cid, tid, to_ms(r.get("time")), json.loads(text))
                self._orders[cid] = text

    # ------------------------------------------------------------------ Claude: questions, answers, actions
    def _read_logs(self) -> None:
        for name in LOGS:
            path, place, more = self.logs / name, f"{self.env}:{name}", True
            while more:
                offset, head = self.store.file_position(place)
                try:
                    recs, new_offset, new_head, more = new_lines(path, offset, head)
                except OSError:                                         # not there yet, or not readable now
                    break
                for r in recs:
                    self._log_record(r)
                if (new_offset, new_head) != (offset, head):
                    self.store.set_file_position(place, new_offset, new_head)

    def _log_record(self, r: dict) -> None:
        kind, trade = r.get("kind"), r.get("trade")
        if not trade or kind not in ("trigger", "milestone", "ask", "decision", "action_start", "action"):
            return
        if kind == "trigger":
            seen = (r.get("picture") or {}).get("observed") or {}
            rec = dict(_pick(r, "id", "time"), reasons=r.get("reasons") or [], **_pick(seen, "price", "profit"))
        elif kind == "milestone":
            rec = dict(_pick(r, "id", "milestone", "evidence", "price", "profit"), time=r.get("at"))
        elif kind == "ask":
            rec = _pick(r, "id", "trigger", "attempt", "time", "mode")
        elif kind == "decision":
            rec = _pick(r, "id", "trigger", "attempt", "time", "answered_at", "mode", "outcome", "code", "why", "decision", "stop_price", "model_reason",
                        "trigger_reasons", "act", "charged")
        else:
            rec = _pick(r, "id", "trigger", "attempt", "time", "mode", "decision", "decision_id", "stop_from", "stop_to", "target_from", "target_to",
                        "price", "atr", "done", "result", "code", "why")
        self.store.put(self.env, kind, r["id"], str(trade), to_ms(rec.get("time")), rec)


class PaperTrades:
    """The simulated book. It never sends an order, asks no Claude, and its costs are estimates."""
    env = "PAPER"

    def __init__(self, path: Path, store: Store):
        self.file, self.store = JsonFile(path), store

    def exists(self) -> bool:
        return self.file.path.exists()

    def again(self) -> None:
        self.file.again()

    def funding_known_until(self) -> None:
        return None

    def look(self, now_ms: int) -> None:
        if not self.file.look() or not isinstance(self.file.data, dict):
            return
        for p in (self.file.data.get("positions") or {}).values():
            if p.get("entry_key"):
                tid = paper_id(p["entry_key"])
                self.store.saw_open(self.env, tid, p.get("key"), now_ms)
                self.store.put(self.env, "opened", tid, tid, to_ms(p.get("entry_time")), p)
        for t in self.file.data.get("closed") or []:
            if not t.get("entry_key") or to_ms(t.get("exit_time")) is None:
                continue
            tid = paper_id(t["entry_key"])
            if self.store.report(self.env, tid) is None:
                self.store.put(self.env, "closed", tid, tid, to_ms(t["exit_time"]), t)
                self.store.saw_closed(self.env, tid, t.get("key"), to_ms(t["exit_time"]), now_ms)


class Collector:
    def __init__(self, state_dir: Path, store: Store):
        self.state, self.store = Path(state_dir), store
        self.sources = [OrderTrades("DEMO", self.state / "demo_exec", self.state, store), PaperTrades(self.state / "live_state.json", store),
                        OrderTrades("LIVE", self.state / "live_exec", self.state / "live_exec", store)]     # (Version 2 has no live mode today)
        self.marker, self.problem = JsonFile(self.state / MARKER), "not looked yet"

    def source(self, env: str):
        return next(s for s in self.sources if s.env == env)

    def look(self, now_ms: int) -> bool:
        """One look at everything. -> False when this is not (yet) Version 2's state folder: then nothing else in it is opened."""
        self.marker.look()
        if not isinstance(self.marker.data, dict) or self.marker.data.get("instance") != "v2":
            self.problem = f"{self.state} is not Version 2's state folder ({MARKER} {self.marker.problem or 'says something else'})"
            return False
        self.problem = ""
        for s in self.sources:
            if not s.exists():
                continue
            try:
                with self.store.together():
                    if self.store.meta(f"since:{s.env}") is None:
                        self.store.set_meta(f"since:{s.env}", now_ms)       # what had closed before this moment is not news
                    s.look(now_ms)
            except BaseException:
                s.again()                                                   # nothing of this look was kept: the next one takes everything again
                raise
        return True
