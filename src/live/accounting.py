"""Profit of ONE trade, worked out from that trade's own orders. Pure arithmetic: no network, no files.

Several strategies share one Binance position, so Binance's own "realized profit" is measured from the AVERAGE entry price of everybody in
that position. It is therefore never used here. For each trade:

    gross = (own exit price - own entry price) x quantity closed, in the trade's direction
    net   = gross - own entry fee - own exit fees + own share of the funding payments

Slippage is already inside the fill prices, so it is shown as information and never subtracted a second time.
"""
from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

CENT8 = Decimal("0.00000001")
FUNDING_HOUR_MS = 3_600_000
FUNDING_GRACE_MS = 120_000              # Binance books a settlement a few seconds after the full hour


def D(v) -> Decimal:
    return v if isinstance(v, Decimal) else Decimal(str(v if v is not None else 0))


def order_cost(fills: dict | None, qty, px, fee_rate: float) -> dict:
    """Price and fee of one own order. fills: what Binance's trade records show for it (None = unreadable); px: the price in the order's answer.
    -> dict(px, fee, exact, read). Whatever the trade records do not cover is estimated at fee_rate, and exact is then False."""
    q = float(qty)
    if fills is None:
        return dict(px=px, fee=None if px is None else q * px * fee_rate, exact=False, read=False)
    seen = min(float(fills["qty"]), q)
    price = fills["avg"] if fills["complete"] or px is None else px          # some fills are missing: the order's own average covers all of them
    fee = fills["commission"] + fills.get("other_fee_quote", 0.0) * fee_rate + max(q - seen, 0.0) * price * fee_rate
    return dict(px=price, fee=fee, exact=bool(fills["complete"]) and not fills.get("other_fee_quote"), read=True)


def trade_result(direction: int, qty, entry: dict, exits: list[dict], funding=0.0) -> dict:
    """entry: order_cost(...) of the entry order for the whole quantity; exits: order_cost(...) + qty for every own order that closed a part.
    -> dict(gross, entry_fee, exit_fee, net, exit_px, closed_qty, source). Figures that cannot be known are None, never 0."""
    closed = sum(float(x["qty"]) for x in exits)
    out = dict(gross=None, entry_fee=entry["fee"], exit_fee=None, net=None, exit_px=None, closed_qty=closed, source="unavailable")
    if not entry["px"] or closed <= 0 or any(not x["px"] for x in exits):
        return out
    gross = sum(direction * (x["px"] - entry["px"]) * float(x["qty"]) for x in exits)
    exit_fee = sum(x["fee"] for x in exits)
    whole = abs(closed - float(qty)) <= 1e-9
    readable = entry["read"] and all(x["read"] for x in exits)
    source = "estimated" if not readable else "fills" if whole and entry["exact"] and all(x["exact"] for x in exits) else "fills (incomplete)"
    out.update(gross=gross, exit_fee=exit_fee, exit_px=sum(x["px"] * float(x["qty"]) for x in exits) / closed,
               net=gross - entry["fee"] - exit_fee + float(funding), source=source)
    return out


# ---------------------------------------------------------------------- funding
def size_at(trade: dict, ms: int) -> Decimal:
    """Signed quantity this trade held at a moment (+ long, - short). trade: dict(dir, qty, entry_ms, closings=[dict(qty, ms)], exit_ms)."""
    if ms < trade["entry_ms"] or (trade.get("exit_ms") is not None and ms > trade["exit_ms"]):
        return Decimal(0)
    left = D(trade["qty"]) - sum((D(c["qty"]) for c in trade.get("closings") or [] if c.get("ms") is not None and c["ms"] <= ms), Decimal(0))
    return max(left, Decimal(0)) * trade["dir"]


def holders_at(trades: list[tuple], ms: int) -> list[tuple]:
    """[(id, signed size)] of the trades that were open when a settlement was booked. trades: [(id, trade)]. Binance books it some seconds after
    the hour; when nobody was open at the booking time any more, the full hour itself decides."""
    held = [(i, s) for i, s in ((i, size_at(t, ms)) for i, t in trades) if s]
    hour = ms - ms % FUNDING_HOUR_MS
    if not held and 0 < ms - hour <= FUNDING_GRACE_MS:
        held = [(i, s) for i, s in ((i, size_at(t, hour)) for i, t in trades) if s]
    return held


def split_funding(amount, held: list[tuple], rate=None, mark=None) -> dict | None:
    """Share one funding payment out over the trades that held the position. The shares always add up to exactly `amount`.

    Only longs or only shorts were open: by size. Both sides were open: longs pay what shorts receive, and Binance does not say which side a row
    belongs to, so the payment is compared with rate x mark price x size of the longs, the shorts, and both together, and the closest one is it.
    None = that comparison needs the funding rate and it was not given."""
    amount = D(amount)
    if not held:
        return {}
    longs, shorts = [h for h in held if h[1] > 0], [h for h in held if h[1] < 0]
    group = held
    if longs and shorts:
        if rate is None or not mark:
            return None
        per_unit = -D(rate) * D(mark)
        group = min((longs, shorts, held), key=lambda g: abs(per_unit * sum(s for _, s in g) - amount))
        if sum(s for _, s in group) == 0:                                    # equal sizes on both sides: each gets its own charge
            shares = {i: (per_unit * s).quantize(CENT8, ROUND_DOWN) for i, s in group}
            return _exact(shares, amount, group)
    total = sum(s for _, s in group)
    return _exact({i: (amount * s / total).quantize(CENT8, ROUND_DOWN) for i, s in group}, amount, group)


def _exact(shares: dict, amount: Decimal, group: list[tuple]) -> dict:
    """Give the rounding remainder to the largest holder, so nothing is lost or counted twice."""
    big = max(group, key=lambda h: abs(h[1]))[0]
    shares[big] += amount - sum(shares.values(), Decimal(0))
    return shares
