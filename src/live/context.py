"""What the advisor is told BEYOND the one trade it is asked about. READ ONLY: pure functions over copies. No network, no files, no orders.

A question carries one trade: its prices, 1-hour indicators and candles, costs, rules and earlier decisions. The bot knows more than
that, and a judgement made without it is made half blind. `build` adds, from what the bot already holds in memory:

  strategy       which strategy opened the trade, its idea, its own entry and exit rule, and what its readings say NOW (the same
                 readings the dashboard shows: is its signal still on, and the figures behind it)
  pair           for a hedge (the same strategy long one coin and short another): the other side, and the result of both together
  other_trades   every other open trade of the bot
  account        today's loss against the daily limit, the open exposure against its cap
  market         the indicators on this coin's 4-hour candles, and BTC's on 1 hour and 4 hours (the market's lead)

A part that cannot be worked out becomes {"unknown": "<why>"}. Nothing in here can stop or delay a question beyond that, and nothing
in here can act: the result is a plain dictionary that goes into the question and nowhere else.
"""
from __future__ import annotations

import pandas as pd

from . import manage_indicators as mi

LEAD = "BTC"
FOUR_HOURS = pd.Timedelta(hours=4)


def _ts(v) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _part(make) -> object:
    try:
        return make()
    except Exception as e:  # noqa: BLE001   (a missing part is said to be missing; the question still goes out)
        return dict(unknown=f"could not be worked out ({type(e).__name__})")


def strategy_id(key) -> int | None:
    """The strategy's number from a trade's key ("<strategy>:<coin>"), or None."""
    try:
        return int(str(key).split(":", 1)[0])
    except (TypeError, ValueError):
        return None


def _stop(t: dict):
    return t.get("sl") if t.get("stop_confirmed") and t.get("sl") is not None else None


def _price(prices, coin):
    try:
        px = prices.get(coin) if prices is not None else None
        return float(px) if px is not None and float(px) > 0 else None
    except (TypeError, ValueError):
        return None


def _usd(t: dict, px) -> float | None:
    return None if px is None else round(t["dir"] * (px - float(t["entry_price"])) * float(t["qty"]), 4)


def _row(t: dict, prices, now, names: dict) -> dict:
    px, entry = _price(prices, t["coin"]), float(t["entry_price"])
    return dict(trade=t["id"], strategy_coin=t["key"], strategy=names.get(strategy_id(t["key"])), coin=t["coin"], side="long" if t["dir"] > 0 else "short",
                entry_price=entry, price=px, profit=None if px is None else round(t["dir"] * (px / entry - 1), 6), unrealized_pnl_usd=_usd(t, px),
                hours_held=round((now - _ts(t["fill_time"])).total_seconds() / 3600, 3), confirmed_stop=_stop(t))


def _strategy(t: dict, st, reading, docs, hold_limit_hours) -> dict:
    out = dict(id=st.id, name=st.name, timeframe=st.timeframe, coins=list(getattr(st, "bases", []) or []), **docs(st),
               other_exits=f"its stop-loss, its take-profit, and the forced close {hold_limit_hours:g} hours after the fill" if hold_limit_hours is not None else
               "its stop-loss and its take-profit. There is NO time limit on this trade: nothing but the stop-loss, the take-profit, the "
               "strategy's exit signal or your EXIT ends it")
    r = reading(st, t["coin"])
    side = "long" if t["dir"] > 0 else "short"
    out["reading_now"] = dict(source=f"the strategy's own figures at its newest {st.timeframe} candle (what the dashboard shows)", candle=r.get("candle"),
                              signal_on=r.get("on"), signal_side=r.get("side"), signal_on_since=r.get("since"),
                              still_wants_this_trade=None if r.get("on") is None else bool(r.get("on") and r.get("side") == side),
                              checks=r.get("checks") or [], summary=r.get("summary") or None, strength_0_to_100=r.get("strength"),
                              problem=r.get("error") or None)
    return out


def _pair(t: dict, others: list, prices, now, names: dict, separate=()):
    """The other side of a hedge: the same strategy holds another coin in the opposite direction. None for an ordinary trade, and for a
    strategy in `separate` (short selling switched on: its long on one coin and its short on another are two bets, not one)."""
    sid = strategy_id(t["key"])
    sides = [o for o in others if sid is not None and sid not in separate and strategy_id(o["key"]) == sid and o["dir"] == -t["dir"]]
    if not sides:
        return None
    mine, rows = _usd(t, _price(prices, t["coin"])), [_row(o, prices, now, names) for o in sides]
    both = None if mine is None or any(r["unrealized_pnl_usd"] is None for r in rows) else round(mine + sum(r["unrealized_pnl_usd"] for r in rows), 4)
    return dict(note="this trade is ONE side of a hedge. The strategy bets on the two coins coming together, not on this coin's direction. "
                     "Judge both sides together. A decision here changes only THIS side: an EXIT leaves the other side open and unhedged.",
                other_side=rows, this_side_unrealized_pnl_usd=mine, both_sides_unrealized_pnl_usd=both)


def _market(coin: str, now, candles_1h, candles_4h, atr_average: int) -> dict:
    def four(c):
        return mi.snapshot((candles_4h or {}).get(c), now, atr_average, period=FOUR_HOURS)

    out = dict(note="completed candles only, production data; ratios and oscillators, never a demo trade price",
               this_coin_4h=_part(lambda: four(coin)))
    if coin != LEAD:
        out["btc_1h"] = _part(lambda: mi.snapshot((candles_1h or {}).get(LEAD), now, atr_average))
        out["btc_4h"] = _part(lambda: four(LEAD))
    return out


def build(trade: dict, *, now, trades: list, prices, strategies: list, reading, docs, candles_1h=None, candles_4h=None, account=None,
          hold_limit_hours=None, atr_average: int = 50) -> dict:
    """Everything listed at the top of this file, for ONE trade. Never raises."""
    now = _ts(now)
    by_id = {st.id: st for st in strategies or []}
    names = {i: st.name for i, st in by_id.items()}
    others = [o for o in trades or [] if o.get("id") != trade.get("id")]
    st = by_id.get(strategy_id(trade.get("key")))
    return dict(
        strategy=_part(lambda: _strategy(trade, st, reading, docs, hold_limit_hours)) if st is not None else dict(unknown="the strategy of this trade is not in the active list"),
        pair=_part(lambda: _pair(trade, others, prices, now, names, [i for i, x in by_id.items() if getattr(x, "independent_sides", False)])),
        other_trades=_part(lambda: [_row(o, prices, now, names) for o in others]),
        account=_part(account) if callable(account) else dict(unknown="not given"),
        market=_part(lambda: _market(trade["coin"], now, candles_1h, candles_4h, atr_average)),
    )
