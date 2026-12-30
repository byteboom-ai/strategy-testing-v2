"""Step 1: download all data into data/ from Binance (public endpoints, no API key).

    python scripts/download_data.py            # about 400 days of 1d/4h, 200 days of 1h, funding and spot
    python scripts/download_data.py --days 500 --days-1h 250

The backtest covers the previous 6 months (180 days). The extra history is warm-up for the indicators
(200-day moving average, 7-day funding average, ...).
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src import data_loader as dl  # noqa: E402
from src.config import BACKTEST_DAYS, DATA_DIR, DATA_SOURCE, UNIVERSE  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=BACKTEST_DAYS + 220, help="history for 1d/4h candles and MVRV (test window + warm-up)")
    ap.add_argument("--days-1h", type=int, default=BACKTEST_DAYS + 20, help="history for 1h candles, perp and spot (test window + margin)")
    ap.add_argument("--days-funding", type=int, default=BACKTEST_DAYS + 20, help="funding history (test window + 7-day average + margin)")
    args = ap.parse_args()
    print(f"Source: {DATA_SOURCE} (public API). Saving to {DATA_DIR}")
    ex, ex_spot = dl._exchange(), dl._exchange(spot=True)

    for base in UNIVERSE:
        for tf in ("1d", "4h", "1h"):
            want = args.days_1h if tf == "1h" else args.days
            try:
                df = dl.download_candles(base, tf, want, ex)
                dl.save_candles(df, base, tf)
                print(f"  candles {base} {tf}: {len(df)} rows  {df.index[0].date()} -> {df.index[-1].date()}")
                if (df.index[-1] - df.index[0]).days < want * 0.9:
                    print(f"  !! {base} {tf}: history is shorter than the {want} days asked for")
            except Exception as e:  # noqa: BLE001
                print(f"  !! candles {base} {tf} failed: {e}")

    for base in ("BTC", "ETH"):                      # spot prices for the funding-carry spot leg
        try:
            df = dl.download_candles(base, "1h", args.days_1h, ex_spot, spot=True)
            dl.save_candles(df, base, "1h", spot=True)
            print(f"  spot candles {base} 1h: {len(df)} rows  {df.index[0].date()} -> {df.index[-1].date()}")
            if (df.index[-1] - df.index[0]).days < args.days_1h * 0.9:
                print(f"  !! spot {base} 1h: history is shorter than the {args.days_1h} days asked for")
        except Exception as e:  # noqa: BLE001
            print(f"  !! spot candles {base} 1h failed: {e}")

    for base in UNIVERSE:                            # the engine charges funding on every perpetual trade
        try:
            s = dl.download_funding(base, args.days_funding, ex)
            if len(s) == 0:
                print(f"  !! funding {base}: nothing returned")
                continue
            dl.save_series(s, f"funding_{base}")
            print(f"  funding {base}: {len(s)} settlements  {s.index[0].date()} -> {s.index[-1].date()}")
        except Exception as e:  # noqa: BLE001
            print(f"  !! funding {base} failed: {e}")

    for name, fn in (("fng", dl.download_fng), ("mvrv", lambda: dl.download_mvrv(args.days + 60))):
        try:
            s = fn()
            dl.save_series(s, name)
            print(f"  {name}: {len(s)} days  {s.index[0].date()} -> {s.index[-1].date()}")
        except Exception as e:  # noqa: BLE001
            print(f"  !! {name} failed: {e}")

    dl.write_source_note(f"{DATA_SOURCE}: candles, spot and funding; alternative.me: fng; CoinMetrics community: mvrv")
    print("\nNothing is downloaded for News trading: it was archived (no usable data source). Next: python scripts/validate_data.py")


if __name__ == "__main__":
    main()
