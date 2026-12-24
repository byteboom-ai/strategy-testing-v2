"""Start the live monitor and dashboard (public Binance market data + read-only Binance DEMO balances; orders ONLY if EXECUTION_MODE=demo and armed).

    python scripts/run_live.py                 # dashboard at http://127.0.0.1:8765
    python scripts/run_live.py --once          # one cycle, print a short text summary, exit (no server)

Settings come from environment variables or a git-ignored .env file (see .env.example).
"""
import argparse
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.settings import LiveSettings, setup_logging  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one cycle and print a summary instead of serving the dashboard")
    ap.add_argument("--host"), ap.add_argument("--port", type=int)
    args = ap.parse_args()
    setup_logging(logging.INFO)
    s = LiveSettings.from_env()
    from src.live.monitor import Monitor

    from src.live.demo import DemoAccount

    demo = DemoAccount(s, read_exchange=s.execution_mode in ("dryrun", "demo"))                          # read-only Binance DEMO balances; places no orders
    dry = execu = guard = None
    if s.execution_mode in ("dryrun", "demo"):
        from src.config import ExecConfig
        from src.live.demo import DemoClient
        from src.live.execution import DryRunExecutor, SymbolRules
        from src.live.safety import SafetyGuard

        cl = DemoClient(s)                                    # read-only: exchange rules, mark prices, balance
        rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
        guard = SafetyGuard(s.state_dir, loss_limit=s.loss_limit)

        def avail():
            try:
                return float(cl._signed("futures", "/fapi/v2/account").get("availableBalance", 0))
            except Exception:  # noqa: BLE001
                return None

        def marks():
            try:
                return {m["symbol"]: float(m["markPrice"]) for m in cl.public("futures", "/fapi/v1/premiumIndex")}
            except Exception:  # noqa: BLE001
                return {}

        if s.execution_mode == "demo":
            from src.live.executor import maybe_build_executor

            execu = maybe_build_executor(s, rules, guard, marks=marks)
            if execu is None:
                print("EXECUTION_MODE=demo but execution is NOT armed (or keys missing): order sending stays DISABLED. "
                      "Arm with: python scripts/arm_execution.py arm --yes")
            else:
                print("DEMO EXECUTION IS ON: real orders go to the Binance DEMO account (virtual funds) within the armed limits.")
        else:
            dry = DryRunExecutor(s.state_dir / "demo_dryrun", ExecConfig(), rules, avail, s.dryrun_assumed_equity, marks=marks)
            print("EXECUTION_MODE=dryrun: orders are built and journaled in state/demo_dryrun/, NOTHING is sent to Binance.")
    mon = Monitor(s, demo=demo, dryrun=dry, safety=guard, executor=execu)
    if args.once and execu is not None:
        print("--once is not allowed while demo execution is on (it would trade). Start the dashboard normally instead.")
        return
    if args.once:
        demo.refresh()
        mon.cycle()
        snap = mon.snapshot()
        for c in snap["connections"]:
            print(f"{c['name']:24s} {c['status']:14s} {c['detail']}")
        for r in snap["strategies"]:
            print(f"{r['n']:>2} {r['name']:38s} {r['signal']:6s} {r['detail']}")
        print(f"open trades: {len(snap['open_trades'])}   balance {snap['account']['balance']}   P&L {snap['account']['pnl_total']}")
        return
    import uvicorn

    from src.live.server import create_app

    host, port = args.host or s.host, args.port or s.port
    print(f"Dashboard: http://{host}:{port}   (execution: {s.execution_mode}; stop with Ctrl+C)")
    uvicorn.run(create_app(mon), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
