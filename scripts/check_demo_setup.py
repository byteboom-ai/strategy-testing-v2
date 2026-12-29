"""Step 1 of demo execution: READ-ONLY setup checks on the Binance DEMO futures account.

Reads (GET only): position mode, multi-assets mode, leverage / margin type, fee rates, symbol trading rules, open orders,
open conditional (stop-loss) orders, positions, balances. Changes nothing, places nothing. Needs V2_BINANCE_TRADING_MODE=demo.
"""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.config import UNIVERSE  # noqa: E402
from src.live.demo import DemoClient, DemoError  # noqa: E402
from src.live.settings import LiveSettings, setup_logging  # noqa: E402


def attempt(label, fn):
    try:
        return fn()
    except DemoError as e:
        print(f"  [{label}] NOT AVAILABLE: {e.kind}: {e.message}")
    except Exception as e:  # noqa: BLE001
        print(f"  [{label}] NOT AVAILABLE: {type(e).__name__}")
    return None


def main() -> None:
    setup_logging(logging.WARNING)
    c = DemoClient(LiveSettings.from_env())
    print("Binance DEMO futures setup (read-only)")
    d = attempt("position mode", lambda: c._signed("futures", "/fapi/v1/positionSide/dual"))
    if d is not None:
        print(f"  position mode: {'HEDGE (dual-side)' if d.get('dualSidePosition') else 'ONE-WAY'}")
    m = attempt("multi-assets", lambda: c._signed("futures", "/fapi/v1/multiAssetsMargin"))
    if m is not None:
        print(f"  multi-assets margin mode: {'ON' if m.get('multiAssetsMargin') else 'off (single-asset)'}")

    syms = [f"{b}USDT" for b in UNIVERSE]
    cfg = attempt("symbol config", lambda: c._signed("futures", "/fapi/v1/symbolConfig"))
    if cfg is not None:
        rows = {r["symbol"]: r for r in cfg if r.get("symbol") in syms}
        print("  leverage / margin type:")
        for s in syms:
            r = rows.get(s)
            print(f"    {s:9s}", f"{r.get('leverage')}x  {r.get('marginType')}" if r else "not listed")

    info = attempt("exchange info", lambda: c.public("futures", "/fapi/v1/exchangeInfo"))
    if info is not None:
        by = {x["symbol"]: x for x in info.get("symbols", [])}
        print("  trading rules (demo exchange):")
        print("    symbol     status    type        tick       step     minQty  minNotional")
        for s in syms:
            x = by.get(s)
            if not x:
                print(f"    {s:9s}  NOT LISTED")
                continue
            f = {fl["filterType"]: fl for fl in x["filters"]}
            print(f"    {s:9s}  {x['status']:8s}  {x['contractType']:10s}  {f['PRICE_FILTER']['tickSize']:9s}  "
                  f"{f['LOT_SIZE']['stepSize']:8s} {f['LOT_SIZE']['minQty']:7s}  {f.get('MIN_NOTIONAL', {}).get('notional', '?')}")
        print("  order types offered for BTCUSDT:", ", ".join(by.get("BTCUSDT", {}).get("orderTypes", [])) or "?")

    fee = attempt("commission", lambda: c._signed("futures", "/fapi/v1/commissionRate", {"symbol": "BTCUSDT"}))
    if fee is not None:
        print(f"  fee rates BTCUSDT: taker {float(fee['takerCommissionRate']) * 100:.4f}%  maker {float(fee['makerCommissionRate']) * 100:.4f}%")

    oo = attempt("open orders", lambda: c._signed("futures", "/fapi/v1/openOrders"))
    if oo is not None:
        print(f"  open regular orders: {len(oo)}")
    ao = attempt("algo orders", lambda: c._signed("futures", "/fapi/v1/openAlgoOrders"))
    if ao is not None:
        print(f"  conditional (algo, stop-loss) order service: available; open conditional orders: {len(ao)}")

    pr = attempt("positions", lambda: c._signed("futures", "/fapi/v3/positionRisk"))
    if pr is not None:
        open_pos = [p for p in pr if float(p.get("positionAmt", 0)) != 0]
        print(f"  open futures positions: {len(open_pos)}")
    acct = attempt("account", lambda: c._signed("futures", "/fapi/v2/account"))
    if acct is not None:
        print(f"  futures wallet: {acct.get('totalWalletBalance')}  available: {acct.get('availableBalance')}  "
              f"unrealized P&L: {acct.get('totalUnrealizedProfit')}  canTrade: {acct.get('canTrade')}")
    sp = attempt("spot", lambda: c.spot())
    if sp:
        print("  spot demo:", ", ".join(f"{b['asset']} {b['free']:g}" for b in sp["balances"]) or "empty")


if __name__ == "__main__":
    main()
