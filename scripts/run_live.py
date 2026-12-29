"""Start the live monitor and dashboard (public Binance market data + read-only Binance DEMO balances; orders ONLY if V2_EXECUTION_MODE=demo and armed).

    python scripts/run_live.py                 # dashboard at http://127.0.0.1:8766
    python scripts/run_live.py --once          # one cycle, print a short text summary, exit (no server)

Settings: config/v2.toml, the git-ignored .env.v2 (see .env.v2.example) or V2_... environment variables.
The first start ever needs an EMPTY demo account. Later starts need every position and order to match V2's own records.
"""
import argparse
import logging
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.instance import NotOurState, StartupCheck, claim_state_dir  # noqa: E402
from src.live.settings import LiveSettings, check_port, setup_logging  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one cycle and print a summary instead of serving the dashboard")
    ap.add_argument("--host"), ap.add_argument("--port", type=int)
    args = ap.parse_args()
    setup_logging(logging.INFO)
    s = LiveSettings.from_env()
    host, port = args.host or s.host, check_port(args.port or s.port)
    try:
        claim_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    if not args.once:
        with socket.socket() as sk:                           # two bots must never write the same records
            sk.settimeout(0.5)
            if sk.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, port)) == 0:
                print(f"STOPPED: something already answers on port {port}. Is Version 2 already running?")
                return 2
    from src.live.monitor import Monitor

    from src.live.demo import DemoAccount

    demo = DemoAccount(s, read_exchange=True)                 # read-only Binance DEMO balances, positions and orders; places no orders
    dry = execu = guard = market = startup = None
    if s.keys_configured:
        startup = StartupCheck(s.state_dir)
        demo.refresh()
        r = startup.check(demo.state()["exchange"])
        print("Version 2 start-up check:", r.text)
        if r.status == "refused":
            print("STOPPED. Nothing was sent. Look at the demo account, fix the cause, then start again.")
            return 2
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

            from src.config import UNIVERSE
            from src.live.venue import DemoMarket

            execu = maybe_build_executor(s, rules, guard, marks=marks)
            market = DemoMarket(cl, UNIVERSE)                 # demo trades use demo prices only
            if execu is None:
                print("V2_EXECUTION_MODE=demo but execution is NOT armed (or keys missing): order sending stays DISABLED. "
                      "Arm with: python scripts/arm_execution.py arm --yes")
            else:
                print("DEMO EXECUTION IS ON: real orders go to the Binance DEMO account (virtual funds) within the armed limits.")
        else:
            dry = DryRunExecutor(s.state_dir / "demo_dryrun", ExecConfig(), rules, avail, s.dryrun_assumed_equity, marks=marks)
            print(f"V2_EXECUTION_MODE=dryrun: orders are built and journaled in {s.state_dir.name}/demo_dryrun/, NOTHING is sent to Binance.")
    manager = None
    if execu is not None and s.manage.enabled:               # Phase 3: tracking and triggers. LOG ONLY: it cannot send or change anything
        from src.live.triggers import Manager, minute_fetcher

        quick = DemoClient(s, timeout=s.manage.minute_timeout_seconds)      # its own read-only client, so a slow answer ends after this long
        decider = None
        if s.ai.mode == "mock":                              # Phase 4: fixed mock rules answer each trigger. RECORDS ONLY, no real AI call
            from src.live.advisor import DecisionLayer, MockAdvisor

            from src.live.stop_check import StopReader, safety_block

            # Phase 5. All four are read-only views: a GET-only demo client with a short timeout, the halt state and the last
            # reconciliation, the fee rate, and the state of the funding bookkeeping. None of them can change a trade.
            reader = StopReader(DemoClient(s, timeout=min(3.0, s.ai.stop_fresh_seconds)))
            holder = {}

            def safety_view():
                block = safety_block(guard, lambda: getattr(holder.get("mon"), "last_reconcile", None))
                return dict(halted=guard is None or guard.halted() is not None, block=block)

            decider = DecisionLayer(s.ai, s.state_dir, MockAdvisor(s.ai), lambda coin: getattr(rules.get(f"{coin}USDT"), "tick", None),
                                    ExecConfig().min_hold_hours, reader=reader, safety=safety_view, exit_fee_rate=ExecConfig().fee_rate,
                                    funding_state=lambda: dict(checked_until=execu.funding.get("checked_until"), error=execu.funding.get("error")))
            print("Mock advisor is ON: its checked answers are written to decisions.jsonl as 'would do'. Nothing is done with them.")
        manager = Manager(s.manage, s.state_dir, minute_fetcher(quick) if s.manage.minute_candles else None, decider=decider)
    mon = Monitor(s, demo=demo, dryrun=dry, safety=guard, executor=execu, demo_market=market, startup=startup, manager=manager)
    if manager is not None and manager.decider is not None:
        holder["mon"] = mon                                    # read only: the decision layer looks at the last reconciliation result
    if args.once and execu is not None:
        print("--once is not allowed while demo execution is on (it would trade). Start the dashboard normally instead.")
        return 1
    if args.once:
        demo.refresh()
        mon.cycle()
        snap = mon.snapshot()
        for c in snap["connections"]:
            print(f"{c['name']:24s} {c['status']:14s} {c['detail']}")
        for r in snap["strategies"]:
            print(f"{r['n']:>2} {r['name']:38s} {r['signal']:6s} {r['detail']}")
        print(f"open trades: {len(snap['open_trades'])}   balance {snap['account']['balance']}   P&L {snap['account']['pnl_total']}")
        return 0
    import uvicorn

    from src.live.server import create_app

    print(f"Version 2 dashboard: http://{host}:{port}   (execution: {s.execution_mode}; stop with Ctrl+C)")
    uvicorn.run(create_app(mon), host=host, port=port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
