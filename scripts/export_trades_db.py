"""Write one shareable SQLite file with all demo trades, orders and safety events. Read-only on Version 2's state folder: sends no orders.

    python scripts/export_trades_db.py                      # -> exports/trades_v2.db
    python scripts/export_trades_db.py path/to/copy.db

It reads only Version 2's own state folder. An existing file is replaced only when it is an earlier export inside Version 2's exports/ folder.
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EXPORTS = ROOT / "exports"
sys.path.insert(0, str(ROOT))

from src.live.executor import apply_corrections  # noqa: E402
from src.live.instance import NotOurState, check_state_dir  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402
from src.live.tradedb import DB_FILE, NotOurDatabase, TradeDB, owner  # noqa: E402


def load(p: Path, default):
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def export(state: Path, out: Path) -> dict:
    folder = state / "demo_exec"
    check_state_dir(state)
    if out.exists():                                             # looked at only inside our own folder; a file anywhere else is left alone, unopened
        if not out.resolve().is_relative_to(EXPORTS.resolve()) or owner(out) != "v2":
            raise NotOurDatabase(f"{out} already exists and is not an earlier Version 2 export: it was left as it is. Choose a new file name")
        out.unlink()
    out.parent.mkdir(parents=True, exist_ok=True)
    if (folder / DB_FILE).exists():
        TradeDB(folder / DB_FILE, state).backup(out)             # holds trades the JSON file has already dropped
    trades = apply_corrections(load(folder / "exec_legs.json", {}).get("trades", []), folder)
    ok = TradeDB(out, None).write(trades, load(folder / "exec_journal.json", {}).get("records", []), load(state / "safety_events.json", []))
    if not ok:
        raise SystemExit("export failed (see the message above)")
    return TradeDB(out, None).counts()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else EXPORTS / "trades_v2.db"
    try:
        print(f"{target}: {export(LiveSettings.from_env().state_dir, target)}")
    except (NotOurState, NotOurDatabase) as e:
        raise SystemExit(f"STOPPED: {e}") from None
