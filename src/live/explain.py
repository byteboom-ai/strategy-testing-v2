"""Why is this trade open? Rebuilds, from the same closed candles and the strategy's own parameters, the numbers a strategy looked at.

Display only: nothing here feeds back into a signal, an order or a saved record. The strategy's own signals() decides whether a signal is
on; this module only puts the readings behind it into words. There is no model probability anywhere in this project, so "confidence" is a
documented grade (see grade()), not a chance of winning.
"""
from __future__ import annotations

import math

import numpy as np
import pandas as pd

from ..data_loader import MarketData
from ..indicators import realized_vol, rsi, sma

GRADE_RULE = ("High: signal strength 60+ and a profitable backtest with at least 30 trades. Low: the backtest lost money, or signal strength is "
              "under 25. Medium: everything else. It is a rule of thumb, not a probability of winning.")
STRENGTH_RULE = "0 = the reading is at the point where the signal switches off, 100 = at or beyond a full-strength entry reading."


def num(v, nd: int = 6):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return round(v, nd) if math.isfinite(v) else None


def _pct(v) -> str:
    return "n/a" if num(v) is None else f"{100 * v:+.2f}%"


def _px(v) -> str:
    v = num(v)
    return "n/a" if v is None else f"{v:,.2f}" if abs(v) >= 100 else f"{v:,.5g}"


def _score(v):
    v = num(v)
    return None if v is None else int(round(100 * min(1.0, max(0.0, v))))


def check(label, value, rule, ok) -> dict:
    return dict(label=label, value=value, rule=rule, ok=None if ok is None else bool(ok))


# ------------------------------------------------------------------ what each strategy does, in words
def docs(st) -> dict:
    g = lambda k, d=None: getattr(st, k, d)      # noqa: E731
    table = {
        1: lambda: ("Rising markets tend to keep rising, so it rides an established uptrend.",
                    f"Every day it compares the price with its {g('fast')}-day and {g('slow')}-day averages.",
                    f"Price above the {g('fast')}-day average, and the {g('fast')}-day above the {g('slow')}-day.", "Either condition stops being true."),
        2: lambda: ("After an unusually sharp drop, price often bounces back to its average.",
                    f"Every day it checks the {g('bb_n')}-day Bollinger band and the {g('rsi_n')}-day RSI.",
                    f"Price below the lower band and RSI under {g('rsi_max'):g}.", f"Price climbs back above the {g('bb_n')}-day average."),
        3: lambda: ("It always wants to own BTC, but holds less when the market is wild. It does not predict direction.",
                    f"Every day it measures {g('window')}-day volatility and sizes the trade as {g('target_vol'):.0%} / volatility.",
                    "No entry condition: it is always long. Only the size changes.", "No signal exit. Trades end by stop-loss or the 24h limit."),
        4: lambda: ("Collect the funding paid by leveraged buyers while being hedged on price.",
                    f"Every day it averages the funding rate over {g('avg_days')} days.",
                    f"Average daily funding above {g('enter'):.2%}.", f"Average daily funding below {g('leave'):.2%}."),
        6: lambda: ("Own whichever of BTC and ETH is stronger, but only if it is going up.",
                    "Every 4 hours it compares their 30-day returns.", "The stronger coin, if its own 30-day return is above zero.",
                    "The other coin takes the lead, or the return drops below zero."),
        7: lambda: ("Buy BTC when it is cheap compared with what holders paid for it on average (MVRV).",
                    "Every day it reads yesterday's MVRV: market value divided by the total cost of all coins.",
                    f"MVRV falls below {g('buy_below'):g}. The signal then stays on.", f"MVRV rises above {g('sell_above'):g}."),
        8: lambda: ("Buy when the crowd is scared, sell when it is comfortable again.",
                    "Every day it reads the Fear & Greed index (0 = extreme fear, 100 = extreme greed).",
                    f"Index at {g('buy'):g} or lower. The signal then stays on.", f"Index at {g('sell'):g} or higher."),
        9: lambda: ("Coins that led last week often keep leading for a while.",
                    f"Once a day it ranks {len(st.bases)} coins by 7-day return and splits its money equally between the best {g('top_n')}.",
                    f"The coin ranks in the top {g('top_n')}.", f"The coin drops out of the top {g('top_n')} at a daily ranking."),
        10: lambda: ("BTC and ETH usually move together. When the gap is stretched, bet on it closing.",
                     f"Every day it measures how unusual the ETH/BTC gap is over {g('window')} days (z-score).",
                     f"Gap more than {g('enter_z'):g} standard deviations from normal.", f"Gap back within {g('exit_z'):g}, or beyond {g('stop_z'):g} (stop)."),
    }
    f = table.get(st.id)
    idea, how, entry, exit_ = f() if f else ((st.__doc__ or "").strip(), "", "", "")
    short = SHORT_DOCS.get(st.id) if getattr(st, "shorts", False) else None
    if short:                                                # the owner switched short selling on for this strategy: the mirror image of its rule
        s_in, s_out = short(g)
        idea += " Short selling is switched on: it also bets on a fall, with the mirror image of its rule."
        entry, exit_ = f"To buy: {entry} To sell short: {s_in}", f"A long trade: {exit_} A short trade: {s_out}"
    return dict(idea=idea, how=how, entry=entry, exit=exit_)


# the short side in words, for the strategies that have one (src/strategies/variants.py): strategy number -> (entry, exit)
SHORT_DOCS = {
    1: lambda g: (f"Price below the {g('fast')}-day average, and the {g('fast')}-day below the {g('slow')}-day.", "Either condition stops being true."),
    2: lambda g: (f"Price above the upper band and RSI over {100 - g('rsi_max'):g}.", f"Price falls back below the {g('bb_n')}-day average."),
    6: lambda g: ("Neither coin has a 30-day return above zero: the weaker one is sold short.", "A coin's return turns positive, or the other coin becomes the weaker."),
    7: lambda g: (f"MVRV rises above {g('sell_above'):g}. The signal then stays on.", f"MVRV falls below {g('buy_below'):g}."),
    8: lambda g: (f"Index at {100 - g('buy'):g} or higher. The signal then stays on.", f"Index at {100 - g('sell'):g} or lower."),
}


# ------------------------------------------------------------------ the readings, per strategy: (checks, summary, strength 0-100 or None)
def _trend(st, d, coin):
    px = d.panel(st.timeframe, st.bases)[coin]
    f, s, p = sma(px, st.fast).iloc[-1], sma(px, st.slow).iloc[-1], px.iloc[-1]
    a, b = p / f - 1, f / s - 1
    return ([check(f"Price vs {st.fast}-day average", f"{_px(p)} vs {_px(f)} ({_pct(a)})", "above", p > f),
             check(f"{st.fast}-day vs {st.slow}-day average", f"{_px(f)} vs {_px(s)} ({_pct(b)})", "above", f > s)],
            f"{coin} is {_pct(a)} from its {st.fast}-day average, and that average is {_pct(b)} from the {st.slow}-day.", _score(min(a, b) / 0.05))


def _reversion(st, d, coin):
    px = d.panel(st.timeframe, st.bases)[coin]
    mid, sd, r, p = sma(px, st.bb_n).iloc[-1], px.rolling(st.bb_n).std().iloc[-1], rsi(px, st.rsi_n).iloc[-1], px.iloc[-1]
    low = mid - st.bb_k * sd
    return ([check("Price vs lower band", f"{_px(p)} vs {_px(low)}", "below (to enter)", p < low),
             check(f"RSI ({st.rsi_n})", f"{r:.1f}", f"under {st.rsi_max:g} (to enter)", r < st.rsi_max),
             check(f"Price vs {st.bb_n}-day average", f"{_px(p)} vs {_px(mid)}", "not above (above = exit)", p <= mid)],
            f"{coin} trades at {_px(p)}; the lower band is {_px(low)}, the average {_px(mid)}, RSI {r:.1f}.", _score((mid - p) / (st.bb_k * sd)))


def _vol(st, d, coin):
    px = d.panel(st.timeframe, st.bases)[coin]
    v = realized_vol(px, st.window, 365).iloc[-1]
    w = min(st.target_vol / v, st.max_weight)
    return ([check(f"{st.window}-day volatility", f"{v:.1%} a year", f"target {st.target_vol:.0%}", None),
             check("Position size", f"{w:.0%} of this strategy's capital", "target / volatility, 100% at most", None)],
            f"Volatility is {v:.1%} a year against a {st.target_vol:.0%} target, so it holds {w:.0%} of its capital in {coin}. This is a sizing rule, not a prediction.", None)


def _carry(st, d, coin):
    a = st._daily_funding(d)[coin].rolling(st.avg_days).mean().iloc[-1]
    return ([check(f"{st.avg_days}-day average funding", f"{a:.4%} a day", f"above {st.enter:.2%} (exit below {st.leave:.2%})", a > st.enter)],
            f"{coin} funding averages {a:.4%} a day.", _score((a - st.leave) / (st.enter - st.leave)))


def _dual(st, d, coin):
    mom = d.panel(st.timeframe, st.bases).pct_change(st.lookback).iloc[-1]
    other = next(b for b in st.bases if b != coin)
    return ([check(f"{coin} 30-day return", _pct(mom[coin]), "above zero", mom[coin] > 0),
             check(f"{coin} vs {other}", f"{_pct(mom[coin])} vs {_pct(mom[other])}", "the stronger one", mom[coin] >= mom[other])],
            f"Over 30 days {coin} returned {_pct(mom[coin])} and {other} {_pct(mom[other])}.", _score(min(mom[coin], mom[coin] - mom[other]) / 0.05))


def _mvrv(st, d, coin):
    idx = d.panel(st.timeframe, st.bases).index
    m = d.mvrv.reindex(idx).ffill().shift(1).iloc[-1]
    return ([check("MVRV", f"{m:.3f}", f"below {st.buy_below:g} switches it on", m < st.buy_below),
             check("Exit level", f"{m:.3f}", f"not above {st.sell_above:g} (above = exit)", m <= st.sell_above)],
            f"MVRV is {m:.3f}. It buys below {st.buy_below:g} and holds until {st.sell_above:g}.", _score((st.sell_above - m) / (st.sell_above - st.buy_below)))


def _fear(st, d, coin):
    idx = d.panel(st.timeframe, st.bases).index
    f = d.fng.reindex(idx).ffill().iloc[-1]
    return ([check("Fear & Greed index", f"{f:.0f}", f"{st.buy:g} or lower switches it on", f <= st.buy),
             check("Exit level", f"{f:.0f}", f"under {st.sell:g} (at or above = exit)", f < st.sell)],
            f"The index is {f:.0f} of 100. It buys at {st.buy:g} or lower and holds until {st.sell:g}.", _score((st.sell - f) / (st.sell - st.buy)))


def _top(st, d, coin):
    ret = d.panel(st.timeframe, st.bases).pct_change(st.lookback)
    ret = ret[ret.index.hour == 0].iloc[-1]                          # the daily ranking the strategy is acting on
    order = ret.sort_values(ascending=False)
    rank, cut = int(ret.rank(ascending=False)[coin]), order.iloc[st.top_n]
    board = ", ".join(f"{c} {_pct(v)}" for c, v in order.iloc[:st.top_n].items())
    return ([check("Rank by 7-day return", f"{rank} of {len(ret)}", f"top {st.top_n}", rank <= st.top_n),
             check(f"{coin} 7-day return", _pct(ret[coin]), f"first coin left out: {order.index[st.top_n]} {_pct(cut)}", ret[coin] > cut)],
            f"{coin} ranked {rank} of {len(ret)} with a 7-day return of {_pct(ret[coin])}. Leaders: {board}.", _score((ret[coin] - cut) / 0.05))


def _pairs(st, d, coin):
    lp = np.log(d.panel(st.timeframe, st.bases))
    x, y = lp["BTC"], lp["ETH"]
    res = y - x.rolling(st.window).cov(y) / x.rolling(st.window).var() * x
    z = ((res - res.rolling(st.window).mean()) / res.rolling(st.window).std()).iloc[-1]
    return ([check("ETH/BTC gap (z-score)", f"{z:+.2f}", f"beyond +/-{st.enter_z:g} switches it on", abs(z) > st.enter_z),
             check("Safety stop", f"{abs(z):.2f}", f"under {st.stop_z:g}", abs(z) <= st.stop_z)],
            f"ETH is {'expensive' if z > 0 else 'cheap'} against BTC by {abs(z):.2f} standard deviations.", _score((abs(z) - st.exit_z) / (st.enter_z - st.exit_z)))


READERS = {1: _trend, 2: _reversion, 3: _vol, 4: _carry, 6: _dual, 7: _mvrv, 8: _fear, 9: _top, 10: _pairs}


# ------------------------------------------------------------------ the same readings for the SHORT side (only with short selling switched on)
def _trend_short(st, d, coin):
    px = d.panel(st.timeframe, st.bases)[coin]
    f, s, p = sma(px, st.fast).iloc[-1], sma(px, st.slow).iloc[-1], px.iloc[-1]
    a, b = p / f - 1, f / s - 1
    return ([check(f"Price vs {st.fast}-day average", f"{_px(p)} vs {_px(f)} ({_pct(a)})", "below (to sell short)", p < f),
             check(f"{st.fast}-day vs {st.slow}-day average", f"{_px(f)} vs {_px(s)} ({_pct(b)})", "below (to sell short)", f < s)],
            f"{coin} is {_pct(a)} from its {st.fast}-day average, and that average is {_pct(b)} from the {st.slow}-day.", _score(min(-a, -b) / 0.05))


def _reversion_short(st, d, coin):
    px = d.panel(st.timeframe, st.bases)[coin]
    mid, sd, r, p = sma(px, st.bb_n).iloc[-1], px.rolling(st.bb_n).std().iloc[-1], rsi(px, st.rsi_n).iloc[-1], px.iloc[-1]
    high = mid + st.bb_k * sd
    return ([check("Price vs upper band", f"{_px(p)} vs {_px(high)}", "above (to sell short)", p > high),
             check(f"RSI ({st.rsi_n})", f"{r:.1f}", f"over {100 - st.rsi_max:g} (to sell short)", r > 100 - st.rsi_max),
             check(f"Price vs {st.bb_n}-day average", f"{_px(p)} vs {_px(mid)}", "not below (below = a short trade ends)", p >= mid)],
            f"{coin} trades at {_px(p)}; the upper band is {_px(high)}, the average {_px(mid)}, RSI {r:.1f}.", _score((p - mid) / (st.bb_k * sd)))


def _dual_short(st, d, coin):
    mom = d.panel(st.timeframe, st.bases).pct_change(st.lookback).iloc[-1]
    other = next(b for b in st.bases if b != coin)
    return ([check(f"{coin} and {other} 30-day return", f"{_pct(mom[coin])} and {_pct(mom[other])}", "neither above zero (to sell short)", mom.max() <= 0),
             check(f"{coin} vs {other}", f"{_pct(mom[coin])} vs {_pct(mom[other])}", "the weaker one (to sell short)", mom[coin] <= mom[other] and mom[coin] < 0)],
            f"Over 30 days {coin} returned {_pct(mom[coin])} and {other} {_pct(mom[other])}.", _score(min(-mom[other], mom[other] - mom[coin]) / 0.05))


def _mvrv_short(st, d, coin):
    idx = d.panel(st.timeframe, st.bases).index
    m = d.mvrv.reindex(idx).ffill().shift(1).iloc[-1]
    return ([check("MVRV", f"{m:.3f}", f"above {st.sell_above:g} switches the short side on", m > st.sell_above),
             check("Exit level of a short trade", f"{m:.3f}", f"not below {st.buy_below:g} (below = exit)", m >= st.buy_below)],
            f"MVRV is {m:.3f}. It sells short above {st.sell_above:g} and holds until {st.buy_below:g}.", _score((m - st.buy_below) / (st.sell_above - st.buy_below)))


def _fear_short(st, d, coin):
    idx = d.panel(st.timeframe, st.bases).index
    f = d.fng.reindex(idx).ffill().iloc[-1]
    on, off = 100 - st.buy, 100 - st.sell
    return ([check("Fear & Greed index", f"{f:.0f}", f"{on:g} or higher switches the short side on", f >= on),
             check("Exit level of a short trade", f"{f:.0f}", f"over {off:g} (at or below = exit)", f > off)],
            f"The index is {f:.0f} of 100. It sells short at {on:g} or higher and holds until {off:g}.", _score((f - off) / (on - off)))


SHORT_READERS = {1: _trend_short, 2: _reversion_short, 6: _dual_short, 7: _mvrv_short, 8: _fear_short}


def read(st, data: MarketData, coin: str, when=None) -> dict:
    """The strategy's readings for one coin as of the candle opening at `when` (None = newest). Never raises: problems go into `error`."""
    try:
        d = data if when is None else data.truncate(pd.Timestamp(when))
        w = st.signals(d).fillna(0.0)[coin]
        side = np.sign(w.where(w.abs() > 1e-9, 0.0))
        cur = float(side.iloc[-1])
        other = side.index[side != cur]
        since = side.index[side.index.get_loc(other[-1]) + 1] if len(other) else None
        checks, summary, strength = READERS[st.id](st, d, coin)
        short = SHORT_READERS.get(st.id) if getattr(st, "shorts", False) else None
        if short and cur < 0:                                # a short trade is on: its own conditions and its own strength
            checks, summary, strength = short(st, d, coin)
        elif short and cur == 0:                             # nothing on: show what would switch either side on
            checks = checks + short(st, d, coin)[0]
        return dict(on=cur != 0, side="long" if cur > 0 else "short" if cur < 0 else "flat", weight=num(w.iloc[-1], 4), checks=checks, summary=summary,
                    strength=strength if cur != 0 else None, candle=w.index[-1].isoformat(),
                    since=None if since is None or cur == 0 or st.id == 3 else since.isoformat(), error="")
    except Exception as e:  # noqa: BLE001   (a missing reading is shown as missing; it never stops the loop)
        return dict(on=None, side=None, weight=None, checks=[], summary="", strength=None, candle=None, since=None,
                    error=f"Readings not available: {type(e).__name__}: {e}"[:160])


def grade(strength, bt: dict | None) -> dict:
    """High / Medium / Low, by GRADE_RULE, with the facts it used."""
    n, ret = (bt or {}).get("trades") or 0, (bt or {}).get("return_pct")
    facts = ["Signal strength does not apply (sizing rule, always long)" if strength is None else f"Signal strength {strength} of 100",
             "No backtest trades" if not n or ret is None else f"Backtest: {n} trades, {bt['win_rate']:g}% won, {ret:+.2f}% per trade on average"]
    if (n and ret is not None and ret <= 0) or (strength is not None and strength < 25):
        level = "Low"
    elif strength is not None and strength >= 60 and n >= 30 and ret is not None and ret > 0:
        level = "High"
    else:
        level = "Medium"
    return dict(level=level, facts=facts)


def exit_text(reason: str, hold: float | None, closed_by: str = "", max_hold: float | None = 24.0) -> str:
    offline = "recovery" in (closed_by or "")
    t = {"sl": "Price reached the stop-loss.",
         "tp": "Price reached the take-profit, so the bot took the profit.",
         "signal": "The strategy's signal switched off, so it closed.",
         "protection_failed": "The stop-loss could not be placed, so the bot closed at once instead of holding an unprotected trade.",
         "unexplained": "It was gone from Binance and none of our orders explains (all of) it, so only the proven part is counted.",
         "ai": "The AI advisor decided to exit and Python's checks allowed it.",
         "manual": "A person closed it with the close-all command.",
         "hold_end": "It had been allowed to stay past the normal holding limit and that extension ended.",
         "time": f"The {max_hold:g}-hour holding limit closed it." if max_hold else "The holding limit closed it."}.get(reason, f"Closed: {reason or 'reason not recorded'}.")
    if offline:
        t += " Binance filled this while the bot was not watching. The close time and holding time are when the bot found it, so the real exit was earlier."
    elif reason == "time" and max_hold and hold and hold > max_hold + 0.5:
        t += f" It closed late, after {hold:.0f} hours, at the bot's first check past the limit. The bot was most likely not running."
    return t
