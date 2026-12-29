"""The first real Binance DEMO trade: one minimum-size BTC long with its stop-loss, then closed. NEVER run without approval.

    python scripts/first_test_trade.py                          # plan only: shows size and stop, sends NOTHING
    python scripts/first_test_trade.py --yes-place-demo-order   # places the demo order (virtual funds), holds 5 minutes, then closes
    python scripts/first_test_trade.py --yes-place-demo-order --hold-minutes 3    # hold 0.5-10 minutes (hard cap 10)

A separate script on purpose: it reuses the same executor as the strategies (nothing in the strategy engine or the Book is
changed or used) with a fixed 1.5% stop. The 4-24h holding rule does not apply to this operational test.

Needs: V2_BINANCE_TRADING_MODE=demo, V2_EXECUTION_MODE=demo, armed for BTCUSDT (scripts/arm_execution.py), funded futures wallet,
and the dashboard STOPPED (two programs must not write the same execution records).
"""
import socket
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import first_trade  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.execution import SymbolRules  # noqa: E402
from src.live.executor import maybe_build_executor  # noqa: E402
from src.live.safety import SafetyGuard  # noqa: E402
from src.live.instance import initialized  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def main(argv) -> int:
    s = LiveSettings.from_env()
    if not initialized(s.state_dir):
        print("Version 2's first-start account check has not passed yet. Start it once with its demo keys: python scripts/run_live.py")
        return 1
    place = "--yes-place-demo-order" in argv
    hold = first_trade.DEFAULT_HOLD_SECONDS
    if "--hold-minutes" in argv:
        try:
            hold = float(argv[argv.index("--hold-minutes") + 1]) * 60
        except (IndexError, ValueError):
            print("--hold-minutes needs a number (0.5 to 10).")
            return 2
        if not 30 <= hold <= first_trade.MAX_HOLD_SECONDS:
            print("--hold-minutes must be between 0.5 and 10.")
            return 2
    cl = DemoClient(s)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    price = float(cl.public("futures", "/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"})["markPrice"])
    guard = SafetyGuard(s.state_dir, loss_limit=s.loss_limit)
    ex = maybe_build_executor(s, rules, guard)
    if ex is None:
        print("Execution is disabled: set V2_EXECUTION_MODE=demo and arm it first (python scripts/arm_execution.py arm --symbols BTCUSDT --yes).")
        return 1
    try:
        pl = first_trade.plan(ex, price)
    except RuntimeError as e:
        print("Cannot plan:", e)
        return 1
    print("PLAN:", pl, f"| hold {hold / 60:.1f} min, then cancel the stop and close")
    if not place:
        print("Plan only. Nothing was sent. Re-run with --yes-place-demo-order to place this demo trade.")
        return 0
    if guard.halted():
        print("Trading is halted:", guard.halted()["reason"])
        return 1
    with socket.socket() as sk:
        sk.settimeout(0.5)
        if sk.connect_ex((s.host, s.port)) == 0:
            print(f"The dashboard seems to be running on {s.host}:{s.port}. Stop it first.")
            return 1
    out = first_trade.run(ex, price, pd.Timestamp.now(tz="UTC"), hold_seconds=hold)
    print("RESULT:", {k: v for k, v in out.items() if k not in ("trade", "verify")})
    if out.get("verify"):
        print("VERIFIED ON EXCHANGE:", out["verify"])
    for rec in ex.journal.records:                                      # every order of this test: ids, status, exchange response fields
        print("ORDER", rec.get("client_id"), {k: v for k, v in rec.items() if k not in ("client_id",)})
    if out.get("trade"):
        print("TRADE:", out["trade"])
    try:
        print("FINAL EXCHANGE STATUS:", first_trade.final_status(ex))
    except Exception as e:  # noqa: BLE001
        print("final status read failed:", type(e).__name__)
    if guard.halted():
        print("HALTED:", guard.halted()["reason"])
    return 0 if out.get("opened") and out.get("closed") and not out.get("aborted") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
