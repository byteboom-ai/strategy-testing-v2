"""Replacement-protection drill on Binance DEMO. NEVER run `run` / `cleanup` without approval. Isolated from strategies
(own folder state_v2/demo_exec_replace_drill/, own strategy id 98, own safety guard).

    python scripts/replacement_drill.py plan      # nothing is sent: the drill, exact size/prices, pre-flight check
    python scripts/replacement_drill.py status    # read-only: the drill's own record + what the exchange shows
    V2_EXECUTION_MODE=demo python scripts/replacement_drill.py run --yes-place-demo-order       # the whole drill, one run, always ends flat
    V2_EXECUTION_MODE=demo python scripts/replacement_drill.py cleanup --yes-place-demo-order   # only after a killed run: close a leftover drill leg

Needs: V2_BINANCE_TRADING_MODE=demo, armed for BTCUSDT, dashboard STOPPED. Execution stays off unless a command is prefixed as above.
"""
import dataclasses
import socket
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live import replacement_drill as rp  # noqa: E402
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
    if cmd not in ("plan", "status", "run", "cleanup"):
        print(__doc__)
        return 2
    s = LiveSettings.from_env()
    if not initialized(s.state_dir):
        print("Version 2's first-start account check has not passed yet. Start it once with its demo keys: python scripts/run_live.py")
        return 1
    read_only = cmd in ("plan", "status")
    if s.execution_mode != "demo" and not read_only:
        print("V2_EXECUTION_MODE is not 'demo' for this command. Prefix it: V2_EXECUTION_MODE=demo python scripts/replacement_drill.py", cmd)
        return 1
    if read_only and s.execution_mode != "demo":
        s = dataclasses.replace(s, execution_mode="demo")        # the executor object needs it; every write is blocked below
    cl = DemoClient(s)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    guard, prod = rp.make_guard(s), SafetyGuard(s.state_dir, loss_limit=s.loss_limit)
    tape = rp.Tape()
    ex = rp.build(s, rules, guard, tape, write_blocked=read_only)
    now = pd.Timestamp.now(tz="UTC")
    if cmd == "status":
        print("DRILL STATE:", rp.status(ex, guard))
        print("PRODUCTION HALT:", prod.halted() or "not halted")
        return 0
    mark = float(cl.public("futures", "/fapi/v1/premiumIndex", {"symbol": "BTCUSDT"})["markPrice"])
    if cmd == "plan":
        try:
            pl = rp.plan(ex, mark)
        except RuntimeError as e:
            print("Cannot plan:", e)
            return 1
        print("DRILL PLAN:", pl)
        problems = rp.preflight(ex, guard, prod, now)
        print("PRE-FLIGHT:", "clean (account flat, no orders, production not halted, drill guard clean, no drill leg, entry id unused)" if not problems else problems)
        print("PROTECTED FILES (fingerprints):", rp.protected_files(s.state_dir))
        print("Plan only. Nothing was sent.")
        return 0 if not problems else 1
    if _dashboard_running(s):
        print(f"The dashboard seems to be running on {s.host}:{s.port}. Stop it first.")
        return 1
    if not yes:
        print("Add --yes-place-demo-order (this places and closes a tiny Binance DEMO position).")
        return 1
    if cmd == "cleanup":
        out = rp.cleanup(ex, now)
        try:
            from src.live import first_trade
            print("FINAL EXCHANGE STATUS:", first_trade.final_status(ex))
        except Exception as e:  # noqa: BLE001
            print("final status read failed:", type(e).__name__)
        print("RESULT:", out)
        return 0 if out.get("closed", True) else 1
    problems = rp.preflight(ex, guard, prod, now)
    if problems:
        print("Pre-flight failed, nothing sent:", problems)
        return 1
    pl = rp.plan(ex, mark)
    d = rp.ReplacementDrill(ex, guard, tape, s, rules, sleep=time.sleep)
    out = d.run(mark, pl["wrong_side_stop"], now)
    failed = [c for c in out["checks"] if not c["ok"]]
    print("\nDRILL RESULT:", "ALL CHECKS PASSED" if out["ok"] else f"{len(failed)} CHECK(S) FAILED")
    for c in failed:
        print("  FAILED:", c["step"], "-", c["name"], "-", c["detail"])
    print("TRADE:", out.get("trade"))
    print("FINAL:", out.get("final"))
    print("WRITES SENT (kinds):", out["writes"])
    print("PRODUCTION HALT:", prod.halted() or "not halted")
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
