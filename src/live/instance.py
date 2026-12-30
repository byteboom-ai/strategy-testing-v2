"""Which files, orders and positions belong to Version 2, and the check that runs before Version 2 may trade.

  * State folder: V2 only writes into a folder that carries its own marker file (V2_INSTANCE.json). A folder with files but no
    marker (for example Version 1's state/) is refused.
  * First start ever: the demo account must be empty. The result is saved in the marker, so it is never asked again.
  * Every later start: V2's own positions and orders are expected. Anything it cannot match to its own records blocks every new trade.
    If V2 has no open trade, that is a full stop. If it has open trades, it goes on managing those whose coin and side hold nothing
    unexplained (stop-loss, signal exit, time limit) and does not touch a coin and side that does: a person decides there.
  * A different account, own records that cannot be read, and a first start on an account that is not empty always stop it fully.
  * While it runs: the same comparison is made with every new account reading. Something unexplained that two readings in a row show
    is handled like a limited start: no new trades until a person resumes, and its coin and side are not touched.
  * One program at a time: the program that works on the trade records says so in RUNNING.json and renews that every cycle. A second
    program (another start, or close-all doing the work itself) does not begin while that note is fresh.
Nothing here sends an order.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .fsutil import replace_with_retry
from .safety import OUR_ID

INSTANCE = "v2"
MARKER_FILE = "V2_INSTANCE.json"
BACKUP_FOLDER = "backups"                    # daily copies of the records (backup.py)
RUN_FILE = "RUNNING.json"                    # which program works on the trade records right now, and when it last said so
RUN_STALE_S = 180.0                          # a note older than this is from a program that has ended or hangs (a cycle is 20 seconds)
RECORD_FILES = ("ARMED.json", "demo_exec/exec_legs.json", "demo_exec/exec_journal.json", "demo_exec/exec_book.json")
TOL = 1e-9


class NotOurState(RuntimeError):
    """The state folder does not belong to Version 2, or its marker cannot be trusted."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ====================================================================== the marker file
def _write_marker(state_dir: Path, m: dict) -> None:
    """Written to disk completely before it replaces the old one: a crash leaves the old marker or the new one, never half."""
    p = Path(state_dir) / MARKER_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(m, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    replace_with_retry(tmp, p)


def read_marker(state_dir: Path) -> dict | None:
    """The marker, or None when there is none. A marker that is damaged or not ours is an error, never 'first start'."""
    p = Path(state_dir) / MARKER_FILE
    if not p.exists():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        raise NotOurState(f"{p} cannot be read ({type(e).__name__}). Restore it from a backup; do not delete it while V2 has open trades") from e
    if not isinstance(m, dict) or m.get("instance") != INSTANCE:
        raise NotOurState(f"{p} was not written by Version 2")
    return m


def claim_state_dir(state_dir: Path) -> dict:
    """Return the folder's marker; mark a new or empty folder as V2's. Refuses a folder with files V2 did not create."""
    d = Path(state_dir)
    m = read_marker(d)
    if m is not None:
        return m
    if d.exists() and any(x.name != Path(MARKER_FILE).with_suffix(".tmp").name for x in d.iterdir()):
        raise NotOurState(f"{d} already holds files but no Version 2 marker. Version 2 will not use another program's state folder")
    m = dict(instance=INSTANCE, created_at=_now(), first_start=None)
    _write_marker(d, m)
    return m


def check_state_dir(state_dir: Path) -> None:
    """For tools that only look, or that change one file: refuses a folder that holds files but is not Version 2's. Writes nothing."""
    d = Path(state_dir)
    if read_marker(d) is None and d.exists() and any(d.iterdir()):
        raise NotOurState(f"{d} already holds files but no Version 2 marker. Version 2 will not use another program's state folder")


def require_inside(path: Path, state_dir: Path) -> None:
    """The file really lies (links followed) inside a folder that carries Version 2's marker; anything else is refused, unopened."""
    if read_marker(state_dir) is None:
        raise NotOurState(f"{state_dir} carries no Version 2 marker")
    if not Path(path).resolve().is_relative_to(Path(state_dir).resolve()):
        raise NotOurState(f"{path} is outside Version 2's state folder {state_dir}")


def initialized(state_dir: Path) -> bool:
    """True once the first-start check has passed. Damaged or foreign marker = False (no orders)."""
    try:
        m = read_marker(state_dir)
    except NotOurState:
        return False
    return bool(m and m.get("first_start"))


# ====================================================================== one program at a time
def new_run_token() -> str:
    return uuid.uuid4().hex[:16]


def runner(state_dir: Path) -> dict | None:
    """The note of the program that works on the trade records: dict(token, role, pid, beat), or None when there is none.
    A note that cannot be read counts as somebody's, as old as the file is: it is never read as 'nobody'."""
    p = Path(state_dir) / RUN_FILE
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
        return dict(token=str(m["token"]), role=str(m.get("role") or "unknown"), pid=m.get("pid"), beat=float(m["beat"]))
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001
        try:
            return dict(token="", role="unknown", pid=None, beat=p.stat().st_mtime)
        except OSError:
            return None


def other_runner(state_dir: Path, token: str, now: float | None = None, stale: float = RUN_STALE_S) -> dict | None:
    """Another program's note that is still fresh (with `age`, its seconds), or None. A clock that was set back makes a note look
    newer than it is, never older: then this errs toward 'somebody is there'."""
    m = runner(state_dir)
    if m is None or m["token"] == token:
        return None
    age = (time.time() if now is None else now) - m["beat"]
    return dict(m, age=max(age, 0.0)) if age < stale else None


def mark_running(state_dir: Path, role: str, token: str, now: float | None = None) -> None:
    """Write or renew this program's note. Written completely before it replaces the old one."""
    p = Path(state_dir) / RUN_FILE
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(dict(instance=INSTANCE, token=token, role=role, pid=os.getpid(), beat=time.time() if now is None else now), f)
    replace_with_retry(tmp, p)


def clear_running(state_dir: Path, token: str) -> None:
    """Take this program's own note away at its end, so the next one need not wait. Another program's note is never touched."""
    m = runner(state_dir)
    if m is not None and m["token"] == token:
        try:
            (Path(state_dir) / RUN_FILE).unlink()
        except OSError:
            pass


# ====================================================================== whose is it?
def _load(p: Path, default):
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, dict):
            raise ValueError("not a record file")
        return d
    except FileNotFoundError:
        return default
    except Exception as e:  # noqa: BLE001
        raise NotOurState(f"V2's own records could not be read: {p} ({type(e).__name__}). The file was left as it is; the daily copies are in "
                          f"{BACKUP_FOLDER}/ of the state folder") from e


def own_records(state_dir: Path, folder: Path | None = None) -> tuple[set, dict]:
    """(every client id V2 has recorded, {(symbol, side): quantity V2 may hold}) from the executor's files."""
    folder = Path(folder) if folder is not None else Path(state_dir) / "demo_exec"
    legs = _load(folder / "exec_legs.json", {}).get("legs", {})
    journal = {r.get("client_id"): r for r in _load(folder / "exec_journal.json", {}).get("records", [])}
    ids, qty = set(journal), {}
    for g in legs.values():
        ids |= set((g.get("ids") or {}).values()) | set(g.get("old_ids") or []) | set((g.get("restoring") or {}).values())
        ids |= {x.get("xid") for x in g.get("exit_orders") or []}
        if g.get("state") in ("OPEN", "CLOSING"):
            q = g.get("remaining") or g.get("qty") or 0
        elif g.get("state") in ("PLANNED", "UNKNOWN"):          # the program ended before it saw the answer: the order may have filled
            q = ((journal.get((g.get("ids") or {}).get("E")) or {}).get("request") or {}).get("quantity") or 0
        else:
            q = 0
        k = (g.get("symbol"), g.get("pside"))
        qty[k] = qty.get(k, 0.0) + float(q)
    ids.discard(None)
    return ids, qty


def everything_on(ex: dict) -> list[str]:
    out = [f"position {s} {side} {q:g}" for (s, side), q in sorted(ex.get("positions", {}).items()) if abs(float(q)) > TOL]
    out += [f"conditional order {a.get('clientAlgoId') or '(no id)'} on {a.get('symbol')}" for a in ex.get("algo", [])]
    out += [f"open order {o.get('clientOrderId') or '(no id)'} on {o.get('symbol')}" for o in ex.get("open_orders", [])]
    return out


def unattributed(ex: dict, ids: set, qty: dict) -> list[str]:
    """Positions and orders on the account that V2's own records do not explain. LESS than recorded is fine here (a stop may
    have fired while the program was off; reconciliation settles that). MORE than recorded, or an unknown order, is not."""
    out = []
    for (s, side), q in sorted(ex.get("positions", {}).items()):
        own = qty.get((s, side), 0.0)
        if float(q) > own + TOL:
            out.append(f"position {s} {side} {float(q):g}, but V2's records explain only {own:g}")
    for kind, rows, name in (("conditional order", ex.get("algo", []), "clientAlgoId"), ("open order", ex.get("open_orders", []), "clientOrderId")):
        for a in rows:
            cid = a.get(name) or ""
            if not OUR_ID.match(cid):
                out.append(f"{kind} {cid or '(no id)'} on {a.get('symbol')} was not created by V2")
            elif cid not in ids:
                out.append(f"{kind} {cid} on {a.get('symbol')} looks like V2's but is not in its records")
    return out


SIDES = ("LONG", "SHORT")


def unexplained_sides(ex: dict, ids: set, qty: dict) -> set | None:
    """The (symbol, side) pairs that hold something V2's records do not explain. An unknown order counts for the side it names, or for
    both sides of its coin when it names none. None = it cannot be told where (an order without a symbol)."""
    out = {(s, side) for (s, side), q in ex.get("positions", {}).items() if float(q) > qty.get((s, side), 0.0) + TOL}
    for rows, name in ((ex.get("algo", []), "clientAlgoId"), (ex.get("open_orders", []), "clientOrderId")):
        for a in rows:
            cid = a.get(name) or ""
            if OUR_ID.match(cid) and cid in ids:
                continue
            if not a.get("symbol"):
                return None
            out |= {(a["symbol"], p) for p in ((a.get("positionSide"),) if a.get("positionSide") in SIDES else SIDES)}
    return out


def open_on_record(state_dir: Path) -> set:
    """The (symbol, side) pairs on which V2's records hold a trade that is not finished."""
    legs = _load(Path(state_dir) / "demo_exec" / "exec_legs.json", {}).get("legs", {})
    return {(g.get("symbol"), g.get("pside")) for g in legs.values() if g.get("state") in ("OPEN", "CLOSING", "PLANNED", "UNKNOWN")}


# ====================================================================== the check
@dataclass
class StartResult:
    status: str                       # "ok" | "limited" (no new trades; see frozen) | "refused" | "unreadable" (nothing decided yet: ask again)
    first: bool = False
    text: str = ""
    reasons: list = field(default_factory=list)
    frozen: frozenset = frozenset()   # "limited": the (symbol, side) pairs V2 does not touch


class StartupCheck:
    """Asked until it answers 'ok' or 'refused'. Before the first answer, and after 'refused', the executor is not run at all, so no order of
    any kind can be sent. 'limited' is looked at again with every new account reading: it becomes 'ok' once nothing unexplained is left
    (the halt it caused still needs a person), and 'refused' when V2's own trades are gone and the unexplained things are not."""

    def __init__(self, state_dir: Path):
        self.state_dir = Path(state_dir)
        self.result = StartResult("unreadable", text="waiting for the first account reading")
        self.midrun = False                                      # True once something unexplained was found while running
        self._doubt = None                                       # (reading, where) of something unexplained seen in one reading so far

    @property
    def passed(self) -> bool:
        return self.result.status == "ok"

    @property
    def manages(self) -> bool:
        """May the executor work at all (manage and close V2's own trades)?"""
        return self.result.status in ("ok", "limited")

    def check(self, ex: dict | None) -> StartResult:
        """`ex` = one reading of the demo account: positions, algo, open_orders, ok, account (one-way fingerprint or None)."""
        if self.result.status in ("ok", "refused"):              # decided for this run; after a refusal a person looks and restarts
            return self.result
        was = self.result
        try:
            self.result = self._decide(ex)
            if was.status == "limited" and self.result.status == "unreadable":
                self.result = was                                # one failed reading changes nothing that was already found
            elif was.status == "limited" and self.result.status == "ok":
                self.result.text = "the things V2 could not match to its records are gone; new trades stay halted until a person resumes"
        except NotOurState as e:
            self.result = StartResult("refused", text=str(e), reasons=[str(e)])
        except Exception as e:  # noqa: BLE001   (own records unreadable: never guess)
            self.result = StartResult("refused", text=f"V2's own records could not be read ({type(e).__name__})", reasons=[type(e).__name__])
        return self.result

    def recheck(self, ex: dict | None) -> StartResult:
        """While running, after the start was 'ok': the same comparison with a new account reading. The caller gives only readings
        that are newer than the program's own last order. One reading proves nothing (it is a moment old, and an order of ours may be
        on its way): the same coins and sides must be unexplained in two different readings in a row. Then the result becomes
        'limited', exactly as at a start, except that it never becomes a full stop: the executor keeps looking after what it may.
        Own records that cannot be read right now decide nothing here."""
        if self.result.status != "ok" or not ex or not ex.get("ok"):
            return self.result
        try:
            ids, qty = own_records(self.state_dir)
            bad = unattributed(ex, ids, qty)
            where = unexplained_sides(ex, ids, qty) if bad else set()
        except Exception:  # noqa: BLE001
            return self.result
        if not bad:
            self._doubt = None
            return self.result
        stamp, key = ex.get("read_started"), (None if where is None else frozenset(where))
        if self._doubt is None or self._doubt[1] != key:
            self._doubt = (stamp, key)                           # seen once
            return self.result
        if stamp is not None and stamp == self._doubt[0]:
            return self.result                                   # the same reading again is not a second one
        self.midrun, self._doubt = True, None
        self.result = self._limited(ex, bad, where)
        return self.result

    def _limited(self, ex: dict, bad: list, where: set | None) -> StartResult:
        if where is None:                                        # it cannot be told where: every coin and side is left alone
            where = set(open_on_record(self.state_dir)) | {k for k, q in ex.get("positions", {}).items() if abs(float(q)) > TOL}
        text = "the demo account holds things V2 cannot match to its own records (found while running): " + "; ".join(bad[:12])
        return StartResult("limited", False, text, bad, frozenset(where))

    def _decide(self, ex: dict | None) -> StartResult:
        m = claim_state_dir(self.state_dir)
        first = not m.get("first_start")
        ids, qty = (set(), {}) if first else own_records(self.state_dir)          # damaged records stop the start, also when the account cannot be read
        if not ex or not ex.get("ok"):
            return StartResult("unreadable", first, "the demo account could not be read: " + str((ex or {}).get("error") or "no reading yet"))
        if first:
            left = [n for n in RECORD_FILES if (self.state_dir / n).exists()]
            if left:
                return StartResult("refused", True, "trading records exist but the first-start check was never passed: " + ", ".join(left), left)
            found = everything_on(ex)
            if found:
                return StartResult("refused", True, "first start needs an EMPTY demo account, but it holds: " + "; ".join(found[:12]), found)
            m["first_start"] = dict(verified_empty_at=_now(), account=ex.get("account"))
            _write_marker(self.state_dir, m)
            return StartResult("ok", True, "first start: the demo account is empty; saved, so this is not asked again")
        was, now = m["first_start"].get("account"), ex.get("account")
        if was and now and was != now:
            return StartResult("refused", False, "these API keys belong to a different demo account than the one V2 was started on", ["account changed"])
        bad = unattributed(ex, ids, qty)
        if bad:
            text = "the demo account holds things V2 cannot match to its own records: " + "; ".join(bad[:12])
            where, mine = unexplained_sides(ex, ids, qty), open_on_record(self.state_dir)
            if self.midrun:                                      # found while running: it stays 'limited' until it is gone
                return self._limited(ex, bad, where)
            if where is None or not mine:                        # nothing of ours to look after (or it cannot be told where): a full stop
                return StartResult("refused", False, text, bad)
            return StartResult("limited", False, text, bad, frozenset(where))
        n = sum(1 for q in ex.get("positions", {}).values() if abs(float(q)) > TOL)
        return StartResult("ok", False, f"restart: every position ({n}) and order on the account matches V2's records")

    def view(self) -> dict:
        r = self.result
        lead = ""
        if r.status == "refused":
            lead = "STOPPED, no orders of any kind: "
        elif r.status == "limited":
            lead = ("NO NEW TRADES. V2 still manages its own trades, except on " + ", ".join(f"{s} {p}" for s, p in sorted(r.frozen))
                    + " (not touched: a person decides there). Reason: ")
        return dict(status={"ok": "connected", "refused": "blocked", "limited": "partial"}.get(r.status, "not_checked"), detail=lead + r.text[:400])
