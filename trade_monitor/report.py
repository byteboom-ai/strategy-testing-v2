"""The Discord message of one closed trade: one embed, made once from its story. Pure: no files, no network.

Discord allows 6000 characters in one embed and 1024 in one field. Most trades fit. When a long trade does not, the least important lines of the
timeline are shortened first, and the COMPLETE story goes along as a text file in the SAME message. It is never split into two messages.
"""
from __future__ import annotations

import re

from .util import clock, cut, day, duration, moment, money, percent, price, quantity

GREEN, RED, GREY = 0x2ECC71, 0xE74C3C, 0x95A5A6
TOTAL, FIELD, FIELDS = 5900, 1024, 25                    # Discord's limits (the total is 6000)
WIDE = 34                                                # characters of a table line that still fit on a phone
_MARKDOWN = re.compile(r"([\\*_~|`<>\[\]])")


def size(text: str) -> int:
    """Length as Discord may count it (an emoji can count as two)."""
    return len(text.encode("utf-16-le")) // 2


def plain(text: str) -> str:
    """Text from a record, so that Discord shows it as it is and not as formatting."""
    return _MARKDOWN.sub(r"\\\1", text)


def _table(rows) -> str:
    width = max(len(a) for a, _ in rows) + 2
    return "```\n" + "\n".join(f"{a:<{width}}{b:>{max(WIDE - width, len(b))}}".replace("`", "'") for a, b in rows) + "\n```"


def _tables(s: dict) -> list[tuple[str, list[tuple[str, str]]]]:
    """The parts of the report with their rows. The same ones in the message and in the text file."""
    out = [("Opening", [("Entry price", price(s["entry_price"])), ("Quantity", quantity(s["qty"])), ("Position size", money(s["notional"])),
                        ("Leverage", f"{s['leverage']}x"), ("Date", "not known" if s["opened_ms"] is None else day(s["opened_ms"])),
                        ("Time (UTC)", "not known" if s["opened_ms"] is None else clock(s["opened_ms"], True))]),
           ("Closing", [("Exit price", price(s["exit_price"])), ("Date", day(s["closed_ms"])), ("Time (UTC)", clock(s["closed_ms"], True)),
                        ("Holding time", duration(s["held_ms"]))]),
           ("Stop-loss and take-profit", [("Initial SL", _level(s["initial_sl"])), ("Final SL", _level(s["final_sl"])),
                                          ("Initial TP", _level(s["initial_tp"])), ("Final TP", _level(s["final_tp"]))]),
           ("Result", [("Gross PnL", money(s["gross"], True)), ("Trading fees", money(None if s["fees"] is None else -s["fees"], True)),
                       *([("Funding", money(s["funding"], True))] if s["env"] != "PAPER" else []),
                       ("Net realized PnL", money(s["net"], True)), ("Net PnL %", percent(s["pnl_percent"]))])]
    a = s["ai"]
    rows = [("Total Claude calls", str(a["calls"]))]
    if a["calls"]:
        rows += [("HOLD", str(a["hold"])), ("CLOSE", str(a["close"])), ("MOVE SL", str(a["move_sl"])), ("No answer", str(a["no_answer"])),
                 ("Answers accepted", str(a["accepted"])), ("Answers rejected", str(a["rejected"])), ("SL/TP updates planned", str(a["proposed"])),
                 ("SL updates executed", str(a["sl_done"])), ("TP updates executed", str(a["tp_done"])), ("Closings executed", str(a["close_done"])),
                 ("Failed actions", str(a["failed"]))]
    if a["not_asked"]:
        rows.append(("Not asked (limit)", str(a["not_asked"])))
    return out + [("Claude AI activity", rows)]


def _level(v) -> str:
    return "none" if v is None else price(v)


# -------------------------------------------------------------------------------- the timeline
def _written(line, detail: int, text) -> str:
    """detail 3: everything. 2: Claude's words shortened. 1: only what happened. 0: that, shortened."""
    out = cut(line.text, 110) if detail == 0 else cut(line.text, 260) if detail < 3 else line.text
    out = text(out)
    if detail >= 2 and line.more:
        out += ". " + text(line.more)
    if detail >= 2 and line.quote:
        out += ("" if out.endswith(".") else ".") + text(' Its reason: "' + (cut(line.quote, 140) if detail == 2 else line.quote) + '"')
    return out


def _timeline(lines, detail: int) -> list[str]:
    out, today, several = [], None, len({day(x.ms) for x in lines}) > 1
    for x in lines:
        if several and day(x.ms) != today:
            today = day(x.ms)
            out.append(f"**{today}**")
        out.append(f"`{clock(x.ms)}` {_written(x, detail, plain)}")
    return out


def _fields(rows: list[str]) -> list[str]:
    """The lines, packed into as few field values as possible (1024 characters each). A line is never cut in two."""
    out: list[str] = []
    for r in rows:
        if out and size(out[-1]) + 1 + size(r) <= FIELD:
            out[-1] += "\n" + r
        else:
            out.append(r)
    return out


def _fitting(lines, room: int, free_fields: int) -> tuple[list[str], bool]:
    """The timeline as field values that fit. -> (values, is anything shortened or left out)."""
    head = size("Trade timeline (UTC)")
    fits = lambda values: len(values) <= free_fields and sum(size(v) for v in values) + head * len(values) <= room and all(size(v) <= FIELD for v in values)  # noqa: E731
    shown = [x for x in lines if not x.file_only]
    for detail, which in ((3, shown), (2, shown), (1, shown), (1, [x for x in shown if not x.minor]), (0, [x for x in shown if not x.minor])):
        values = _fields(_timeline(which, detail))
        if fits(values):
            return values, detail < 3 and values != _fields(_timeline(shown, 3))
    which = [x for x in shown if not x.minor]
    for keep in range(len(which) - 1, 1, -1):                       # the beginning and the end stay, the middle is in the file
        first = keep // 2
        rows = _timeline(which[:first], 0) + [f"*… {len(which) - keep} more events: see the attached file …*"] + _timeline(which[len(which) - (keep - first):], 0)
        values = _fields(rows)
        if fits(values):
            return values, True
    return ["See the attached file."], True


# -------------------------------------------------------------------------------- message and file
def build(s: dict) -> tuple[dict, str | None]:
    """-> (the message for Discord, the text file that goes with it or None)."""
    result = s["result"]
    title = f"TRADE COMPLETED  ·  {result}"
    about = [f"# {money(s['net'], True) if s['net'] is not None else 'PnL not known'}", f"**{plain(s['symbol'])} · {s['side']} · {s['env_label']}**",
             f"Strategy: {plain(cut(s['strategy'], 80))}", f"Closed because: **{plain(cut(s['reason'], 160))}**" + (f" ({plain(cut(s['closed_by'], 80))})" if s["closed_by"] else "")]
    footer = f"Trade ID {cut(s['trade_id'], 80)} · Figures: {s['result_from']}"
    fields = [dict(name=name, value=_table(rows), inline=False) for name, rows in _tables(s)]
    if not s["ai"]["calls"]:
        fields[-1]["value"] += "Claude is not used for paper trades." if s["env"] == "PAPER" else "Claude was never called for this trade."
    last = [dict(name="Net realized PnL", value=f"**{money(s['net'], True)}** ({percent(s['pnl_percent'])})", inline=False)]
    if s["notes"]:
        last.insert(0, dict(name="Notes", value=plain(cut(" ".join(s["notes"]), 500)), inline=False))
    used = size(title) + size("\n".join(about)) + size(footer) + sum(size(f["name"]) + size(f["value"]) for f in fields + last)
    values, shortened = _fitting(s["timeline"], TOTAL - used, FIELDS - len(fields) - len(last))
    fields += [dict(name="Trade timeline (UTC)" if i == 0 else "\u200b", value=v, inline=False) for i, v in enumerate(values)]
    embed = dict(title=title, description="\n".join(about), color=GREY if s["net"] is None or s["net"] == 0 else GREEN if s["net"] > 0 else RED,
                 fields=fields + last, footer=dict(text=footer))
    return dict(embeds=[embed], allowed_mentions=dict(parse=[])), full_text(s) if shortened else None


def full_text(s: dict) -> str:
    """The complete story as plain text."""
    out = [f"TRADE COMPLETED: {s['result']}", f"{s['symbol']} {s['side']}, {s['env_label']}", f"Trade ID: {s['trade_id']}", f"Strategy: {s['strategy']}",
           f"Closed because: {s['reason']}" + (f" ({s['closed_by']})" if s["closed_by"] else ""),
           f"Opened: {moment(s['opened_ms'])}", f"Closed: {moment(s['closed_ms'])}"]
    for name, rows in _tables(s):
        out += ["", name] + [f"  {a:<24}{b}" for a, b in rows]
    out += ["", "Trade timeline (UTC)"]
    for x in s["timeline"]:
        out.append(f"  {day(x.ms)} {clock(x.ms, True)}  {_written(x, 3, str)}")
    if s["notes"]:
        out += ["", "Notes"] + [f"  {n}" for n in s["notes"]]
    return "\n".join(out + ["", f"Figures: {s['result_from']}", f"Net realized PnL: {money(s['net'], True)} ({percent(s['pnl_percent'])})", ""])
