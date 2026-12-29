"""Restart-recovery drill on Binance DEMO. NEVER run without approval. Isolated from strategies (own folder state_v2/demo_exec_drill/).

    python scripts/restart_drill.py plan                 # nothing is sent: shows the drill, the pre-flight check and the position size
    python scripts/restart_drill.py status               # read-only: the drill's own record + what the exchange shows
    V2_EXECUTION_MODE=demo python scripts/restart_drill.py open --yes-place-demo-order     # 1 tiny BTC long + stop-loss, then the program ENDS
    V2_EXECUTION_MODE=demo python scripts/restart_drill.py recover                          # new process = restart; recovery runs twice, ALL WRITES BLOCKED
    V2_EXECUTION_MODE=demo python scripts/restart_drill.py close --yes-place-demo-order    # cancel the stop, close, verify flat

Needs: V2_BINANCE_TRADING_MODE=demo, armed for BTCUSDT, dashboard STOPPED. Execution stays off unless a command is prefixed as above.
"""
import socket
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import first_trade, restart_drill as rd  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.execution import SymbolRules  # noqa: E402
from src.live.safety import SafetyGuard  # noqa: E402
from src.live.instance import initialized  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def _dashboard_running(s) -> bool:
    with socket.socket() as sk:
        sk.settimeout(0.5)
        return sk.connect_ex((s.host, s.port)) == 0


def main(argv) -> int:
    cmd = argv[0] if argv else "plan"
    yes = "--yes-place-demo-order" in argv
    s = LiveSettings.from_env()
    if not initialized(s.state_dir):
        print("Version 2's first-start account check has not passed yet. Start it once with its demo keys: python scripts/run_live.py")
        return 1
    if cmd not in ("plan", "status", "open", "recover", "close"):
        print(__doc__)
        return 2
    cl = DemoClient(s)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    guard = SafetyGuard(s.state_dir, loss_limit=s.loss_limit)
    read_only = cmd in ("plan", "status")
    if s.execution_mode != "demo" and not read_only:
        print("V2_EXECUTION_MODE is not 'demo' for this command. Prefix it: V2_EXECUTION_MODE=demo python scripts/restart_drill.py", cmd)
        return 1
    if read_only and s.execution_mode != "demo":
        # plan/status only read. The executor object needs the mode to be built, but its client has EVERY write blocked, so execution stays off.
        import dataclasses
        s = dataclasses.replace(s, execution_mode="demo")
    ex, _ = rd.build(s, rules, guard, write_blocked=(read_only or cmd == "recover"))
    if cmd == "plan":
        price = float(cl.public("futures", "/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"})["markPrice"])
        try:
            pl = first_trade.plan(ex, price)
        except RuntimeError as e:
            print("Cannot plan:", e)
            return 1
        print("DRILL PLAN:", pl)
        problems = rd.preflight(ex, guard)
        print("PRE-FLIGHT:", "clean (account flat, no orders, not halted, no drill leg)" if not problems else problems)
        print("PROTECTED FILES (fingerprints):", rd.protected_files(s.state_dir))
        print("Plan only. Nothing was sent.")
        return 0 if not problems else 1
    if cmd == "status":
        v = rd.exchange_view(ex)
        print("DRILL LEG:", {k: ex.legs[rd.DRILL_KEY].get(k) for k in ("state", "qty", "entry_price", "sl_price", "protect")} if rd.DRILL_KEY in ex.legs else None)
        print("EXCHANGE: positions", v["positions"], "| conditional orders", [(a.get("clientAlgoId"), a.get("algoId"), a.get("triggerPrice")) for a in v["algo"]],
              "| open orders", len(v["open_orders"]))
        print("HALT:", guard.halted() or "not halted")
        return 0
    if _dashboard_running(s):
        print(f"The dashboard seems to be running on {s.host}:{s.port}. Stop it first.")
        return 1
    now = pd.Timestamp.now(tz="UTC")
    if cmd == "open":
        if not yes:
            print("Add --yes-place-demo-order to place the drill position (demo money).")
            return 1
        problems = rd.preflight(ex, guard)
        if problems:
            print("Pre-flight failed, nothing sent:", problems)
            return 1
        price = float(cl.public("futures", "/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"})["markPrice"])
        import time
        out = rd.open_phase(ex, guard, price, now, time.sleep)
        print("RESULT:", {k: v for k, v in out.items() if k not in ("verify",)})
        if out.get("opened") and not out.get("aborted"):
            print("The position is OPEN and protected on Binance. This program now ENDS without closing it (that is the drill).")
            print("Next: V2_EXECUTION_MODE=demo python scripts/restart_drill.py recover      then      ... close --yes-place-demo-order")
            return 0
        print("HALTED:", guard.halted() or "not halted")
        return 1
    if cmd == "recover":
        import time
        out = rd.recover_phase(s, rules, guard, now, sleep=time.sleep)
        print("DRILL RECOVERY:", "PASSED" if out["ok"] else "FAILED")
        return 0 if out["ok"] else 1
    if cmd == "close":
        if not yes:
            print("Add --yes-place-demo-order to close the drill position.")
            return 1
        out = rd.close_phase(ex, now)
        try:
            print("FINAL EXCHANGE STATUS:", first_trade.final_status(ex))
        except Exception as e:  # noqa: BLE001
            print("final status read failed:", type(e).__name__)
        print("RESULT:", {k: v for k, v in out.items() if k != "trade"})
        return 0 if out.get("closed") else 1
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
