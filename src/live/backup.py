"""A daily copy of Version 2's own trading records: state_v2/backups/<date>/<folder>/ (the database and the JSON files).

One copy per UTC day. Nothing is ever deleted or replaced here, and only Version 2's own state folder is read or written.
"""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

import pandas as pd

from .fsutil import replace_with_retry
from .instance import require_inside
from .tradedb import DB_FILE, TradeDB

log = logging.getLogger("live.backup")

BACKUP_FOLDER = "backups"


def daily_backup(state_dir: Path, folder: Path, now) -> Path | None:
    """Copy the records in `folder` once per day. -> the new copy, or None (already there, nothing to copy, or it failed). Never raises."""
    state_dir, folder = Path(state_dir), Path(folder)
    day = pd.Timestamp(now).tz_convert("UTC").strftime("%Y-%m-%d")
    target = state_dir / BACKUP_FOLDER / day / folder.name
    tmp = target.with_name(target.name + ".partial")
    try:
        require_inside(folder, state_dir)
        require_inside(target, state_dir)
        files = sorted(folder.glob("*.json"))
        if target.exists() or not (files or (folder / DB_FILE).exists()):
            return None
        shutil.rmtree(tmp, ignore_errors=True)                   # an unfinished copy of ours, from a run that ended half-way
        tmp.mkdir(parents=True)
        for f in files:
            shutil.copy2(f, tmp / f.name)
        if (folder / DB_FILE).exists():
            TradeDB(folder / DB_FILE, state_dir).backup(tmp / DB_FILE)
        replace_with_retry(tmp, target)
        return target
    except Exception as e:  # noqa: BLE001  (a backup must never disturb trading)
        log.error("daily backup not made (%s: %s)", type(e).__name__, e)
        return None
