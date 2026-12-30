"""Emergency stop for demo execution. Works even if the dashboard is hung (it only uses files, plus read-only exchange reads).

    python scripts/emergency_stop.py halt [reason...]   stop NEW entries now (exits, stop-losses and 4-24h rules keep working)
    python scripts/emergency_stop.py status             show halt state, loss baseline, recent safety events
    python scripts/emergency_stop.py resume --yes       clear the halt. The day's loss baseline is KEPT: after a loss-limit halt it halts again
                                                        at the next reading unless the account has recovered
    python scripts/emergency_stop.py resume --yes --reset-loss-baseline
                                                        clear the halt AND accept today's loss: the next reading is the new baseline (logged)
    python scripts/emergency_stop.py flatten-plan       READ-ONLY: list the orders a 'close everything' would need (nothing is sent)

This version cannot send orders, so there is no command that closes positions; `flatten-plan` only shows what would be needed.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.live.instance import NotOurState, claim_state_dir  # noqa: E402
from src.live.safety import EVENT_FILE, STATE_FILE, SafetyGuard, flatten_plan  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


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
        was, reset = g.halted() or {}, "--reset-loss-baseline" in argv
        print("Halt cleared." if g.resume("manual", reset_loss_baseline=reset) else "There was no halt.")
        if reset:
            print("Today's loss baseline was dropped: the next equity reading is the new baseline. This is recorded in the safety events.")
        elif was.get("source") == "loss-limit":
            print("The daily loss limit still counts from the same baseline. If the account is still at or below the limit, trading halts again at\n"
                  "the next reading. To accept today's loss and go on: resume --yes --reset-loss-baseline")
        return 0
    if cmd == "status":
        h = g.halted()
        print("HALTED" if h else "not halted", "-", (h or {}).get("reason", ""), (h or {}).get("time", ""))
        st = json.loads((s.state_dir / STATE_FILE).read_text()) if (s.state_dir / STATE_FILE).exists() else {}
        print("loss limit:", f"{s.loss_limit:.0%}", "| day:", st.get("day"), "| loss baseline:", st.get("start_equity"),
              "| first reading of the day:", st.get("first_equity"), "| baseline resets today:", len(st.get("resets") or []))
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
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
