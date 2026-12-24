"""Central settings. Change numbers here, not inside the strategies."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = Path(os.environ.get("STRAT_DATA_DIR", ROOT / "data"))
RESULTS_DIR = Path(os.environ.get("STRAT_RESULTS_DIR", ROOT / "results"))

# Coins used by the strategies (USDT perpetuals). BTC and ETH are used by most.
UNIVERSE = ["BTC", "ETH", "BNB", "XRP", "SOL", "ADA", "DOGE", "LINK", "LTC", "AVAX"]

DATA_SOURCE = "binance"  # exchange for historical candles and funding (public endpoints, no API key)
BACKTEST_DAYS = 180      # the backtest covers the previous 6 months

TIMEFRAMES = {"1d": 24.0, "4h": 4.0, "1h": 1.0}  # name -> hours per candle
EXEC_TIMEFRAME = "1h"  # every strategy is executed on 1h candles; signals keep their own timeframe


def ccxt_symbol(base: str) -> str:
    return f"{base}/USDT:USDT"


def ccxt_spot_symbol(base: str) -> str:
    return f"{base}/USDT"


@dataclass
class ExecConfig:
    """How trades are executed in the backtest (and later in demo trading)."""

    initial_capital: float = 1000.0
    leverage: float = 1.0
    # Costs, per side (entry and exit each pay them). Binance regular-tier taker fees:
    fee_rate: float = 0.0005       # 0.05% Binance USD-M perpetual futures taker fee
    spot_fee_rate: float = 0.001   # 0.10% Binance spot taker fee (only the funding-carry spot leg trades spot)
    slippage: float = 0.0002       # 0.02% per side, against us. SIMULATION ASSUMPTION, not measured from the order book.
    # Stop-loss / take-profit, as multiples of ATR (ATR of the strategy's own candles).
    sl_mode: str = "atr"           # "atr" or "pct"
    sl_atr: float = 1.5
    tp_atr: float = 3.0
    sl_pct: float = 0.02
    tp_pct: float = 0.04
    atr_period: int = 14
    # The manager's holding rule, applied to every strategy (hours, measured from the fill):
    #   * a signal exit is only allowed once `min_hold_hours` have passed (and only if the exit signal
    #     still exists at that moment); SL and TP are active immediately;
    #   * whatever is still open `max_hold_hours` after the fill is force-closed.
    # None switches a limit off (used only for the unrestricted research baseline).
    min_hold_hours: float | None = 4.0
    max_hold_hours: float | None = 24.0
    # After a forced exit, may the same signal open a new trade on the next candle?
    reenter_after_time: bool = True
    reenter_after_sl_tp: bool = True
    max_gross: float = 1.0         # total exposure cap, as a multiple of equity (before leverage)

    def __post_init__(self) -> None:
        if self.min_hold_hours is not None and self.max_hold_hours is not None \
                and self.min_hold_hours > self.max_hold_hours:
            raise ValueError("min_hold_hours must not exceed max_hold_hours")

    def unrestricted(self) -> "ExecConfig":
        """Same costs and stops, no holding limits. Research baseline only, never the real strategy."""
        from dataclasses import replace

        return replace(self, min_hold_hours=None, max_hold_hours=None)
