"""READ-ONLY order-size check for the first Demo rollout. Sends nothing, uses no API key, changes nothing.

    python scripts/order_size_check.py [--capital 1111.07 --capital 300 ...]

For every strategy and every coin it can trade: the live signal now, the order size the Book would ask for, and what is left after
Binance's quantity step / minimum-size rules (the same rounding function the executor uses). Public market data only.
"""
import sys
from decimal import Decimal
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import strategies  # noqa: E402
from src.config import ExecConfig  # noqa: E402
from src.live.book import Book  # noqa: E402
from src.live.demo import DemoClient  # noqa: E402
from src.live.execution import SymbolRules  # noqa: E402
from src.live.executor import MARGIN_BUFFER, load_arm  # noqa: E402
from src.live.feed import LiveFeed, STEP  # noqa: E402
from src.live.instance import check_state_dir  # noqa: E402
from src.live.monitor import Monitor  # noqa: E402
from src.live.settings import LiveSettings  # noqa: E402


def nominal_weights(st, d, row: dict) -> dict:
    """Weight per coin when the strategy is ON (the Book multiplies it by the capital). Read from the strategy's own definition."""
    sid = st.id
    if sid == 1:
        return {c: 1 / 2 for c in st.bases}
    if sid in (2, 6, 7, 8):
        return {c: 1.0 for c in st.bases}
    if sid == 9:
        return {c: 1 / 3 for c in st.bases}
    if sid == 3:                                   # volatility targeting: current weight (1.0 at most)
        return {"BTC": row.get("BTC", 0.0) or 1.0}
    if sid == 10:                                  # pairs: ETH long / BTC short (or the reverse), sized by the rolling beta
        lp = np.log(d.panel(st.timeframe, st.bases))
        x, y = lp["BTC"], lp["ETH"]
        beta = float((x.rolling(st.window).cov(y) / x.rolling(st.window).var()).iloc[-1])
        b = min(abs(beta), 3.0)
        return {"ETH": 1 / (1 + b), "BTC": min(abs(beta), 3.0) / (1 + b)}
    return {c: 0.0 for c in st.bases}


def main(argv) -> int:
    caps = [float(argv[i + 1]) for i, a in enumerate(argv) if a == "--capital"] or []
    s = LiveSettings.from_env()
    check_state_dir(s.state_dir)
    arm = load_arm(s.state_dir)
    if not caps:
        caps = [arm.capital_per_strategy if arm else 1111.07, 300.0]
    cl = DemoClient(s)
    rules = SymbolRules.from_exchange_info(cl.public("futures", "/fapi/v1/exchangeInfo"))
    feed = LiveFeed()
    for _ in range(2):
        feed.refresh()
    print("DATA SOURCES:", {k: ("OK" if k not in feed.errors else feed.errors[k]) for k in ("prices", "candles 1d", "candles 4h", "candles 1h", "funding", "fng", "mvrv")})
    cfg = ExecConfig()
    mon = Monitor(s, feed=feed, book=Book(cfg, None, caps[0], False))     # in-memory Book: nothing is written
    mon._compute_raw()
    now = pd.Timestamp.now(tz="UTC")
    d = feed.data
    prices = dict(feed.prices)
    print(f"NOW {now:%Y-%m-%d %H:%M} UTC | margin buffer {MARGIN_BUFFER} | fee {cfg.fee_rate:.2%}/side assumed in backtest | leverage {cfg.leverage}x\n")
    rows = []
    for st in mon.strategies:
        raw = mon._raw.get(st.id, {})
        sig_t = raw.get("time")
        nxt = (now.floor(STEP[st.timeframe]) + STEP[st.timeframe])
        w_now = raw.get("weights", {})
        nom = nominal_weights(st, d, w_now)
        for c in st.bases:
            sym = f"{c}USDT"
            r, px = rules.get(sym), prices.get(c)
            row = dict(sid=st.id, name=st.name, tf=st.timeframe, coin=c, signal_now=w_now.get(c, 0.0), atr=raw.get("atr", {}).get(c),
                       error=raw.get("error", ""), signal_candle=sig_t, next_boundary=nxt, nominal_w=nom.get(c, 0.0), price=px)
            if st.id == 4:
                row.update(note="carry (spot + perpetual): needs a SPOT order path that does not exist -> deferred, never sent")
            if r is not None:
                row.update(step=str(r.step), min_qty=str(r.min_qty), min_notional=str(r.min_notional), tick=str(r.tick))
            rows.append(row)
    df = pd.DataFrame(rows)
    pd.set_option("display.width", 250, "display.max_columns", 40, "display.max_rows", 200)
    sig = df[["sid", "name", "tf", "coin", "signal_now", "atr", "signal_candle", "next_boundary", "error"]].copy()
    sig["signal"] = sig["signal_now"].map(lambda v: "LONG" if v > 1e-9 else "SHORT" if v < -1e-9 else "-")
    print("SIGNALS NOW (latest closed candle) and when each could first open a trade (next candle boundary):")
    print(sig.drop(columns="signal_now").to_string(index=False))
    print()
    for cap in caps:
        out, tot_if_on, tot_now = [], 0.0, 0.0
        for _, x in df.iterrows():
            if x["sid"] == 4:
                continue
            sym, r, px = f"{x['coin']}USDT", rules.get(f"{x['coin']}USDT"), x["price"]
            want = cap * abs(x["nominal_w"])
            qty = r.qty_down(want / px)
            real = float(qty) * px
            ok = qty >= r.min_qty and Decimal(repr(real)) >= r.min_notional
            tot_if_on += real if ok else 0.0
            tot_now += real if (ok and abs(x["signal_now"]) > 1e-9) else 0.0
            sl_pct = None if not x["atr"] or not np.isfinite(x["atr"]) else cfg.sl_atr * x["atr"] / px
            out.append(dict(S=int(x["sid"]), coin=x["coin"], weight=round(abs(x["nominal_w"]), 3), asked_usd=round(want, 2), qty=str(qty),
                            real_usd=round(real, 2), step=x["step"], min_notional=x["min_notional"], size_ok=ok, signal_now=x["signal_now"] != 0,
                            sl_pct=None if sl_pct is None else round(100 * sl_pct, 1), loss_at_sl=None if sl_pct is None else round(real * sl_pct, 2)))
        t = pd.DataFrame(out)
        print(f"=== CAPITAL PER STRATEGY {cap:,.2f} USDT ===")
        print(t.to_string(index=False))
        print(f"largest single order {t['real_usd'].max():,.2f} | all strategies ON at once: {tot_if_on:,.2f} USDT | ON by today's signals: {tot_now:,.2f} USDT "
              f"| smallest order {t['real_usd'].min():,.2f} | any below exchange minimum: {bool((~t['size_ok']).any())}")
        eq = arm.baseline_equity if arm else 10000.0
        print(f"loss if EVERY leg hit its stop-loss: {t['loss_at_sl'].sum():,.2f} USDT = {100 * t['loss_at_sl'].sum() / eq:.1f}% of equity "
              f"(2% daily halt = {0.02 * eq:,.0f}); if only today's ON legs: {t[t['signal_now']]['loss_at_sl'].sum():,.2f}\n")
    # per-coin stacking when several strategies are ON
    stack = df[(df["sid"] != 4)].groupby("coin")["sid"].apply(lambda s: sorted(set(int(v) for v in s))).to_dict()
    print("STRATEGIES THAT CAN TRADE EACH COIN (they share one exchange position per side):", stack)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
