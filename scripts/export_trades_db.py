"""Write one shareable SQLite file with all demo trades, orders and safety events. Read-only on Version 2's state folder: sends no orders.

    python scripts/export_trades_db.py                      # -> exports/trades_v2.db
    python scripts/export_trades_db.py path/to/copy.db
"""
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.live.executor import apply_corrections  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402
from src.live.tradedb import DB_FILE, TradeDB  # noqa: E402


def load(p: Path, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def export(state: Path, out: Path) -> dict:
    folder = state / "demo_exec"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.unlink(missing_ok=True)
    if (folder / DB_FILE).exists():
        TradeDB(folder / DB_FILE).backup(out)                    # holds trades the JSON file has already dropped
    trades = apply_corrections(load(folder / "exec_legs.json", {}).get("trades", []), folder)
    ok = TradeDB(out).write(trades, load(folder / "exec_journal.json", {}).get("records", []), load(state / "safety_events.json", []))
    if not ok:
        raise SystemExit("export failed (see the message above)")
    with closing(sqlite3.connect(out)) as c:
        return {t: c.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("trades", "orders", "safety_events")}


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "exports" / "trades_v2.db"
    print(f"{target}: {export(LiveSettings.from_env().state_dir, target)}")
