"""Prices of the place where V2's trades really happen: the Binance DEMO exchange.

Two price sources exist and must never be mixed in a trade calculation:
  * production market data (feed.py): strategy signals, ATR, the paper book, charts;
  * demo prices (this file): sizing, stop checks and profit of demo trades.
Both are labelled, and the executor refuses prices labelled "production". Stops trigger on the demo MARK price, so mark prices
and mark-price candles are used here. Public demo-host requests only; nothing here can send an order.
"""
from __future__ import annotations

import logging

import pandas as pd

from .settings import redact

log = logging.getLogger("live.venue")
PRODUCTION, DEMO = "production", "demo"
STALE_SECONDS = 120                # same limit as the production feed
CANDLES = 150                      # hours of 1h mark-price candles kept per coin
HOUR = pd.Timedelta(hours=1)


class WrongVenue(RuntimeError):
    """Production prices were about to be used for a demo trade."""


class VenuePrices(dict):
    """coin -> price, plus where the prices come from. A copy keeps the label."""

    def __init__(self, venue: str, *a, **kw):
        super().__init__(*a, **kw)
        self.venue = venue

    def copy(self) -> "VenuePrices":
        return VenuePrices(self.venue, self)


def refuse_production(prices) -> None:
    if getattr(prices, "venue", None) == PRODUCTION:
        raise WrongVenue("production prices must not be used for a demo trade")


class DemoMarket:
    """Demo mark prices (every cycle) and closed 1h mark-price candles (once per hour, only for coins with an open trade)."""

    def __init__(self, client, coins, clock=None):
        self.client, self.coins = client, list(coins)            # client: a DemoClient (demo hosts only)
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.prices = VenuePrices(DEMO)
        self.prices_at: pd.Timestamp | None = None
        self.candles: dict[str, pd.DataFrame] = {}
        self._loaded: dict[str, pd.Timestamp] = {}
        self.error = ""

    def refresh(self, open_coins=()) -> None:
        """Never raises. On a failure the old values stay and prices_fresh() turns False after a while."""
        now, err = self.clock(), ""
        try:
            rows = {r["symbol"]: float(r["markPrice"]) for r in self.client.public("futures", "/fapi/v1/premiumIndex")}
            got = {c: rows[f"{c}USDT"] for c in self.coins if rows.get(f"{c}USDT", 0) > 0}
            if not got:
                raise LookupError("no demo prices returned")
            self.prices, self.prices_at = VenuePrices(DEMO, got), now
        except Exception as e:  # noqa: BLE001
            err = redact(f"demo prices: {type(e).__name__}: {e}")[:200]
        hour = now.floor("1h")
        for c in open_coins:
            if self._loaded.get(c) == hour:
                continue
            try:
                df = self._candles(c, hour)
                self.candles[c] = df
                if len(df) and df.index[-1] + HOUR == hour:       # otherwise the newest candle is not published yet: ask again next cycle
                    self._loaded[c] = hour
            except Exception as e:  # noqa: BLE001
                err = err or redact(f"demo candles {c}: {type(e).__name__}: {e}")[:200]
        if err and err != self.error:
            log.warning(err)
        self.error = err

    def _candles(self, coin: str, hour: pd.Timestamp) -> pd.DataFrame:
        rows = self.client.public("futures", "/fapi/v1/markPriceKlines", {"symbol": f"{coin}USDT", "interval": "1h", "limit": CANDLES})
        df = pd.DataFrame([[float(x) for x in r[1:5]] for r in rows], columns=["open", "high", "low", "close"],
                          index=pd.to_datetime([r[0] for r in rows], unit="ms", utc=True))
        return df[df.index < hour]                                # the candle still forming is dropped

    def prices_fresh(self) -> bool:
        return self.prices_at is not None and (self.clock() - self.prices_at).total_seconds() <= STALE_SECONDS
