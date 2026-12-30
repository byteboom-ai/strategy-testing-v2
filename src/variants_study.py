"""OFFLINE study: what would the same strategies have earned if they could also go SHORT, and if they traded all seven armed coins?
Research only. Nothing in here is used by the bot, by src/strategies or by scripts/run_backtest.py, and it changes no rule and no setting.

Today eight of the nine strategies only ever buy (Pairs trading is the one that also sells short), and seven of them look at BTC or
BTC and ETH only. The owner asked for both directions and for every coin. Each variant below is the SAME rule as the strategy it
comes from, with the least that had to be added:

  T    today: the strategy exactly as the bot runs it
  S    the same coins, long AND short (the mirror image of the buy rule is the sell rule)
  C    long only, on the seven armed coins (BTC, ETH, XRP, SOL, ADA, DOGE, LINK): the rule is applied to each coin by itself and the
       strategy's money is split equally between them
  CS   seven coins, long and short

Not every strategy has every variant: MVRV is on-chain data of BTC alone (no C), volatility targeting has no direction (no S), and
Pairs trading is already a two-sided trade on one pair (T only). The mirror rules are spelled out in src/strategies/variants.py.
"""
from __future__ import annotations

from .config import EXEC_TIMEFRAME, TIMEFRAMES, ExecConfig
from .engine import run_engine
from .metrics import summarize
from .strategies import (DualMomentum, FearAndGreed, MeanReversion, OnChainMVRV, PairsTrading, Top3Momentum, TrendFollowing,
                         VolatilityTargeting)
from .strategies.variants import Dual, Fear, Mvrv, Reversion, Top3, Trend, VolTarget

ARMED = ("BTC", "ETH", "XRP", "SOL", "ADA", "DOGE", "LINK")       # the coins the demo account is armed for
VARIANTS = {"T": "Today", "S": "Long and short", "C": "Seven coins", "CS": "Seven coins, long and short"}


def lineup() -> dict:
    """strategy id -> {variant: strategy object}. T is always the bot's own class, untouched."""
    return {
        1: dict(T=TrendFollowing(), S=Trend(shorts=True), C=Trend(ARMED), CS=Trend(ARMED, True)),
        2: dict(T=MeanReversion(), S=Reversion(shorts=True), C=Reversion(ARMED), CS=Reversion(ARMED, True)),
        3: dict(T=VolatilityTargeting(), C=VolTarget(ARMED)),
        6: dict(T=DualMomentum(), S=Dual(shorts=True), C=Dual(ARMED), CS=Dual(ARMED, True)),
        7: dict(T=OnChainMVRV(), S=Mvrv(shorts=True)),
        8: dict(T=FearAndGreed(), S=Fear(shorts=True), C=Fear(ARMED), CS=Fear(ARMED, True)),
        9: dict(T=Top3Momentum(), S=Top3(shorts=True), C=Top3(ARMED), CS=Top3(ARMED, True)),
        10: dict(T=PairsTrading()),
    }


def config_for(time_limit: bool, base: ExecConfig | None = None) -> ExecConfig:
    """No take-profit (the bot has none). time_limit False = no 24-hour close, the setting the owner chose for the demo account."""
    from dataclasses import replace

    cfg = replace(base or ExecConfig(), tp_atr=0.0, tp_pct=0.0)
    return cfg if time_limit else replace(cfg, max_hold_hours=None)


def run_one(st, d, cfg: ExecConfig, start):
    st.check_data(d)
    targets = st.signals(d).fillna(0.0)
    bases = list(targets.columns)
    candles = {b: d.candles[st.timeframe][b] for b in bases}
    return run_engine(candles, targets, cfg, st.bar_hours, d.funding, start, st.name, exec_candles=st.exec_candles(d, bases),
                      exec_hours=TIMEFRAMES[EXEC_TIMEFRAME])


def figures(res, capital: float) -> dict:
    s, t = summarize(res), res.trades
    side = lambda name: float(t.loc[t["direction"] == name, "net_pnl"].sum()) if len(t) else 0.0      # noqa: E731
    done = t[~t["incomplete"].astype(bool)] if len(t) else t
    return dict(net=s["final"] - capital, fees=s["fees"], trades=s["trades"], win_rate=s["win_rate"], max_dd_pct=s["max_dd_pct"], avg_hold_h=s["avg_hold_h"],
                net_long=side("long"), net_short=side("short"), shorts=int((done["direction"] == "short").sum()) if len(done) else 0,
                largest_trade=float(t["notional"].max()) if len(t) else 0.0, smallest_trade=float(t["notional"].min()) if len(t) else 0.0)


def run_study(d, start, capital: float = 1000.0, time_limit: bool = False) -> dict:
    """{strategy id: {variant: figures}} for one holding rule."""
    cfg = config_for(time_limit, ExecConfig(initial_capital=capital))
    return {sid: {v: figures(run_one(st, d, cfg, start), capital) for v, st in vs.items()} for sid, vs in lineup().items()}
