"""Strategy 5 (News trading) is archived: its code is kept, and it is not part of anything that runs or reports. No network."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pandas as pd
import pytest

from src import strategies, validate
from src.config import UNIVERSE, ExecConfig
from src.data_loader import load_all
from src.live import results as rs
from src.live.monitor import Monitor
from tests.test_live_demo import _NoFeed, settings

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "src" / "strategies" / "archive"
NINE = [1, 2, 3, 4, 6, 7, 8, 9, 10]


def test_the_active_set_has_nine_strategies_and_keeps_their_numbers():
    assert [c.id for c in strategies.ALL] == NINE and [s.id for s in strategies.get()] == NINE
    assert [s.id for s in strategies.get(include_skipped=True)] == NINE and strategies.get({5}, include_skipped=True) == []
    assert not [c for c in strategies.ALL if "news" in c.__name__.lower() or "news" in c.name.lower()]
    assert strategies.ARCHIVED == {5: "News trading"} and not hasattr(strategies, "NewsTrading")


def test_the_source_code_is_kept_in_the_archive_folder_and_nowhere_else():
    assert (ARCHIVE / "s05_news.py").exists() and not (ROOT / "src" / "strategies" / "s05_news.py").exists()
    assert "NOT active" in (ARCHIVE / "__init__.py").read_text(encoding="utf-8")


def test_nothing_that_runs_imports_the_archive():
    """Looked for in two ways: in the text of every source file, and in what Python really loaded after importing the whole program."""
    for p in [*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").glob("*.py")]:
        if ARCHIVE in p.parents:
            continue
        code = "\n".join(line for line in p.read_text(encoding="utf-8").splitlines() if re.match(r"\s*(from|import)\s", line))
        assert "archive" not in code and "s05_news" not in code and "NewsTrading" not in code, p
    probe = ("import sys, src.strategies, src.validate, src.engine, src.live.monitor, src.live.results, src.live.server\n"
             "print([m for m in sys.modules if 'archive' in m or 's05' in m])")
    out = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, cwd=str(ROOT), timeout=120, env=dict(os.environ))
    assert out.returncode == 0 and out.stdout.strip() == "[]", out.stdout + out.stderr


def test_the_archived_code_still_imports_and_still_refuses_to_be_backtested():
    from src.strategies.archive.s05_news import NewsTrading
    from src.strategies.base import StrategySkipped

    news = NewsTrading()
    assert news.id == 5 and news.skip_reason.startswith("ARCHIVED")
    with pytest.raises(StrategySkipped):
        news.backtest(None, ExecConfig(), None)
    d = load_all(UNIVERSE)
    if d.news is not None and d.candles.get("1d", {}).get("BTC") is not None:            # its signal code is intact (synthetic data has a news series)
        sig = news.signals(d)
        assert list(sig.columns) == ["BTC"] and len(sig) and set(pd.unique(sig["BTC"].dropna())) <= {0, 1, 0.0, 1.0, True, False}


def test_it_is_nowhere_on_the_dashboard():
    snap = Monitor(settings(), feed=_NoFeed()).build_snapshot()
    assert snap["skipped"] == [] and snap["results"]["skipped"] == [] and 5 not in {r["n"] for r in snap["strategies"]}
    assert "news" not in json.dumps(snap).lower()
    assert "news" not in (ROOT / "src" / "live" / "static" / "index.html").read_text(encoding="utf-8").lower()


def test_it_is_in_no_report_and_not_in_the_data_validation():
    names = {s.id: s.name for s in strategies.get()}
    rows = rs.strategy_results([], [], names, rs.load_backtest())
    assert [r["sid"] for r in rows] == NINE
    txt, csv_ = rs.to_text(rows, "Paper book", "2026-12-30T00:00:00+00:00"), rs.to_csv(rows)
    assert "news" not in txt.lower() and "news" not in csv_.lower() and rs.SKIPPED == {}
    assert sorted(validate.NEEDS) == NINE and sorted(validate.NAMES) == NINE and validate.SKIPPED == {}


def test_the_readme_says_it_is_archived_and_not_that_it_is_skipped():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "archived" in text and "src/strategies/archive" in text and "is skipped" not in text
