"""READ-ONLY readiness check of Version 2's ten coins on the Binance DEMO account. Sends no order, changes no setting, writes no file.

    python scripts/coin_readiness.py [--capital 200] [--symbols BTCUSDT,ETHUSDT]

For every coin: is it set up the way Version 2 was tested (hedge mode, leverage 1x, margin type ISOLATED), are its size rules known, is
there a demo price, and does an order of the planned size pass Binance's smallest and largest order size. A coin that is NOT READY
cannot be armed: scripts/arm_execution.py runs this same check and refuses. This script arms nothing and repairs nothing.
Exit code: 0 = every coin asked for is ready, 1 = at least one is not, 2 = wrong call or wrong folder.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import strategies  # noqa: E402
from src.live import readiness  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.executor import load_arm  # noqa: E402
from src.live.instance import NotOurState, check_state_dir  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402

CARRY = 4                       # Funding carry needs a spot order path that does not exist: it never sends an order


def opt(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else default


def users() -> dict:
    """coin -> the strategies that can trade it."""
    out = {}
    for st in strategies.get(None):
        if st.id != CARRY:
            for c in st.bases:
                out.setdefault(f"{c}USDT", []).append(st.name)
    return out


def main(argv, client=None) -> int:
    s = LiveSettings.from_env()
    try:
        check_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    arm = load_arm(s.state_dir)
    try:
        capital = float(opt(argv, "--capital") or (arm.capital_per_strategy if arm else 200.0))
    except ValueError:
        capital = 0.0
    syms = [x.strip().upper() for x in (opt(argv, "--symbols", "") or "").split(",") if x.strip()] or list(readiness.SYMBOLS)
    if not capital > 0 or any(x not in readiness.SYMBOLS for x in syms):
        print("Give --capital as a positive number and --symbols from:", ", ".join(readiness.SYMBOLS))
        return 2
    report = readiness.check(client or DemoClient(s), capital, syms)
    print("COIN READINESS (read-only)")
    for line in readiness.lines(report):
        print(line)
    by = users()
    print("\nWho trades what:")
    for sym in syms:
        print(f"  {sym:9s} {', '.join(by.get(sym, [])) or 'no strategy'}")
    armed = list(arm.symbols) if arm else []
    print(f"\nArmed now: {', '.join(armed) or 'nothing'}. This check arms nothing.")
    n = len([st for st in strategies.get(None) if st.id != CARRY])
    if arm:
        full = n * arm.capital_per_strategy
        print(f"Total limit: {arm.max_total_notional:,.2f} USDT. All {n} trading strategies in a trade at full size need about {full:,.2f} USDT"
              + (", and Pairs trading can need more than its share because it holds two coins: with no room to spare, the last trade is blocked "
                 "by the total limit." if full >= arm.max_total_notional * 0.95 else "."))
    return 1 if report["not_ready"] else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
