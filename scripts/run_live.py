"""Start the live monitor and dashboard (public Binance market data + read-only Binance DEMO balances; orders ONLY if V2_EXECUTION_MODE=demo and armed).

[ai] mode in config/v2.toml: "off" (no advisor), "mock" (fixed test rules) or "real" (Claude; needs V2_ANTHROPIC_AUTH_TOKEN or
V2_ANTHROPIC_API_KEY in .env.v2). Real mode without a credential stops the start: it is never replaced by the mock.

    python scripts/run_live.py                 # dashboard at http://127.0.0.1:8766
    python scripts/run_live.py --once          # one cycle, print a short text summary, exit (no server)

Settings: config/v2.toml, the git-ignored .env.v2 (see .env.v2.example) or V2_... environment variables.
The first start ever needs an EMPTY demo account. Later starts need every position and order to match V2's own records: if not, no new
trade is opened; with open trades of its own Version 2 keeps managing those on the coins and sides that do match, otherwise it stops.
"""
import argparse
import logging
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.instance import NotOurState, StartupCheck, claim_state_dir, clear_running, mark_running, new_run_token, other_runner  # noqa: E402
from src.live.settings import LiveSettings, check_port, setup_logging  # noqa: E402


class StartRefused(Exception):
    """The start must stop here. The text says why (names only, never a secret)."""


def build_management(s, *, execu, guard, rules, startup, say=print) -> dict:
    """Tracking, triggers and the advisor (Phases 3 to 6) for a running demo executor.
    -> dict(manager, actor, hold, watch, attach). attach(monitor) lets the read-only safety view see the monitor's last reconciliation.

    What may change something on the exchange is decided by ONE setting, s.ai.acts ([ai] execute = true AND mode = "real"):
    only then is the actor built (stop replacement / exit) and only then the hold policy (staying past the time limit). In every other
    case the advisor's checked answers are records and nothing else, and every trade is closed at the normal limit.
    Raises StartRefused when real mode cannot work; the mock is never used in its place."""
    out = dict(manager=None, actor=None, hold=None, watch=None, attach=lambda mon: None)
    if s.ai.mode != "off" and (execu is None or not s.manage.enabled):
        say(f"Note: [ai] mode = \"{s.ai.mode}\" but the advisor is NOT running: it needs demo execution (armed) and [manage] enabled.")
    if execu is not None and s.manage.enabled:               # Phase 3: tracking and triggers. It only records
        from src.config import ExecConfig
        from src.live.demo import DemoClient
        from src.live.triggers import Manager, minute_fetcher, trades_from_legs

        quick = DemoClient(s, timeout=s.manage.minute_timeout_seconds)      # its own read-only client, so a slow answer ends after this long
        decider = None
        if s.ai.mode in ("mock", "real"):
            from src.live.advisor import DecisionLayer, MockAdvisor
            from src.live.ai_actions import Actor, ClockWatch
            from src.live.executor import load_arm
            from src.live.stop_check import StopReader, safety_block

            if s.ai.mode == "real":                          # real Claude. A problem here stops the start; the mock is never used instead
                from src.live.claude_advisor import build

                try:
                    advisor = build(s)
                except Exception as e:  # noqa: BLE001
                    raise StartRefused(f"the real advisor could not be set up ({type(e).__name__}: {e}).") from None
                if advisor.ignored:                          # names only
                    say("Note: ignored for this bot (they belong to other programs; Version 2 reads only V2_... names): " + ", ".join(advisor.ignored))
            else:
                advisor = MockAdvisor(s.ai)                  # fixed test rules, no AI call
            # Read-only views: a GET-only demo client with a short timeout (used on the advisor's side worker, never in the loop), the
            # halt state with the last reconciliation and its age, the fee rate, and the state of the funding bookkeeping.
            reader = StopReader(DemoClient(s, timeout=min(3.0, s.ai.stop_fresh_seconds)))
            holder = {}
            out["attach"] = lambda mon: holder.update(mon=mon)

            def safety_view():
                m = holder.get("mon")
                age = m.reconcile_age() if m is not None else None
                block = safety_block(guard, lambda: getattr(m, "last_reconcile", None), lambda: age, s.ai.reconcile_max_age_seconds)
                if not block and startup is not None and not startup.passed:
                    block = "the start-up account check has not passed"
                return dict(halted=guard is None or guard.halted() is not None, block=block, reconcile_age=age)

            decider = DecisionLayer(s.ai, s.state_dir, advisor, lambda coin: getattr(rules.get(f"{coin}USDT"), "tick", None),
                                    ExecConfig().min_hold_hours, reader=reader, safety=safety_view, exit_fee_rate=ExecConfig().fee_rate,
                                    funding_state=lambda: dict(checked_until=execu.funding.get("checked_until"), error=execu.funding.get("error")))
            watch = out["watch"] = ClockWatch(DemoClient(s, timeout=3.0))   # this machine's clock against Binance's, on its own thread
            watch.sample()

            def clock_ok():
                return watch.view(s.ai.max_clock_offset_seconds, s.ai.clock_max_age_seconds)

            if s.ai.execute and not s.ai.acts:
                say("Note: [ai] execute = true has NO effect in mock mode: the mock's fixed test rules are never carried out.")
            if s.ai.acts and s.hold.extension_enabled:       # staying past the time limit is a change too: only when Python acts at all
                from src.live.extension import HoldPolicy

                hold = out["hold"] = HoldPolicy(s.hold, s.state_dir, normal_limit_hours=ExecConfig().max_hold_hours,
                                                trades=lambda: trades_from_legs(execu.legs), decider=decider, safety=safety_view, clock_ok=clock_ok)
                decider.hold_of = hold.facts
                execu.book.hold_policy = hold                # the execution book only; the paper book keeps the plain 24-hour limit
            if s.ai.acts:
                price_client = DemoClient(s, timeout=3.0)

                def price_of(symbol):
                    return float(price_client.public("futures", "/fapi/v1/premiumIndex", {"symbol": symbol})["markPrice"])

                out["actor"] = Actor(s.ai, s.state_dir, execu, decider, safety=safety_view, clock_watch=watch, price_of=price_of,
                                     min_hold_hours=ExecConfig().min_hold_hours, armed=lambda: load_arm(s.state_dir) is not None)
            who = (f"REAL Claude ({s.ai.model}, {advisor.credential} from the environment, at {advisor.address})" if s.ai.mode == "real"
                   else "The MOCK advisor (fixed test rules, NOT Claude)")
            say(f"{who} is ON. Daily budget {s.ai.daily_budget_usd:g} USD, at most {s.ai.max_calls_per_trade_per_day} questions per trade per day.")
            say("Python ACTS on a decision that passes every check (stop replacement / exit on the DEMO account)." if out["actor"] is not None else
                "Decisions are only RECORDED (decisions.jsonl). Nothing is done with them" + (": [ai] execute = false." if not s.ai.execute else "."))
            say(f"Holding past {ExecConfig().max_hold_hours:g}h: " + (f"possible, {s.hold.period_hours:g}h at a time on real Claude's decision, never past "
                f"{s.hold.absolute_max_hours:g}h." if out["hold"] is not None else "OFF. Every trade is closed at the limit." if s.hold.time_limit_enabled else
                "there is NO time limit on demo trades (see below)."))
        if not s.hold.time_limit_enabled:
            say(f"NO {ExecConfig().max_hold_hours:g}-hour close on DEMO trades ([hold] time_limit_enabled = false): a trade ends by its stop-loss, its "
                "strategy's exit signal, or a checked EXIT. The paper record keeps the time limit.")
        out["manager"] = Manager(s.manage, s.state_dir, minute_fetcher(quick) if s.manage.minute_candles else None, decider=decider, hold=out["hold"])
    return out


def running_elsewhere(state_dir, take_over: bool = False, say=print) -> str:
    """"" = this program may start. Otherwise the reason: another Version 2 program (a second start, or close-all doing the work itself)
    said within the last three minutes that it works on the trade records. Two programs must never write the same records.
    The port test above finds a running dashboard; this finds a program whose dashboard hangs or uses another port."""
    m = other_runner(state_dir, "")
    if m is None:
        return ""
    who = f"another Version 2 program ({m['role']}, process {m['pid']}) reported {m['age']:.0f} seconds ago that it works on the trade records"
    if take_over:
        say(f"WARNING: {who}. Started anyway because of --take-over.")
        return ""
    from src.live.instance import RUN_STALE_S

    return (f"{who}. If it is still running, stop it first. If it has ended (a crash), start again in {max(RUN_STALE_S - m['age'], 1):.0f} seconds, "
            "or now with --take-over. Nothing was sent.")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="run one cycle and print a summary instead of serving the dashboard")
    ap.add_argument("--host"), ap.add_argument("--port", type=int)
    ap.add_argument("--take-over", action="store_true", help="start although another Version 2 program left a fresh note in RUNNING.json. "
                                                             "Only when you know that program has ended")
    args = ap.parse_args()
    setup_logging(logging.INFO)
    s = LiveSettings.from_env()
    host, port = args.host or s.host, check_port(args.port or s.port)
    try:
        claim_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    if s.ai.mode == "real" and s.ai_problem():               # asked for real Claude and it cannot work: stop, never fall back
        print(f"STOPPED: [ai] mode = \"real\" but {s.ai_problem()}. Nothing was sent. The mock advisor is never used in its place.")
        return 2
    if s.ai.execute and s.ai.mode == "off":
        print("Note: [ai] execute = true has no effect while [ai] mode = \"off\".")
    if not args.once:
        with socket.socket() as sk:                           # two bots must never write the same records
            sk.settimeout(0.5)
            if sk.connect_ex(("127.0.0.1" if host == "0.0.0.0" else host, port)) == 0:
                print(f"STOPPED: something already answers on port {port}. Is Version 2 already running?")
                return 2
        problem = running_elsewhere(s.state_dir, args.take_over)
        if problem:
            print("STOPPED:", problem)
            return 2
    from src.live.monitor import Monitor

    from src.live.demo import DemoAccount

    demo = DemoAccount(s, read_exchange=True)                 # read-only Binance DEMO balances, positions and orders; places no orders
    dry = execu = guard = market = startup = rules = None
    if s.keys_configured:
        startup = StartupCheck(s.state_dir)
        demo.refresh()
        r = startup.check(demo.state()["exchange"])
        print("Version 2 start-up check:", r.text)
        if r.status == "refused":
            print("STOPPED. Nothing was sent. Look at the demo account, fix the cause, then start again.")
            return 2
        if r.status == "limited":
            print("LIMITED START: no new trades. Version 2 goes on managing its own open trades (stop-loss, signal exit, time limit), except on: "
                  + ", ".join(f"{sym} {side}" for sym, side in sorted(r.frozen)) + ".\nThose are not touched: look at the demo account. "
                  "When the cause is gone, clear the halt with: python scripts/emergency_stop.py resume --yes")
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
            from src.live.executor import load_arm, maybe_build_executor

            from src.config import UNIVERSE
            from src.live.venue import DemoMarket

            execu = maybe_build_executor(s, rules, guard, marks=marks)
            market = DemoMarket(cl, UNIVERSE)                 # demo trades use demo prices only
            if execu is None:
                print("V2_EXECUTION_MODE=demo but execution is NOT armed (or keys missing): order sending stays DISABLED. "
                      "Arm with: python scripts/arm_execution.py arm --yes")
            elif load_arm(s.state_dir) is None:
                print("NOT ARMED: no new trades. The open trades on record are still managed: stop-loss, signal exit and the 24-hour close go on.")
            else:
                print("DEMO EXECUTION IS ON: real orders go to the Binance DEMO account (virtual funds) within the armed limits.")
        else:
            dry = DryRunExecutor(s.state_dir / "demo_dryrun", ExecConfig(), rules, avail, s.dryrun_assumed_equity, marks=marks)
            print(f"V2_EXECUTION_MODE=dryrun: orders are built and journaled in {s.state_dir.name}/demo_dryrun/, NOTHING is sent to Binance.")
    if execu is None:
        from src.live.executor import unfinished_trades

        left = unfinished_trades(s.state_dir / "demo_exec")
        if left:
            print(f"WARNING: {len(left)} open demo trade(s) on record ({'; '.join(left[:5])}) and nothing manages them, because V2_EXECUTION_MODE is "
                  f"'{s.execution_mode}'. Only their stop-loss on Binance is active. Set V2_EXECUTION_MODE=demo to have them managed.")
    try:
        parts = build_management(s, execu=execu, guard=guard, rules=rules, startup=startup)
    except StartRefused as e:
        print(f"STOPPED: {e} Nothing was sent.")
        return 2
    token = None if args.once else new_run_token()            # from here on this program says in RUNNING.json that it works on the records
    if token:
        mark_running(s.state_dir, "bot", token)
    if s.shorts:
        print(f"SHORT SELLING is switched on for strategy {', '.join(map(str, s.shorts))} (V2_SHORTS, or [strategies] shorts): these also bet on a "
              "fall, with the mirror image of their own rule. Every other strategy is unchanged.")
    mon = Monitor(s, demo=demo, dryrun=dry, safety=guard, executor=execu, demo_market=market, startup=startup, manager=parts["manager"],
                  actor=parts["actor"], hold=parts["hold"], clock_watch=parts["watch"], run_token=token)
    parts["attach"](mon)                                       # read only: the last reconciliation result and its age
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

    login = s.dashboard_login()
    print(f"Version 2 dashboard: http://{host}:{port}   (execution: {s.execution_mode}; stop with Ctrl+C)")
    if login:
        print(f"The dashboard asks for a name and a password (name: {login[0]}).")
    elif host not in ("127.0.0.1", "localhost", "::1"):
        print("WARNING: the dashboard answers on every network address of this machine and asks for NO password. "
              "On a server set V2_DASHBOARD_PASSWORD, or make sure the port cannot be reached from outside.")
    try:
        uvicorn.run(create_app(mon, login=login), host=host, port=port, log_level="warning")
    finally:
        clear_running(s.state_dir, token)                      # an orderly end: the next start need not wait
    return 0


if __name__ == "__main__":
    sys.exit(main())
