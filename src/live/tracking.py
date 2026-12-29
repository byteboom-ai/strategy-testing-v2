"""Phase 3 records: what the trade manager knows about each open trade (manage.json) and the trigger log (triggers.jsonl).

Both live in Version 2's state folder and nowhere else. This file never reads or writes the executor's ledger, journal or
safety files, and it cannot send anything to Binance.

  manage.json      written completely to a temporary file, then swapped in. The copy it replaces is kept as manage.bak.json.
  triggers.jsonl   one record per line, only ever appended. Every record has a fixed id, and an id is written at most once.
  decisions.jsonl  the same, for what the (mock) advisor was asked and what became of its answer (Phase 4).

Loading never raises for a missing or damaged file. It says what it found in `notes`, and:
  state_lost    manage.json and its backup were both missing or unreadable;
  log_missing   triggers.jsonl was missing or unreadable when the program started.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
from pathlib import Path

from .fsutil import replace_with_retry

log = logging.getLogger("live.manage")
STATE_FILE, BACKUP_FILE, LOG_FILE, DAMAGED_FILE = "manage.json", "manage.bak.json", "triggers.jsonl", "triggers.damaged.txt"
DECISION_FILE, DECISION_DAMAGED_FILE = "decisions.jsonl", "decisions.damaged.txt"


class Log:
    """An append-only file of JSON lines. A line that cannot be read is skipped, left in the file and copied aside."""

    def __init__(self, path: Path, damaged: Path):
        self.path, self.damaged_path = Path(path), Path(damaged)
        self.logged: dict[str, dict] = {}          # id -> record, everything readable in the file
        self.notes: list[str] = []
        self.missing = False                       # missing or unreadable when the program started
        self._ends_clean = True
        self._read()

    def _read(self) -> None:
        if not self.path.exists():
            self.missing = True
            return
        try:
            raw = self.path.read_bytes()
        except OSError as e:
            self.missing = True
            self.notes.append(f"{self.path.name} cannot be read ({type(e).__name__})")
            return
        self._ends_clean = not raw or raw.endswith(b"\n")
        bad = []
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                rec = json.loads(line.decode("utf-8"))
                if not isinstance(rec, dict) or not isinstance(rec.get("id"), str):
                    raise ValueError("not a record")
                self.logged.setdefault(rec["id"], rec)
            except Exception:  # noqa: BLE001
                bad.append(line)
        if bad:
            self._keep_aside(bad)
            self.notes.append(f"{self.path.name}: {len(bad)} line(s) cannot be read. They stay in the file, a copy is in {self.damaged_path.name}, and they are skipped")

    def _keep_aside(self, lines: list[bytes]) -> None:
        try:
            have = self.damaged_path.read_bytes() if self.damaged_path.exists() else b""
            new = [x for x in lines if x not in have]
            if new:
                with open(self.damaged_path, "ab") as f:
                    f.write(b"\n".join(new) + b"\n")
        except OSError:
            pass

    def append(self, rec: dict) -> bool:
        """Add one record. False when a record with this id is already in the file (then nothing is written)."""
        if rec["id"] in self.logged:
            return False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "ab") as f:
            f.write((b"" if self._ends_clean else b"\n") + json.dumps(rec, separators=(",", ":")).encode("utf-8") + b"\n")
            f.flush()
            os.fsync(f.fileno())
        self._ends_clean = True
        self.logged[rec["id"]] = rec
        return True


class Store:
    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.path, self.bak = self.folder / STATE_FILE, self.folder / BACKUP_FILE
        self.log_path, self.damaged_path = self.folder / LOG_FILE, self.folder / DAMAGED_FILE
        self.trades: dict[str, dict] = {}
        self.state_lost = False
        self._log = Log(self.log_path, self.damaged_path)
        self.logged, self.log_missing = self._log.logged, self._log.missing      # id -> record, everything readable in the trigger log
        self.notes: list[str] = list(self._log.notes)
        self._read_state()

    # ------------------------------------------------------------------ manage.json
    def _read_state(self) -> None:
        for p in (self.path, self.bak):
            if not p.exists():
                continue
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(d, dict) or not isinstance(d.get("trades"), dict) or not all(isinstance(v, dict) for v in d["trades"].values()):
                    raise ValueError("not a manage file")
                self.trades = d["trades"]
                if p == self.bak:
                    self.notes.append(f"{STATE_FILE} was missing or damaged: the backup copy is used, then the trigger log is re-read for anything newer")
                return
            except Exception as e:  # noqa: BLE001
                aside = p.with_name(p.name + ".damaged")
                try:
                    shutil.copyfile(p, aside)
                except OSError:
                    pass
                self.notes.append(f"{p.name} cannot be read ({type(e).__name__}); a copy is kept as {aside.name}")
        self.state_lost = True

    def save(self) -> None:
        """A crash leaves the old file, the new file, or (for a moment) only the backup. Never half a file."""
        self.folder.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(version=1, trades=self.trades), f, indent=1)
            f.flush()
            os.fsync(f.fileno())
        if self.path.exists():
            replace_with_retry(self.path, self.bak)
        replace_with_retry(tmp, self.path)

    # ------------------------------------------------------------------ triggers.jsonl
    def append(self, rec: dict) -> bool:
        """Add one record to the trigger log. False when a record with this id is already there (then nothing is written)."""
        return self._log.append(rec)

    def records(self, trade_id: str, kind: str | None = None) -> list[dict]:
        return [r for r in self.logged.values() if r.get("trade") == trade_id and (kind is None or r.get("kind") == kind)]
