"""Apply the approved one-time DEMO account settings: hedge position mode + 1x leverage on the ten coins. Verifies each.

Changes nothing else. Needs V2_BINANCE_TRADING_MODE=demo. Refuses to run if any futures position or order is open.
Run:  python scripts/apply_demo_settings.py --yes
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.demo import DemoError  # noqa: E402
from src.live.demo_setup import SYMBOLS, SetupClient  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def wait_for(check, seconds=30.0):
    """The demo account takes a few seconds to show a change: re-read until it does (never re-send the change)."""
    end = time.time() + seconds
    while True:
        v = check()
        if v or time.time() >= end:
            return v
        time.sleep(2)


def main() -> int:
    if "--yes" not in sys.argv:
        print("Dry check only. Re-run with --yes to apply: hedge mode + 1x leverage on", len(SYMBOLS), "coins.")
        return 0
    c = SetupClient(LiveSettings.from_env())
    block = c.blockers()
    if block:
        print("STOP: not changing anything because of:", "; ".join(block))
        return 1
    bad = 0
    # 1) position mode
    if c.position_mode_is_hedge():
        print("position mode: already HEDGE (no change needed)")
    else:
        try:
            c.post_setting("/fapi/v1/positionSide/dual", {"dualSidePosition": "true"})
        except DemoError as e:
            print("position mode: change FAILED:", e.message)
        ok = wait_for(c.position_mode_is_hedge)
        print("position mode: changed -> verified HEDGE" if ok else "position mode: NOT hedge after change")
        bad += not ok
    # 2) leverage
    before = c.leverage_by_symbol()
    for s in SYMBOLS:
        if before.get(s, (None,))[0] == 1:
            continue
        try:
            c.post_setting("/fapi/v1/leverage", {"symbol": s, "leverage": 1})
        except DemoError as e:
            print(f"{s}: leverage change FAILED: {e.message}")
    wait_for(lambda: all(v[0] == 1 for v in c.leverage_by_symbol().values()))
    after = c.leverage_by_symbol()
    for s in SYMBOLS:
        lev, mt = after.get(s, (None, None))
        was = before.get(s, (None,))[0]
        ok = lev == 1
        bad += not ok
        print(f"{s:9s} leverage {was}x -> {lev}x  margin {mt}  {'verified' if ok else 'MISMATCH'}")
    print("RESULT:", "all settings verified" if not bad else f"{bad} problem(s)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
