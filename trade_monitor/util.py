"""Times and numbers, for reading Version 2's records and for writing the report. Times are kept as UTC milliseconds."""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone

HOUR_MS = 3_600_000
_FRACTION = re.compile(r"(\.\d{6})\d+")                 # Version 2 may write nanoseconds; datetime reads six digits


def to_ms(v) -> int | None:
    """An ISO time (or milliseconds) as UTC milliseconds. None = no usable time. A time without a zone is UTC, as in Version 2's records."""
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return int(v) if math.isfinite(v) else None
    try:
        t = datetime.fromisoformat(_FRACTION.sub(r"\1", str(v)))
    except ValueError:
        return None
    return int((t if t.tzinfo else t.replace(tzinfo=timezone.utc)).timestamp() * 1000)


def _utc(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc)


def iso(ms: int | None) -> str | None:
    return None if ms is None else _utc(ms).isoformat()


def day(ms: int) -> str:
    return _utc(ms).strftime("%d %b %Y")


def clock(ms: int, seconds: bool = False) -> str:
    return _utc(ms).strftime("%H:%M:%S" if seconds else "%H:%M")


def moment(ms: int | None) -> str:
    return "not known" if ms is None else f"{day(ms)}, {clock(ms)} UTC"


def num(v) -> float | None:
    """A finite number, or None. Never 0 for something that is not known."""
    if v is None or isinstance(v, bool):
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def price(v) -> str:
    v = num(v)
    if v is None:
        return "n/a"
    a = abs(v)
    return f"{v:,.2f}" if a >= 100 else f"{v:,.4f}" if a >= 1 else f"{v:.6f}"


def money(v, sign: bool = False) -> str:
    """Dollars. Less than a cent is shown with four digits, so a small fee does not look like none."""
    v = num(v)
    if v is None:
        return "n/a"
    text = f"{abs(v):,.4f}" if 0 < abs(v) < 0.01 else f"{abs(v):,.2f}"
    zero = not text.strip("0.,")
    return ("" if zero else "-" if v < 0 else "+" if sign else "") + "$" + text


def percent(v) -> str:
    v = num(v)
    return "n/a" if v is None else f"{v:+.2f}%"


def quantity(v) -> str:
    v = num(v)
    return "n/a" if v is None else f"{v:,.8f}".rstrip("0").rstrip(".")


def duration(ms: int | None) -> str:
    if ms is None:
        return "not known"
    if ms < 60_000:
        return f"{max(ms, 0) // 1000}s"
    m = ms // 60_000
    d, h, m = m // 1440, m // 60 % 24, m % 60
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m" if h else f"{m}m"


def one_line(v) -> str:
    return " ".join(str(v or "").split())


def cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
