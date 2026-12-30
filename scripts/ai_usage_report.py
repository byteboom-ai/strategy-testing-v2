"""READ-ONLY report of what the AI advisor really used: tokens, answer times, cost, and how close the limits came.

    python scripts/ai_usage_report.py [--json]

It reads state_v2/decisions.jsonl and the [ai] settings. It sends no question to any AI provider, needs no key, changes no setting
and writes no file. Its purpose: have the real figures in hand BEFORE anyone raises a limit or the daily budget.
Real figures exist only after the bot has run with [ai] mode = "real" (execute = false is enough). Without them the report says so.
Exit code: 0 = enough measured to judge, 1 = not enough yet (or nothing at all), 2 = wrong folder.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import ai_usage  # noqa: E402
from src.live.instance import NotOurState, check_state_dir  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def main(argv) -> int:
    s = LiveSettings.from_env()
    try:
        check_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    m, text = ai_usage.report(s.state_dir, s.ai)
    if "--json" in argv:
        print(json.dumps(m, indent=1, default=str))
    else:
        for line in text:
            print(line)
    return 0 if m["enough"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
