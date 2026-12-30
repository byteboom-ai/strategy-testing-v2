"""Emergency stop for demo execution. Works even if the dashboard is hung (it uses files and its own connection to the demo account).

    python scripts/emergency_stop.py halt [reason...]   stop NEW entries now (exits, stop-losses and 4-24h rules keep working)
    python scripts/emergency_stop.py status             show halt state, loss baseline, the last close-all, recent safety events
    python scripts/emergency_stop.py resume --yes       clear the halt. The day's loss baseline is KEPT: after a loss-limit halt it halts again
                                                        at the next reading unless the account has recovered
    python scripts/emergency_stop.py resume --yes --reset-loss-baseline
                                                        clear the halt AND accept today's loss: the next reading is the new baseline (logged)
    python scripts/emergency_stop.py flatten-plan       READ-ONLY: list the orders a 'close everything' would need (nothing is sent)
    python scripts/emergency_stop.py close-all          CLOSE every open trade of Version 2 on the demo account. It shows what it will do
                                                        and asks you to type CLOSE ALL. (Without a keyboard: --confirm "CLOSE ALL")
    python scripts/emergency_stop.py close-all --withdraw   end a close-all that is not finished (trades already closing are still closed)

close-all: new trades are halted first and stay halted. Each trade is closed for its own recorded quantity. Nothing Version 2 has no
record of is touched: it is listed. "DONE" is printed only when the account was read again and nothing of Version 2 is left.
A running Version 2 does the work itself at its next cycle (it owns the records); with none running, this command does it,
and keeps at it for about ten minutes. Only one program works on the trade records at a time (RUNNING.json in the state folder).
With execution switched off (V2_EXECUTION_MODE=off) no order can be sent, so close-all then only says what is open.
"""
import json
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.instance import NotOurState, claim_state_dir, clear_running, mark_running, new_run_token, other_runner, runner  # noqa: E402
from src.live.safety import EVENT_FILE, STATE_FILE, SafetyGuard, flatten_plan  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402

WAIT_SECONDS = 120            # how long close-all waits for a running Version 2 to finish
PASSES = 100                  # how often close-all looks again when it does the work itself (about ten minutes: an exit Binance refuses
                              # is sent again after 15, 30, 60, 120 and 300 seconds, and ten looks saw only the first two of those)


def pause(seconds: float) -> None:
    time.sleep(seconds)


def clock():
    import pandas as pd

    return pd.Timestamp.now(tz="UTC")


def bot_answers(s) -> bool:
    """Is a Version 2 running? The same test as at its start: does something answer on its dashboard port?"""
    host = "127.0.0.1" if s.host in ("0.0.0.0", "") else s.host
    with socket.socket() as sk:
        sk.settimeout(1.0)
        return sk.connect_ex((host, s.port)) == 0


def build(s, guard):
    """For close-all without a running Version 2: (the executor, or None when no trade is on record; a function that reads the account once)."""
    from src.live.demo import DemoAccount, DemoClient
    from src.live.execution import SymbolRules
    from src.live.executor import maybe_build_executor

    cl = DemoClient(s)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    acct = DemoAccount(s, read_exchange=True)

    def reader():
        acct.refresh()
        return acct.state().get("exchange") or dict(ok=False, error=acct.state().get("detail", "no reading"))

    return maybe_build_executor(s, rules, guard), reader


def hand_over(s, ca, wait: float) -> int:
    req = ca.ask(s.state_dir)
    print(f"Handed to the running Version 2 (request {req['id']}). It acts at its next cycle; waiting up to {wait:.0f} seconds.")
    end, shown = time.monotonic() + wait, None
    while True:
        r = ca.read(s.state_dir) or {}
        rep = r.get("report") if r.get("id") == req["id"] else None
        if rep and rep["text"] != shown:
            shown = rep["text"]
            print("\n".join(ca.lines(rep)))
        if rep and r["status"] in ca.FINAL:
            return 0 if r["status"] == "done" else 1
        if time.monotonic() >= end:
            break
        pause(2.0)
    print(f"NOT CONFIRMED: the running Version 2 did not finish within {wait:.0f} seconds." if shown else
          f"NOT CONFIRMED: the running Version 2 did not answer within {wait:.0f} seconds. Nothing is known to be closed.")
    print("The request stays in place for a few more minutes; `status` shows it. If the program hangs: stop it, then run close-all again.\n"
          "It then does the work itself.")
    return 1


def direct(s, g, ca, passes: int = PASSES) -> int:
    token = new_run_token()
    try:
        return _direct(s, g, ca, passes, token)
    finally:
        clear_running(s.state_dir, token)                                    # only its own note; the next program need not wait


def _direct(s, g, ca, passes: int, token: str) -> int:
    from src.live.executor import SETTLE_SECONDS, unfinished_trades
    from src.live.instance import StartupCheck, initialized

    def end(rep, code):
        ca.answer(s.state_dir, req, rep)                                     # kept on record; `status` and the dashboard show it
        print("\n".join(ca.lines(rep)))
        return code

    on_record = unfinished_trades(s.state_dir / "demo_exec")
    if not initialized(s.state_dir):
        print("Version 2 has never passed its first start on this demo account, so it has no trades. Nothing to close.")
        return 0
    busy = other_runner(s.state_dir, token)
    if busy:                                                                 # (a running bot was handed the work before this point)
        print(f"NOTHING WAS SENT: another Version 2 program ({busy['role']}, process {busy['pid']}) reported {busy['age']:.0f} seconds ago that it works "
              "on the trade records.\nTwo programs must not write the same records. Wait until it has ended, then run this command again. "
              "New trades stay halted.")
        return 1
    mark_running(s.state_dir, "close-all", token)
    req = ca.ask(s.state_dir)
    try:
        ex, reader = build(s, g)
        reading = reader()
    except Exception as e:  # noqa: BLE001
        return end(ca.blocked(f"the demo account or Version 2's records could not be read ({type(e).__name__})", on_record), 2)
    if not (reading and reading.get("ok")):
        return end(ca.blocked("the demo account could not be read: " + str((reading or {}).get("error") or "no reading"), on_record), 2)
    st = StartupCheck(s.state_dir).check(reading)
    if st.status == "refused" and on_record:
        return end(ca.blocked("the account check allows no orders: " + st.text[:400], on_record), 2)
    if ex is None:
        rep = ca.survey_records(s.state_dir, reading)
        return end(rep, 0 if rep["status"] == "done" else 1)
    ex.frozen_sides = set(st.frozen) if st.status == "limited" else set()
    ex.entry_block = "close-all"
    ex.resolve_unfinished_orders(clock())
    rep, shown = None, None
    for _ in range(passes):
        now = clock()
        if (runner(s.state_dir) or {}).get("token") != token:                # another program wrote its note over ours: the records are its now
            print("STOPPED: another Version 2 program has taken over the trade records. This command sends nothing more; look at `status`.")
            return 1
        mark_running(s.state_dir, "close-all", token)
        ca.step(ex, g, now)
        pause(SETTLE_SECONDS + 1.0)                                          # Binance needs a moment before it shows what the orders did
        reading = reader()
        if reading and reading.get("ok") and ex.reading_is_current(reading):
            ex.reconcile_and_repair(reading, now)                            # books stops that fired; cancels a stop of ours that no trade needs any more
        rep = ca.survey(ex, reading, now)
        if rep["status"] == "done" or (rep["status"] == "working" and not rep["left"] and not rep["our_orders"]):
            break                                                            # done, or only things the program will not close are left
        if rep["text"] != shown:
            shown = rep["text"]
            print(shown, "(looking again)")
    if rep["status"] != "done" and (rep["left"] or rep["our_orders"] or rep["status"] == "unknown"):
        print("A trade that is still closing stays on record as 'closing': run this command again, or start Version 2, to carry on.")
    return end(rep, 0 if rep["status"] == "done" else 1)


def close_all(s, g, argv: list[str], ask=input) -> int:
    from src.live import close_all as ca
    from src.live.executor import unfinished_trades

    if "--withdraw" in argv:
        r = ca.withdraw(s.state_dir, "withdrawn by a person")
        print("No close-all is waiting." if r is None else
              f"The close-all request {r['id']} was ended. Trades that are already closing are still closed. The halt stays: resume --yes clears it.")
        return 0
    on_record = unfinished_trades(s.state_dir / "demo_exec")
    if s.execution_mode != "demo" or not s.keys_configured:
        print(f"NOTHING WAS SENT. Execution mode is '{s.execution_mode}'" + ("" if s.keys_configured else " and the API keys are not set")
              + ": Version 2 cannot send any order, so it cannot close anything.")
        for t in on_record:
            print("   open on record:", t)
        print("Their stop-loss on Binance is all that protects them." if on_record else "No open trade is on record.")
        print("Switching execution on is a person's decision (V2_EXECUTION_MODE=demo). After that, run this command again.")
        return 2
    note = other_runner(s.state_dir, "")
    running = bot_answers(s) or bool(note and note["role"] == "bot")         # a bot whose dashboard hangs still renews its note every cycle
    print("close-all will:\n  1. halt new trades (the halt stays until a person resumes)\n  2. close every open trade of Version 2 on the DEMO account, "
          "each for its own recorded quantity\n  3. read the account again and say what is left. Nothing Version 2 has no record of is touched.")
    print(f"Open trades on record: {len(on_record)}" + ("" if on_record else " (the account is still read and checked)"))
    for t in on_record:
        print("   ", t)
    print(f"A running Version 2 answers on port {s.port}, or reported in the last three minutes: it does the work at its next cycle." if running else
          f"No Version 2 answers on port {s.port} and none has reported in the last three minutes: this command does the work itself.")
    if "--confirm" in argv:
        typed = argv[argv.index("--confirm") + 1] if argv.index("--confirm") + 1 < len(argv) else ""
    else:
        try:
            typed = ask(f"Type {ca.PHRASE} to go on: ")
        except (EOFError, KeyboardInterrupt):
            typed = ""
    if typed.strip() != ca.PHRASE:
        print("Not confirmed. Nothing was halted and nothing was sent.")
        return 1
    ca.halt(g)
    print("New trades are halted.")
    wait = float(argv[argv.index("--wait") + 1]) if "--wait" in argv and argv.index("--wait") + 1 < len(argv) else WAIT_SECONDS
    return hand_over(s, ca, wait) if running else direct(s, g, ca)


def main(argv: list[str]) -> int:
    s = LiveSettings.from_env()
    try:
        claim_state_dir(s.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return 2
    g = SafetyGuard(s.state_dir, loss_limit=s.loss_limit)
    cmd = argv[0] if argv else "status"
    if cmd == "halt":
        reason = " ".join(a for a in argv[1:] if not a.startswith("--")) or "manual emergency stop"
        print("HALTED." if g.halt(reason, "manual") else "Already halted:", (g.halted() or {}).get("reason"))
        return 0
    if cmd == "resume":
        if "--yes" not in argv:
            print("This clears the halt and allows new demo entries again. Re-run with --yes to confirm.")
            return 1
        from src.live import close_all as ca

        if ca.withdraw(s.state_dir, "ended by resume") is not None:
            print("A close-all was not finished: it was ended by this resume. Trades that are already closing are still closed.")
        was, reset = g.halted() or {}, "--reset-loss-baseline" in argv
        print("Halt cleared." if g.resume("manual", reset_loss_baseline=reset) else "There was no halt.")
        if reset:
            print("Today's loss baseline was dropped: the next equity reading is the new baseline. This is recorded in the safety events.")
        elif was.get("source") == "loss-limit":
            print("The daily loss limit still counts from the same baseline. If the account is still at or below the limit, trading halts again at\n"
                  "the next reading. To accept today's loss and go on: resume --yes --reset-loss-baseline")
        return 0
    if cmd == "status":
        from src.live import close_all as ca

        h = g.halted()
        print("HALTED" if h else "not halted", "-", (h or {}).get("reason", ""), (h or {}).get("time", ""))
        if (h or {}).get("earlier"):
            print("   before that:", h["earlier"].get("source"), "-", h["earlier"].get("reason"), h["earlier"].get("time") or "")
        st = json.loads((s.state_dir / STATE_FILE).read_text()) if (s.state_dir / STATE_FILE).exists() else {}
        print("loss limit:", f"{s.loss_limit:.0%}", "| day:", st.get("day"), "| loss baseline:", st.get("start_equity"),
              "| first reading of the day:", st.get("first_equity"), "| baseline resets today:", len(st.get("resets") or []))
        req = ca.read(s.state_dir)
        if req is not None:
            print(f"last close-all: {req['status']}, asked for at {req['requested_at'][:19]}")
            if req.get("report"):
                print("\n".join("   " + x for x in ca.lines(req["report"])))
        p = s.state_dir / EVENT_FILE
        for e in (json.loads(p.read_text())[-8:] if p.exists() else []):
            print("  ", e["time"][:19], e["kind"], e["text"])
        return 0
    if cmd == "flatten-plan":
        from src.live.demo import DemoClient, _exchange_state

        plan = flatten_plan(_exchange_state(DemoClient(s)))
        print("NOTHING IS SENT. A close-everything would need these orders:" if plan else "Nothing to close: no positions and no conditional orders of ours.")
        for x in plan:
            print("  ", x)
        return 0
    if cmd == "close-all":
        return close_all(s, g, argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
