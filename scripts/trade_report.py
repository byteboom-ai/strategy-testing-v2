"""Write every Binance DEMO trade (open and closed) to results/trade_report_v2.html and .csv. Read-only: sends no orders.

    python scripts/trade_report.py
"""
import csv
import html
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.live.instance import NotOurState, check_state_dir  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402

STATE = LiveSettings.from_env().state_dir / "demo_exec"


def load(name, default):
    p = STATE / name
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def local(t: datetime) -> str:
    return t.astimezone().strftime("%Y-%m-%d %H:%M")


def rows():
    out = []
    for p in load("exec_book.json", {}).get("positions", {}).values():
        out.append(dict(status="OPEN", strategy=p["name"], coin=p["coin"], side=p["side"], qty=p.get("qty"),
                        opened=local(datetime.fromisoformat(p["entry_time"])), closed="", entry=p["entry_price"],
                        exit="", fees="", funding="", net="", reason=""))
    fixes = load("corrections.json", {}).get("corrections", [])
    for t in reversed(load("exec_legs.json", {}).get("trades", [])):
        for c in fixes:
            if all(t.get(k) == v for k, v in c["match"].items()):
                t = {**t, **c["set"]}
        end = datetime.fromisoformat(t["time"])
        r = lambda v, n: "" if v is None else round(v, n)   # noqa: E731  (unknown stays empty, never 0)
        out.append(dict(status="CLOSED", strategy=t["strategy"], coin=t["coin"], side=t["side"], qty=t["qty"],
                        opened=local(end - timedelta(hours=t["hold_hours"])), closed=local(end), entry=r(t["entry_price"], 6),
                        exit=r(t["exit_price"], 6), fees=r(t["fees"], 4), funding=r(t.get("funding"), 4), net=r(t["net_pnl"], 4), reason=t["reason"]))
    return out


def main() -> None:
    try:
        check_state_dir(STATE.parent)
    except NotOurState as e:
        raise SystemExit(f"STOPPED: {e}") from None
    data = rows()
    if not data:
        print("No demo trades recorded yet.")
        return
    out = ROOT / "results"
    out.mkdir(exist_ok=True)
    with open(out / "trade_report_v2.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(data[0]))
        w.writeheader()
        w.writerows(data)
    closed = [r for r in data if r["status"] == "CLOSED" and r["reason"] != "test"]
    known = [r for r in closed if r["net"] != ""]
    wins = sum(r["net"] > 0 for r in known)
    head = "".join(f"<th>{h}</th>" for h in data[0])
    body = "".join("<tr>" + "".join(f"<td>{html.escape(str(v))}</td>" for v in r.values()) + "</tr>" for r in data)
    (out / "trade_report_v2.html").write_text(
        "<!doctype html><meta charset='utf-8'><title>Demo trade report</title>"
        "<style>body{font:14px system-ui;margin:24px}table{border-collapse:collapse}"
        "th,td{border:1px solid #ccc;padding:4px 8px;text-align:left}th{background:#f2f2f2}</style>"
        "<h1>Binance demo trade report</h1>"
        f"<p>Generated {local(datetime.now().astimezone())}. Closed trades: {len(closed)} ({wins} won, {len(known) - wins} lost), "
        f"net {sum(r['net'] for r in known):+.2f} USDT after fees and funding. Open: {len(data) - len([r for r in data if r['status'] == 'CLOSED'])}. "
        "Test trades are listed but not counted. Times are local; a close time is the time of the last fill, or when the bot found it if Binance gave none.</p>"
        f"<table><tr>{head}</tr>{body}</table>", encoding="utf-8")
    print(f"{len(data)} rows -> {out / 'trade_report_v2.html'} and trade_report_v2.csv")


if __name__ == "__main__":
    main()
