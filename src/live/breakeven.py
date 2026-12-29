"""Phase 5: the stop price at which ONE trade ends at zero after its costs. Pure arithmetic: no network, no files, never raises.

A stop is a market order, so it fills a little worse than its trigger price. With
    E = the real entry fill price        q = the quantity           fee_in = the entry fee really charged
    r = the estimated exit fee rate      s = the slippage allowance funding = booked to this trade so far (+ received, - paid)
the exit FILL that gives a net result of exactly zero is
    long:   fill = (E*q + fee_in - funding) / (q * (1 - r))        and the stop that fills there:  stop = fill / (1 - s)
    short:  fill = (E*q - fee_in + funding) / (q * (1 + r))                                        stop = fill / (1 + s)
The result is moved onto the price grid AWAY from a loss (up for a long, down for a short).

Nothing is ever guessed. A figure that is missing or impossible gives ok = False with the reason; the caller then has no breakeven.
Funding that will be charged LATER is not known and not in the result: the figure is true for the moment it was worked out.
"""
from __future__ import annotations

from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

MAX_RATE = Decimal("0.05")              # a fee rate or slippage allowance above 5% is a mistake, not a setting


def _dec(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        x = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return x if x.is_finite() else None


def _no(code: str, why: str) -> dict:
    return dict(ok=False, code=code, why=why, price=None, parts=None)


def breakeven(*, direction, entry_price, qty, qty_open, entry_fee, exit_fee_rate, slippage, funding, tick) -> dict:
    """-> dict(ok, code, why, price, parts). `qty` is the filled entry quantity, `qty_open` what is still open (they must be equal:
    the entry fee of a partly closed trade cannot be shared out here)."""
    try:
        return _work(direction, entry_price, qty, qty_open, entry_fee, exit_fee_rate, slippage, funding, tick)
    except Exception as e:  # noqa: BLE001   (a calculation that breaks gives no breakeven, never a wrong one)
        return _no("breakeven_error", f"the calculation failed ({type(e).__name__})")


def _work(direction, entry_price, qty, qty_open, entry_fee, exit_fee_rate, slippage, funding, tick) -> dict:
    if isinstance(direction, bool) or direction not in (1, -1):
        return _no("side_unknown", "the trade's side is not known")
    E, q, left, fee, r, s, f, grid = (_dec(x) for x in (entry_price, qty, qty_open, entry_fee, exit_fee_rate, slippage, funding, tick))
    if E is None or E <= 0:
        return _no("entry_unknown", "the real entry fill price is not known")
    if q is None or q <= 0 or left is None:
        return _no("qty_unknown", "the trade's quantity is not known")
    if left != q:
        return _no("partly_closed", f"{left} of {q} is still open: the entry fee of a partly closed trade is not shared out here")
    if fee is None or fee < 0:
        return _no("entry_fee_unknown", "the entry fee that was really charged is not known")
    if r is None or not 0 <= r <= MAX_RATE:
        return _no("exit_fee_unknown", "the exit fee rate is not known")
    if s is None or not 0 <= s <= MAX_RATE:
        return _no("slippage_unknown", "the slippage allowance is not set")
    if f is None:
        return _no("funding_unknown", "the funding paid so far is not known")
    if grid is None or grid <= 0:
        return _no("grid_unknown", "the price grid of this coin is not known")
    if direction > 0:
        fill = (E * q + fee - f) / (q * (1 - r))
        raw = fill / (1 - s)
    else:
        fill = (E * q - fee + f) / (q * (1 + r))
        raw = fill / (1 + s)
    if not fill.is_finite() or fill <= 0 or raw <= 0:
        return _no("impossible", "the costs are larger than the trade: no breakeven price exists")
    price = (raw / grid).to_integral_value(ROUND_CEILING if direction > 0 else ROUND_FLOOR) * grid
    if price <= 0:
        return _no("impossible", "the breakeven price would not be above zero")
    return dict(ok=True, code="", why="", price=float(price),
                parts=dict(entry_price=float(E), qty=str(q), entry_fee=float(fee), exit_fee_rate=float(r), exit_fee_estimate=float(fill * q * r),
                           slippage_allowance=float(s), funding_so_far=float(f), fill_needed=float(fill), before_grid=float(raw),
                           note="true for this moment only: funding charged later is not in it; the exit fee and slippage are estimates"))
