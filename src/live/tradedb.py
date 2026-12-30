"""SQLite copy of everything the demo executor records: closed trades, orders and safety events (state_v2/demo_exec/trades.db).

The JSON files stay the bot's working memory (restart recovery reads them). This database is a second, permanent copy for reading,
sharing and SQL: nothing is trimmed from it, and the bot never reads it to decide anything (its order records are read once, to put back a
damaged journal, and trading is then halted). A database problem is logged and
ignored, so it can never stop trading. At every start the JSON records are copied in again, which fills any gap.

Version 2 has its own database. Every file it writes carries Version 2's mark in the SQLite header, and a file is refused, unread and
unchanged, when it lies outside Version 2's own state folder or belongs to anything else (Version 1's database, for example).
This is the only module that may open an SQLite file.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from .instance import NotOurState, require_inside
from .results import normalize

log = logging.getLogger("live.tradedb")

DB_FILE = "trades.db"
APP_ID = 0x56325444              # "V2TD" in the SQLite header (PRAGMA application_id): this file was written by Version 2
SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
  closed_at TEXT NOT NULL, position_key TEXT NOT NULL, opened_at TEXT, strategy TEXT, coin TEXT, side TEXT, qty REAL,
  entry_price REAL, exit_price REAL, gross_pnl REAL, fees REAL, net_pnl REAL, reason TEXT, closed_by TEXT, hold_hours REAL,
  pnl_source TEXT, entry_slippage_usd REAL, exit_slippage_usd REAL, entry_fee REAL, exit_fee REAL, funding REAL,
  entry_order_id INTEGER, exit_order_id INTEGER, trade_id TEXT,
  is_test INTEGER NOT NULL, raw_json TEXT NOT NULL, PRIMARY KEY (closed_at, position_key));
CREATE TABLE IF NOT EXISTS orders (
  client_id TEXT PRIMARY KEY, time TEXT, kind TEXT, strategy TEXT, coin TEXT, side TEXT, order_type TEXT, qty REAL,
  trigger_price REAL, status TEXT, fill_price REAL, fill_qty REAL, fee REAL, raw_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS safety_events (time TEXT, kind TEXT, text TEXT, PRIMARY KEY (time, kind, text));
CREATE VIEW IF NOT EXISTS strategy_summary AS
  SELECT strategy, COUNT(*) AS trades, SUM(net_pnl > 0) AS wins, ROUND(100.0 * SUM(net_pnl > 0) / COUNT(net_pnl), 1) AS win_rate_pct,
         ROUND(SUM(fees), 4) AS fees, ROUND(SUM(funding), 4) AS funding, ROUND(SUM(net_pnl), 4) AS net_pnl
  FROM trades WHERE is_test = 0 GROUP BY strategy;
"""


def _f(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _trade_row(t: dict) -> tuple:
    hold = _f(t.get("hold_hours"))
    opened = t["entry_time"] if t.get("entry_time") else None if hold is None else (pd.Timestamp(t["time"]) - pd.Timedelta(hours=hold)).isoformat(timespec="seconds")
    return (t["time"], t["key"], opened, t.get("strategy"), t.get("coin"), t.get("side"), _f(t.get("qty")), _f(t.get("entry_price")),
            _f(t.get("exit_price")), _f(t.get("gross_pnl")), _f(t.get("fees")), _f(t.get("net_pnl")), t.get("reason"), t.get("closed_by"),
            hold, t.get("pnl_source"), _f(t.get("entry_slippage_usd")), _f(t.get("exit_slippage_usd")), _f(t.get("entry_fee")), _f(t.get("exit_fee")),
            _f(t.get("funding")), t.get("entry_order_id"), t.get("exit_order_id"), t.get("trade_id"),
            int(normalize(t) is None), json.dumps(t, default=str))


def _order_row(r: dict) -> tuple:
    q, fill = r.get("request") or {}, r.get("fill") or {}
    return (r["client_id"], r.get("time"), r.get("kind"), r.get("strategy"), r.get("coin"), q.get("side"), q.get("type"),
            _f(q.get("quantity")), _f(q.get("triggerPrice")), r.get("status"), _f(fill.get("avg_price")), _f(fill.get("qty")),
            _f(fill.get("fee")), json.dumps(r, default=str))


class NotOurDatabase(RuntimeError):
    """The file is not one of Version 2's databases. It is never opened for writing, replaced or deleted."""


def owner(path: Path) -> str:
    """'new' (no file, or empty) | 'v2' | 'unmarked' (an SQLite file without a mark) | 'foreign'. Looks at the 100-byte file header only."""
    try:
        with open(path, "rb") as f:
            head = f.read(100)
    except FileNotFoundError:
        return "new"
    if not head:
        return "new"
    if len(head) < 100 or not head.startswith(b"SQLite format 3\0"):
        return "foreign"
    mark = int.from_bytes(head[68:72], "big")
    return "v2" if mark == APP_ID else "unmarked" if mark == 0 else "foreign"


def _read_only(path: Path, timeout: float = 10.0):
    return closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout))


class TradeDB:
    def __init__(self, path: Path, state_dir: Path | None):
        """state_dir: the marked Version 2 state folder that must contain the file. None only for a copy made for sharing."""
        self.path, self.state_dir = Path(path), None if state_dir is None else Path(state_dir)
        self.problem: str | None = None            # why the last write was not done

    def _only_v2_records(self) -> bool:
        """A database from before the mark existed counts as Version 2's when every order and trade in it carries Version 2's id ending."""
        try:
            with _read_only(self.path) as c:
                ids = [r[0] for r in c.execute("SELECT client_id FROM orders UNION ALL SELECT trade_id FROM trades")]
        except sqlite3.Error:
            return False
        return bool(ids) and all((i or "").endswith("-V2") for i in ids)

    def check(self) -> str:
        """Raises NotOurState / NotOurDatabase unless this file may be written by Version 2. The place is checked before the file is touched."""
        if self.state_dir is not None:
            require_inside(self.path, self.state_dir)
        who = owner(self.path)
        if who in ("new", "v2") or (who == "unmarked" and self.state_dir is not None and self._only_v2_records()):
            return who
        raise NotOurDatabase(f"{self.path} was not written by Version 2, so it is left as it is")

    def write(self, trades=(), orders=(), events=()) -> bool:
        """Insert or update the given records in one transaction. Never raises; returns False (and logs) on any problem."""
        try:
            mark = "" if self.check() == "v2" else f"PRAGMA application_id = {APP_ID};"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=2.0)) as c, c:
                c.executescript(f"BEGIN IMMEDIATE; {mark} {SCHEMA}")
                c.executemany(f"INSERT OR REPLACE INTO trades VALUES ({','.join('?' * 26)})", [_trade_row(t) for t in trades])
                c.executemany(f"INSERT OR REPLACE INTO orders VALUES ({','.join('?' * 14)})", [_order_row(r) for r in orders])
                c.executemany("INSERT OR IGNORE INTO safety_events VALUES (?,?,?)", [(e["time"], e["kind"], e["text"]) for e in events])
            self.problem = None
            return True
        except Exception as e:  # noqa: BLE001  (a copy for reading must never disturb trading)
            text = f"{type(e).__name__}: {e}"
            if text != self.problem or not isinstance(e, (NotOurState, NotOurDatabase)):      # a refused file is refused at every write: say it once
                log.error("trade database not updated (%s)", text)
            self.problem = text
            return False

    def order_records(self) -> list[dict]:
        """Every order record as the journal had it. Used only to put back a damaged journal. Unreadable = none (never raises)."""
        try:
            if self.check() == "new":
                return []
            with _read_only(self.path) as c:
                return [json.loads(r[0]) for r in c.execute("SELECT raw_json FROM orders ORDER BY time")]
        except Exception as e:  # noqa: BLE001
            log.error("the order copies could not be read (%s: %s)", type(e).__name__, e)
            return []

    def counts(self) -> dict:
        self.check()
        with _read_only(self.path) as c:
            return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("trades", "orders", "safety_events")}

    def backup(self, target: Path) -> None:
        """A consistent, checked copy, safe while the bot is writing. Never replaces a file that is not Version 2's."""
        self.check()
        TradeDB(target, None).check()
        with _read_only(self.path) as src, closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
            dst.execute(f"PRAGMA application_id = {APP_ID}")
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError(f"the copy {target} is damaged")
