"""Run by test_v2_database_isolation.py in its own process: a full Version 2 bot on the fake exchange, next to a pretend Version 1 folder,
while Python's audit hook notes every file, folder and database that is touched. Usage: trace_file_access.py FOLDER   (prints JSON)"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = Path(sys.argv[1]).resolve()
V1, V2 = TMP / "v1", TMP / "v2"
os.environ.update(V2_STATE_DIR=str(V2 / "state"), STRAT_DATA_DIR=str(TMP / "data"))

import pandas as pd  # noqa: E402

import src.live.settings as st  # noqa: E402

st.load_dotenv = lambda *a, **k: None                             # no test may pick up the real keys
import tests.conftest  # noqa: E402, F401
from tests.test_p3_isolation import T0, World  # noqa: E402

touched, databases, needle = [], [], os.path.normcase(str(V1))


def hook(event, args):
    for a in args:
        if isinstance(a, (str, bytes, os.PathLike)):
            a = os.fspath(a)
            text = os.path.normcase(a.decode("utf-8", "replace") if isinstance(a, bytes) else a)
            if needle in text or needle.replace("\\", "/") in text.replace("\\", "/"):
                touched.append(event)
    if event == "sqlite3.connect":
        databases.append(os.fsdecode(args[0]))


sys.addaudithook(hook)
os.environ["V2_STATE_DIR"] = str(V2 / "state")                    # (conftest points it to a folder of its own)
V2.mkdir()
w = World(V2)
for price in (45100.0, 45600.0, 45200.0):
    w.cycle(price)
w.guard.halt("a halt, so that a safety event is written", "manual")
w.now = T0 + pd.Timedelta(hours=24)
w.cycle(45300.0)                                                  # the 24-hour close
from scripts import export_trades_db, trade_report  # noqa: E402

counts = export_trades_db.export(V2 / "state", V2 / "exports" / "trades_v2.db")
trade_report.STATE = V2 / "state" / "exec"
report_rows = len(trade_report.rows())
found = list(touched)
(V1 / "exports" / "trades.db").read_bytes()                       # the control: a deliberate look at Version 1's file must be noticed
print(json.dumps(dict(touched=found, control=len(touched) - len(found), databases=databases, counts=counts, trades=len(w.ex.trades), report_rows=report_rows,
                      backups=sorted(p.relative_to(V2).as_posix() for p in (V2 / "state" / "backups").rglob("*") if p.is_file()))))
