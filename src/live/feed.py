"""Live market data from Binance public endpoints (no API key).

Keeps a MarketData object (the same structure the backtest uses) up to date. A timeframe is only downloaded again when a
new candle has closed, so a 20-second poll costs one price request, not 30 candle requests. Candles still forming are
never used (download_candles drops them), so signals only ever see closed candles.
"""
from __future__ import annotations

import logging
import time

import pandas as pd

from .. import data_loader as dl
from ..config import UNIVERSE, ccxt_symbol
from .venue import PRODUCTION, VenuePrices

log = logging.getLogger("live.feed")

STEP = {"1d": pd.Timedelta(days=1), "4h": pd.Timedelta(hours=4), "1h": pd.Timedelta(hours=1)}
HISTORY_DAYS = {"1d": 260, "4h": 120, "1h": 5}      # enough for the 200-day average, 30-day momentum, ...
LIVE_RETRIES = 3                 # live loop: 3 attempts (waits 1s, 2s), then try again at the next poll
FUNDING_DAYS = 30
MVRV_DAYS = 300
STALE_PRICE_SECONDS = 120


def last_boundary(now: pd.Timestamp, tf: str) -> pd.Timestamp:
    """Open time of the candle that has just started at `now` (= close of the previous one)."""
    return now.floor(STEP[tf])


class LiveFeed:
    def __init__(self, bases=UNIVERSE, ex=None, clock=None):
        self.bases = list(bases)
        self.ex = ex
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.data = dl.MarketData(candles={tf: {} for tf in STEP})
        self.version = 0                                   # +1 whenever candle/funding/index data changed
        self.prices: dict[str, float] = VenuePrices(PRODUCTION)      # for signals and the paper book, never for demo trades
        self.prices_at: pd.Timestamp | None = None
        self.loaded: dict[str, pd.Timestamp] = {}          # tf -> boundary the data is current for
        self.errors: dict[str, str] = {}                   # source -> last error text (empty when fine)
        self.last_ok: dict[str, pd.Timestamp] = {}

    # ------------------------------------------------------------------ helpers
    def _ex(self):
        if self.ex is None:
            self.ex = dl._exchange()
        return self.ex

    def _ok(self, key: str, now: pd.Timestamp) -> None:
        self.errors.pop(key, None)
        self.last_ok[key] = now

    def _fail(self, key: str, e: Exception) -> None:
        from .settings import redact

        self.errors[key] = redact(f"{type(e).__name__}: {e}")[:200]
        log.warning("feed %s failed: %s", key, self.errors[key])

    # ------------------------------------------------------------------ refresh
    def refresh(self) -> None:
        """Update whatever is due. Never raises: failures are recorded and the previous data stays in use."""
        now = self.clock()
        self._refresh_prices(now)
        changed, network_down = False, False
        for tf in ("1d", "4h", "1h"):
            b = last_boundary(now, tf)
            if self.loaded.get(tf) == b:
                continue
            try:
                got = {c: dl.download_candles(c, tf, HISTORY_DAYS[tf], self._ex(), retries=LIVE_RETRIES) for c in self.bases}
                if all(len(df) and df.index[-1] + STEP[tf] == b for df in got.values()):
                    self.data.candles[tf] = got
                    self.loaded[tf] = b
                    changed = True
                    self._ok(f"candles {tf}", now)
                else:        # the newest candle is not published yet: keep what we had, try again next poll
                    late = [c for c, df in got.items() if not len(df) or df.index[-1] + STEP[tf] != b]
                    raise LookupError(f"newest {tf} candle not available yet for {late}")
            except LookupError as e:
                self._fail(f"candles {tf}", e)
            except Exception as e:  # noqa: BLE001
                self._fail(f"candles {tf}", e)
                network_down = True
                break                                   # do not hammer the other timeframes during an outage
        if not network_down:
            changed |= self._refresh_slow(now)
        if changed:
            self.version += 1

    def _refresh_prices(self, now: pd.Timestamp) -> None:
        try:
            ex = self._ex()
            syms = [ccxt_symbol(b) for b in self.bases]
            tk = dl.with_retry(ex.fetch_tickers, syms, retries=LIVE_RETRIES)
            px = {b: float(tk[ccxt_symbol(b)]["last"]) for b in self.bases if tk.get(ccxt_symbol(b), {}).get("last")}
            if px:
                self.prices.update(px)
                self.prices_at = now
                self._ok("prices", now)
            else:
                raise RuntimeError("no prices returned")
        except Exception as e:  # noqa: BLE001
            self._fail("prices", e)

    def _refresh_slow(self, now: pd.Timestamp) -> bool:
        """Funding, Fear & Greed, MVRV: once per hour (they only change a few times a day)."""
        hour = now.floor("1h")
        changed = False
        for key, fn in (
            ("funding", lambda: {b: dl.download_funding(b, FUNDING_DAYS, self._ex(), retries=LIVE_RETRIES) for b in ("BTC", "ETH")}),
            ("fng", dl.download_fng),
            ("mvrv", lambda: dl.download_mvrv(MVRV_DAYS)),
        ):
            if self.loaded.get(key) == hour:
                continue
            try:
                v = fn()                                   # (a failure here is recorded; the next source is still tried)
                if key == "funding":
                    self.data.funding.update(v)
                else:
                    setattr(self.data, key, v)
                self.loaded[key] = hour
                self._ok(key, now)
                changed = True
            except Exception as e:  # noqa: BLE001
                self._fail(key, e)
        return changed

    # ------------------------------------------------------------------ status
    def price_age_seconds(self) -> float | None:
        return None if self.prices_at is None else (self.clock() - self.prices_at).total_seconds()

    def prices_fresh(self) -> bool:
        a = self.price_age_seconds()
        return a is not None and a <= STALE_PRICE_SECONDS

    def candles_fresh(self, tf: str) -> bool:
        return self.loaded.get(tf) == last_boundary(self.clock(), tf)
