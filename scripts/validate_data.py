"""Check the downloaded data before running a backtest (offline, no network).

    python scripts/validate_data.py            # test window = last 180 days (6 months)
    python scripts/validate_data.py --days 300

Reports coverage, gaps, duplicates, timestamp alignment, 1d/4h vs 1h consistency, spot vs perp basis, funding
settlements and the daily datasets, then which of the 10 strategies are READY or BLOCKED. Exit code 1 on any FAIL.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import BACKTEST_DAYS  # noqa: E402
from src.validate import run  # noqa: E402

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=BACKTEST_DAYS)
    sys.exit(run(ap.parse_args().days))
