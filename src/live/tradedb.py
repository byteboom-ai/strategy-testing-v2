"""SQLite copy of everything the demo executor records: closed trades, orders and safety events (state_v2/demo_exec/trades.db).

The JSON files stay the bot's working memory (restart recovery reads them). This database is a second, permanent copy for reading,
sharing and SQL: nothing is trimmed from it, and the bot never reads it to decide anything. A database problem is logged and
ignored, so it can never stop trading. At every start the JSON records are copied in again, which fills any gap.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd

from .results import normalize

log = logging.getLogger("live.tradedb")

DB_FILE = "trades.db"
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


class TradeDB:
    def __init__(self, path: Path):
        self.path = Path(path)

    def write(self, trades=(), orders=(), events=()) -> bool:
        """Insert or update the given records in one transaction. Never raises; returns False (and logs) on any problem."""
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=2.0)) as c, c:
                c.executescript(SCHEMA)
                c.executemany(f"INSERT OR REPLACE INTO trades VALUES ({','.join('?' * 26)})", [_trade_row(t) for t in trades])
                c.executemany(f"INSERT OR REPLACE INTO orders VALUES ({','.join('?' * 14)})", [_order_row(r) for r in orders])
                c.executemany("INSERT OR IGNORE INTO safety_events VALUES (?,?,?)", [(e["time"], e["kind"], e["text"]) for e in events])
            return True
        except Exception as e:  # noqa: BLE001  (a copy for reading must never disturb trading)
            log.error("trade database not updated (%s: %s)", type(e).__name__, e)
            return False

    def backup(self, target: Path) -> None:
        """A consistent copy, safe while the bot is writing."""
        with closing(sqlite3.connect(self.path, timeout=10.0)) as src, closing(sqlite3.connect(target)) as dst:
            src.backup(dst)
