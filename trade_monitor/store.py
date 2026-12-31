"""The monitor's own memory: one SQLite file (data/monitor.db). Nothing of Version 2 is ever opened here.

  trades    every trade seen, by environment (DEMO / LIVE) and trade id. Rows marked PAPER are from the simulated trades Version 2 kept until
            31 December 2026: they stay where they are, and nothing shows or reports them
  records   what Version 2 wrote about it: its opening, orders, Claude questions, answers, actions ... each kept once under its own id
  files     how far each log of Version 2 has been read
  reports   at most ONE row per trade (primary key), with its state:

    old           it had already closed before the monitor ran for the first time: not sent
    muted         its environment is not in TRADE_MONITOR_REPORT: not sent
    pending       ready, waits for Discord
    sending       written just before the request goes out. A row found like this at a start = the program ended in that moment
    sent          Discord confirmed it
    unconfirmed   the request went out and no answer came back: it may have arrived. NOT sent again by itself (that could be a duplicate)
    failed        Discord refused the content
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from .config import ENVIRONMENTS

DB_FILE = "monitor.db"
APP_ID = 0x544D4F4E                      # "TMON" in the file header: this file belongs to the trade monitor
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS files (name TEXT PRIMARY KEY, offset INTEGER NOT NULL, head BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS trades (
  env TEXT NOT NULL, trade_id TEXT NOT NULL, key TEXT, status TEXT NOT NULL, first_seen_ms INTEGER NOT NULL, exit_ms INTEGER, closed_seen_ms INTEGER,
  PRIMARY KEY (env, trade_id));
CREATE TABLE IF NOT EXISTS records (
  env TEXT NOT NULL, source TEXT NOT NULL, rec_id TEXT NOT NULL, trade_id TEXT, time_ms INTEGER, data TEXT NOT NULL,
  PRIMARY KEY (env, source, rec_id));
CREATE INDEX IF NOT EXISTS records_of_trade ON records (env, trade_id);
CREATE TABLE IF NOT EXISTS reports (
  env TEXT NOT NULL, trade_id TEXT NOT NULL, status TEXT NOT NULL, made_ms INTEGER NOT NULL, exit_ms INTEGER, payload TEXT, attachment TEXT,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, message_id TEXT, sent_ms INTEGER, PRIMARY KEY (env, trade_id));
"""


class NotOurFile(RuntimeError):
    pass


class Store:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / DB_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        mark = self.db.execute("PRAGMA application_id").fetchone()[0]
        if mark != APP_ID:
            if mark or self.db.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]:
                self.db.close()
                raise NotOurFile(f"{self.path} was not made by the trade monitor, so it is left as it is")
            self.db.execute(f"PRAGMA application_id = {APP_ID}")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    @contextmanager
    def together(self):
        """Everything inside is written, or nothing of it."""
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.execute("ROLLBACK")
            raise
        self.db.execute("COMMIT")

    # ------------------------------------------------------------------ small facts
    def meta(self, name: str) -> str | None:
        r = self.db.execute("SELECT value FROM meta WHERE name = ?", (name,)).fetchone()
        return None if r is None else r[0]

    def set_meta(self, name: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (name, str(value)))

    def file_position(self, name: str) -> tuple[int, bytes]:
        r = self.db.execute("SELECT offset, head FROM files WHERE name = ?", (name,)).fetchone()
        return (0, b"") if r is None else (r[0], bytes(r[1]))

    def set_file_position(self, name: str, offset: int, head: bytes) -> None:
        self.db.execute("INSERT OR REPLACE INTO files VALUES (?, ?, ?)", (name, offset, head))

    # ------------------------------------------------------------------ records
    def put(self, env: str, source: str, rec_id: str, trade_id: str | None, time_ms: int | None, data: dict) -> None:
        """Keep one record under its own id. The same record again changes nothing; a newer version of it replaces the older one."""
        text = json.dumps(data, separators=(",", ":"), sort_keys=True)
        self.db.execute("INSERT INTO records VALUES (?,?,?,?,?,?) ON CONFLICT (env, source, rec_id) DO UPDATE SET trade_id = excluded.trade_id, "
                        "time_ms = excluded.time_ms, data = excluded.data WHERE data <> excluded.data", (env, source, rec_id, trade_id, time_ms, text))

    def records(self, env: str, trade_id: str) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for r in self.db.execute("SELECT source, data FROM records WHERE env = ? AND trade_id = ? ORDER BY time_ms, rowid", (env, trade_id)):
            out.setdefault(r[0], []).append(json.loads(r[1]))
        return out

    def notices(self, env: str, start_ms: int, end_ms: int) -> list[dict]:
        """Safety notices of that time. They name a strategy and coin, not a trade id."""
        return [json.loads(r[0]) for r in self.db.execute("SELECT data FROM records WHERE env = ? AND source = 'safety' AND time_ms BETWEEN ? AND ? "
                                                          "ORDER BY time_ms, rowid", (env, start_ms, end_ms))]

    # ------------------------------------------------------------------ trades
    def trade(self, env: str, trade_id: str):
        return self.db.execute("SELECT * FROM trades WHERE env = ? AND trade_id = ?", (env, trade_id)).fetchone()

    def find(self, trade_id: str) -> list:
        return self.db.execute("SELECT * FROM trades WHERE trade_id = ?", (trade_id,)).fetchall()

    def ids(self, env: str, status: str | None = None) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT trade_id FROM trades WHERE env = ? AND (? IS NULL OR status = ?)", (env, status, status))}

    def saw_open(self, env: str, trade_id: str, key: str, now_ms: int) -> None:
        self.db.execute("INSERT OR IGNORE INTO trades (env, trade_id, key, status, first_seen_ms) VALUES (?,?,?,'open',?)", (env, trade_id, key, now_ms))

    def saw_closed(self, env: str, trade_id: str, key: str, exit_ms: int, now_ms: int) -> bool:
        """-> True when this is the first time the trade is seen closed."""
        t = self.trade(env, trade_id)
        if t is None:
            self.db.execute("INSERT INTO trades VALUES (?,?,?,'closed',?,?,?)", (env, trade_id, key, now_ms, exit_ms, now_ms))
            return True
        self.db.execute("UPDATE trades SET status = 'closed', exit_ms = ?, closed_seen_ms = COALESCE(closed_seen_ms, ?) WHERE env = ? AND trade_id = ?",
                        (exit_ms, now_ms, env, trade_id))
        return t["status"] != "closed"

    def unreported(self) -> list:
        """Closed trades without a report row, the oldest exit first."""
        return self.db.execute("SELECT t.* FROM trades t LEFT JOIN reports r USING (env, trade_id) WHERE t.status = 'closed' AND r.trade_id IS NULL "
                               "ORDER BY t.exit_ms, t.trade_id").fetchall()

    # ------------------------------------------------------------------ reports
    def report(self, env: str, trade_id: str):
        return self.db.execute("SELECT * FROM reports WHERE env = ? AND trade_id = ?", (env, trade_id)).fetchone()

    def add_report(self, env: str, trade_id: str, status: str, exit_ms, now_ms: int, payload: dict | None = None, attachment: str | None = None) -> bool:
        """False when this trade already has its report row: there is never a second one."""
        c = self.db.execute("INSERT OR IGNORE INTO reports (env, trade_id, status, made_ms, exit_ms, payload, attachment) VALUES (?,?,?,?,?,?,?)",
                            (env, trade_id, status, now_ms, exit_ms, None if payload is None else json.dumps(payload), attachment))
        return c.rowcount == 1

    def pending(self) -> list:
        return self.db.execute("SELECT * FROM reports WHERE status = 'pending' ORDER BY exit_ms, trade_id").fetchall()

    def by_status(self, *status: str) -> list:
        return self.db.execute(f"SELECT * FROM reports WHERE status IN ({','.join('?' * len(status))}) ORDER BY exit_ms, trade_id", status).fetchall()

    def counts(self) -> dict[str, int]:
        return {r[0]: r[1] for r in self.db.execute(f"SELECT status, COUNT(*) FROM reports WHERE env IN ({','.join('?' * len(ENVIRONMENTS))}) GROUP BY status", ENVIRONMENTS)}

    def claim(self, env: str, trade_id: str) -> bool:
        """pending -> sending, in one step. Only the one who gets True may send."""
        return self.db.execute("UPDATE reports SET status = 'sending', attempts = attempts + 1 WHERE env = ? AND trade_id = ? AND status = 'pending'",
                               (env, trade_id)).rowcount == 1

    def settle(self, env: str, trade_id: str, status: str, error: str | None = None, message_id: str | None = None, sent_ms: int | None = None) -> None:
        self.db.execute("UPDATE reports SET status = ?, last_error = ?, message_id = COALESCE(?, message_id), sent_ms = COALESCE(?, sent_ms) "
                        "WHERE env = ? AND trade_id = ?", (status, error, message_id, sent_ms, env, trade_id))

    def interrupted(self) -> list:
        """At a start: reports that were being sent when the program ended. Whether they arrived is not known, so they are not sent again."""
        rows = self.by_status("sending")
        self.db.execute("UPDATE reports SET status = 'unconfirmed', last_error = 'the monitor ended while this was being sent' WHERE status = 'sending'")
        return rows

    def queue_again(self, env: str, trade_id: str, now_ms: int, payload: dict, attachment: str | None, exit_ms) -> bool:
        """A person asks for this report again. Refused while it is on its way."""
        with self.together():
            r = self.report(env, trade_id)
            if r is not None and r["status"] == "sending":
                return False
            self.db.execute("DELETE FROM reports WHERE env = ? AND trade_id = ?", (env, trade_id))
            return self.add_report(env, trade_id, "pending", exit_ms, now_ms, payload, attachment)
