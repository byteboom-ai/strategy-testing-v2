"""Step 2 dry run on REAL data: what would the demo execution send right now? NOTHING is sent to Binance.

Uses real prices/signals (public data), the real demo exchange rules and the real (empty) demo futures balance (read-only),
and the planned 5,000 USDT equity for sizing. Writes only to state_v2/demo_dryrun/whatif/ (the paper state is never touched).
Needs V2_BINANCE_TRADING_MODE=demo.
"""
import dataclasses
import logging
import shutil
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import ExecConfig  # noqa: E402
from src.live.book import Signal  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.execution import DryRunExecutor, SymbolRules  # noqa: E402
from src.live.monitor import Monitor  # noqa: E402
from src.live.instance import NotOurState, claim_state_dir  # noqa: E402
from src.live.settings import LiveSettings, setup_logging  # noqa: E402

H = pd.Timedelta(hours=1)


def main() -> None:
    setup_logging(logging.WARNING)
    s0 = LiveSettings.from_env()
    try:
        claim_state_dir(s0.state_dir)
    except NotOurState as e:
        print("STOPPED:", e)
        return
    folder = s0.state_dir / "demo_dryrun" / "whatif"
    shutil.rmtree(folder, ignore_errors=True)               # scratch folder of this report only
    folder.mkdir(parents=True)
    s = dataclasses.replace(s0, state_dir=folder / "paper")
    cl = DemoClient(s0)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    avail = float(cl._signed("futures", "/fapi/v2/account").get("availableBalance", 0))
    marks = {m["symbol"]: float(m["markPrice"]) for m in cl.public("futures", "/fapi/v1/premiumIndex")}
    print(f"real demo futures available balance: {avail:.2f} USDT | assumed equity for sizing: {s.dryrun_assumed_equity:.0f} USDT "
          f"-> {s.dryrun_assumed_equity / 9:.2f} per strategy")

    def build():
        d = DryRunExecutor(folder, ExecConfig(), rules, avail, s.dryrun_assumed_equity, enter_existing=True, marks=marks, name="whatif")
        return Monitor(s, dryrun=d), d

    m, d = build()
    for _ in range(5):                                      # the public API occasionally times out: poll until the feed is healthy
        m.cycle()
        if m.feed.prices and not m.feed.errors:
            break
    print("\n== 1. Orders that would be sent now (enter-existing ON for this what-if only) ==")
    for r in d.journal.records:
        q = r["request"]
        if r["kind"] == "entry":
            c = r.get("checks", {})
            print(f"  [{r['status']}] {r['strategy'][:28]:28s} {q.get('symbol', ''):9s} {q.get('side', '')} {q.get('positionSide', '')} {q.get('type', '')} "
                  f"qty {q.get('quantity', '-')}  ~{r.get('notional', 0):.2f} USDT  margin needed {c.get('margin_needed', '-')}")
            if r["reason"]:
                print("       note:", r["reason"])
        elif r["kind"] == "stop_loss":
            print(f"        {r['kind']:11s} {q['type']} trigger {q['triggerPrice']} qty {q['quantity']} ({q['side']} {q['positionSide']})")
        else:
            print(f"  [{r['status']}] {r['strategy']}: {r['reason']}")
    print("  summary:", d.summary())
    assert d.summary()["sent"] == 0

    print("\n== 2. Duplicate protection ==")
    n = len(d.journal.records)
    m.cycle(); m.cycle()
    print(f"  two more polls: journal {n} -> {len(d.journal.records)} records")
    m, d = build()                                          # simulated restart from the same files
    for _ in range(5):
        m.cycle()
        if m.feed.prices and not m.feed.errors:
            break
    print(f"  after a restart: journal {len(d.journal.records)} records, open positions restored {len(d.book.positions)}")
    first = d.journal.records[0]["client_id"]
    print(f"  re-adding an existing client id {first}: accepted={d.journal.add(dict(client_id=first, kind='entry'))} "
          f"(refusals so far: {d.journal.duplicates_refused})")

    print("\n== 3. 4h minimum / stop-loss immediately / 24h maximum (simulated clock on the what-if book) ==")
    pos = [p for p in d.book.positions.values() if not p.get("carry")]
    if len(pos) < 3:
        print("  fewer than 3 open what-if positions right now; the unit tests cover these rules (tests/test_live_execution.py)")
        return
    a, b, c = pos[:3]
    t0 = pd.Timestamp(a["entry_time"])

    def run(p, when, w, price):
        sg = Signal(p["sid"], p["name"], "1d", t0 - pd.Timedelta(days=1), {p["coin"]: w}, {p["coin"]: 1.0}, fresh=True)
        before = len(d.journal.records)
        d.step(when, [sg], {p["coin"]: price}, {}, prices_ok=True)
        return d.journal.records[before:]

    def show(title, new):
        print(f"  {title}: ", [f"{r['kind']}({r['reason'][:34]})" for r in new] or "nothing (no order)")

    show(f"A {a['coin']} exit signal at 3h59m ", run(a, t0 + pd.Timedelta(hours=3, minutes=59), 0.0, a["entry_price"]))
    show(f"A {a['coin']} exit signal at 4h00m ", run(a, t0 + pd.Timedelta(hours=4), 0.0, a["entry_price"]))
    px = b["sl"] - b["dir"] * 0.0001 * b["entry_price"]
    show(f"B {b['coin']} price through stop after 2 min ", run(b, t0 + pd.Timedelta(minutes=2), b["dir"], px))
    show(f"C {c['coin']} still open at 23h50m, no signal ", run(c, t0 + pd.Timedelta(hours=23, minutes=50), c["dir"], c["entry_price"]))
    show(f"C {c['coin']} at 24h00m, signal still on ", run(c, t0 + pd.Timedelta(hours=24), c["dir"], c["entry_price"]))
    print("  final:", d.summary())


if __name__ == "__main__":
    main()
