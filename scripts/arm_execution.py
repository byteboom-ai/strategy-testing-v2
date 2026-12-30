"""Arm / disarm demo order execution (the last gate before any order can be sent). Execution is OFF until armed.

    python scripts/arm_execution.py status
    python scripts/arm_execution.py arm --symbols BTCUSDT [--max-order-notional N] [--max-total-notional N] [--capital-per-strategy N] --yes
    python scripts/arm_execution.py disarm          no new trades; open trades are still managed and closed by the running bot

Arming reads the demo futures equity (read-only), fixes the size per strategy at equity / 9, and records the baseline for P&L.
It refuses if the futures wallet is empty, if Version 2's first-start account check has not passed yet, or if one of the coins is not
ready (hedge mode, leverage 1x, margin type ISOLATED, order size within Binance's limits: the same read-only check as
scripts/coin_readiness.py). It does not transfer funds or change any account setting.
"""
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import readiness  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.demo_setup import SYMBOLS  # noqa: E402
from src.live.executor import ArmState, disarm, load_arm, unfinished_trades, write_arm  # noqa: E402
from src.live.instance import NotOurState, check_state_dir, initialized  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def opt(argv, name, default=None):
    return argv[argv.index(name) + 1] if name in argv else default


def not_ready(client, capital: float, symbols) -> list[str]:
    """Why these coins may not be armed (read-only). Empty = all are set up the way Version 2 was tested."""
    return readiness.refusals(readiness.check(client, capital, symbols), symbols)


def main(argv) -> int:
    s = LiveSettings.from_env()
    try:
        check_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        a = load_arm(s.state_dir)
        print("ARMED:" if a else "NOT armed (order sending disabled)", a or "")
        print("V2_EXECUTION_MODE:", s.execution_mode)
        return 0
    if cmd == "disarm":
        print("Disarmed: no new trades." if disarm(s.state_dir) else "Was not armed.")
        left = unfinished_trades(s.state_dir / "demo_exec")
        if left:
            print(f"{len(left)} trade(s) still open: {'; '.join(left)}.\nVersion 2 keeps managing them (stop-loss, signal exit, 24-hour close) as long as it "
                  "runs with V2_EXECUTION_MODE=demo.")
        return 0
    if cmd == "arm":
        syms = [x.strip().upper() for x in (opt(argv, "--symbols", "") or "").split(",") if x.strip()]
        if not syms or any(x not in SYMBOLS for x in syms):
            print("Give --symbols from:", ", ".join(SYMBOLS))
            return 2
        if "--yes" not in argv:
            print("Re-run with --yes to arm. This allows demo orders on", syms, "(virtual funds) within the caps you set.")
            return 1
        if not initialized(s.state_dir):
            print("Not armed: the first-start check has not passed yet. Start Version 2 once with its demo keys: python scripts/run_live.py")
            return 1
        client = DemoClient(s)
        acct = client._signed("futures", "/fapi/v2/account")
        row = next((a for a in acct.get("assets") or [] if a.get("asset") == "USDT"), None)   # USDT settlement balance only
        if row is not None:
            equity = float(row.get("walletBalance", 0)) + float(row.get("unrealizedProfit", 0))
        else:
            equity = float(acct.get("totalWalletBalance", 0)) + float(acct.get("totalUnrealizedProfit", 0))
        if equity <= 0:
            print("The demo futures wallet is empty: fund it first (arming never transfers funds).")
            return 1
        cap = equity / 9                                                # default: the account split over the 9 strategies
        if opt(argv, "--capital-per-strategy"):                         # explicit allocation per strategy (USDT), e.g. 250
            try:
                cap = float(opt(argv, "--capital-per-strategy"))
            except ValueError:
                cap = 0.0
            if not 10 <= cap <= equity / 9:
                print(f"--capital-per-strategy must be a number between 10 and {equity / 9:,.2f} (equity / 9).")
                return 2
        why = not_ready(client, cap, syms)
        if why:
            print("Not armed: not every coin is ready. Nothing was changed.")
            for w in why:
                print("  -", w)
            print("The whole picture: python scripts/coin_readiness.py")
            return 1
        arm = ArmState(symbols=syms, max_order_notional=float(opt(argv, "--max-order-notional", round(cap * 1.05, 2))),
                       max_total_notional=float(opt(argv, "--max-total-notional", round(equity, 2))), baseline_equity=round(equity, 2),
                       capital_per_strategy=round(cap, 2), armed_at=pd.Timestamp.now(tz="UTC").isoformat())
        write_arm(s.state_dir, arm)
        print("ARMED:", arm)
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
