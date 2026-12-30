"""Is a coin ready to be traded by Version 2? READ-ONLY: this module only reads (GET) and reports. It cannot change a setting.

Version 2 was built and tested on the Binance DEMO account with these settings, and a coin must have the same ones before it can be
armed and before every new trade on it:
  * hedge mode (a long and a short side per coin)            account-wide
  * multi-assets mode off (USDT is the only margin)          account-wide
  * leverage 1x                                              per coin
  * margin type ISOLATED                                     per coin (what BTC and ETH, the two coins traded so far, use)
An order also needs: the coin is listed and trading on the demo exchange, its size rules are known, a demo price exists, and an order
of the planned size passes Binance's smallest and largest order size.

A setting that is wrong, or that could not be read, makes the coin NOT ready. Nothing here repairs it: changing leverage or the
margin type is a person's decision (scripts/apply_demo_settings.py can set leverage; nothing in Version 2 can change the margin type).
"""
from __future__ import annotations

from decimal import Decimal

import pandas as pd

from ..config import UNIVERSE
from .execution import SymbolRules

SYMBOLS = tuple(f"{b}USDT" for b in UNIVERSE)
EXPECTED_LEVERAGE = 1
EXPECTED_MARGIN_TYPE = "ISOLATED"
SMALLEST_SHARE = 1 / 3            # Top-3 coins puts a third of its capital in each coin: the smallest fixed order size
ROUNDING_NOTE = 0.05              # say so when rounding to the coin's quantity step takes more than 5% off an order
MODE, MULTI, CONFIG = "/fapi/v1/positionSide/dual", "/fapi/v1/multiAssetsMargin", "/fapi/v1/symbolConfig"
INFO, MARKS = "/fapi/v1/exchangeInfo", "/fapi/v1/premiumIndex"


def _flag(body, key):
    """True / False as Binance shows it; None when the answer does not say."""
    v = body.get(key) if isinstance(body, dict) else None
    if isinstance(v, bool):
        return v
    return {"true": True, "false": False}.get(str(v).strip().lower())


def _margin(v) -> str:
    v = str(v or "").strip().upper()
    return "CROSSED" if v in ("CROSS", "CROSSED") else v


def account_settings(client) -> dict:
    """What Binance shows now (three GETs). Raises when a read fails: a failed read is never taken as 'fine'."""
    mode, multi, rows = client._signed("futures", MODE), client._signed("futures", MULTI), client._signed("futures", CONFIG)
    per = {}
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and r.get("symbol") in SYMBOLS:
            try:
                lev = int(float(r.get("leverage")))
            except (TypeError, ValueError):
                lev = None
            per[r["symbol"]] = dict(leverage=lev, margin_type=_margin(r.get("marginType")))
    return dict(hedge=_flag(mode, "dualSidePosition"), multi_assets=_flag(multi, "multiAssetsMargin"), symbols=per)


def account_problems(st: dict) -> list[str]:
    out = []
    if st.get("hedge") is not True:
        out.append("the account is not in hedge mode" if st.get("hedge") is False else "the position mode (hedge) could not be read")
    if st.get("multi_assets") is not False:
        out.append("multi-assets mode is on (Version 2 uses USDT only)" if st.get("multi_assets") else "the multi-assets mode could not be read")
    return out


def coin_problems(st: dict, sym: str) -> list[str]:
    row = (st.get("symbols") or {}).get(sym)
    if row is None:
        return [f"Binance shows no leverage / margin setting for {sym}"]
    out = []
    if row["leverage"] != EXPECTED_LEVERAGE:
        out.append(f"leverage is {row['leverage']}x, Version 2 needs {EXPECTED_LEVERAGE}x" if row["leverage"] else "the leverage could not be read")
    if row["margin_type"] != EXPECTED_MARGIN_TYPE:
        out.append(f"margin type is {row['margin_type'] or 'unknown'}, Version 2 was tested with {EXPECTED_MARGIN_TYPE} only")
    return out


def entry_blocks(client, sym: str) -> list[str]:
    """Asked just before a new trade is sent. An empty list = the settings are as tested. Never raises: what cannot be read, blocks."""
    try:
        st = account_settings(client)
    except Exception as e:  # noqa: BLE001
        return [f"the account settings for {sym} could not be read ({type(e).__name__}), so no new trade"]
    return [f"{sym}: {x}" for x in account_problems(st) + coin_problems(st, sym)]


def size_check(r: SymbolRules | None, price, capital: float) -> tuple[list[str], list[str], dict]:
    """(problems, notes, facts) for orders of the full capital and of the smallest share of it, with the same rounding the executor uses."""
    if r is None:
        return ["not listed as a trading perpetual on the demo exchange (no size rules)"], [], {}
    facts = dict(tick=str(r.tick), step=str(r.step), min_qty=str(r.min_qty), max_qty=None if r.max_qty is None else str(r.max_qty),
                 min_notional=str(r.min_notional))
    try:
        price = float(price)
    except (TypeError, ValueError):
        price = 0.0
    if not price > 0:
        return ["no demo price"], [], facts
    px = Decimal(repr(price))
    need = max(r.min_notional, r.min_qty * px)                        # the smallest order Binance takes, in USDT
    facts.update(price=price, smallest_order=float(need), orders=[])
    problems, notes = [], []
    for label, share in (("full size", 1.0), ("one third", SMALLEST_SHARE)):
        want = capital * share
        qty = r.qty_down(want / price)
        real = float(qty * px)
        facts["orders"].append(dict(size=label, wanted=round(want, 2), qty=format(qty.normalize(), "f"), real=round(real, 2)))
        if qty < r.min_qty or qty * px < r.min_notional:
            problems.append(f"an order of {want:,.2f} USDT ({label}) is below Binance's smallest order for this coin ({float(need):,.2f} USDT)")
        elif r.max_qty is not None and qty > r.max_qty:
            problems.append(f"an order of {want:,.2f} USDT ({label}) is above Binance's largest market order for this coin ({r.max_qty} coins)")
        elif want > 0 and 1 - real / want > ROUNDING_NOTE:
            notes.append(f"rounding to whole steps of {r.step} makes a {want:,.2f} USDT order {real:,.2f} USDT ({100 * (1 - real / want):.0f}% smaller)")
    return problems, notes, facts


def check(client, capital: float, symbols=SYMBOLS, rules: dict | None = None) -> dict:
    """The readiness report for these coins. Read-only. Never raises: what could not be read is a problem of every coin it concerns."""
    errors = []
    try:
        st = account_settings(client)
    except Exception as e:  # noqa: BLE001
        st = None
        errors.append(f"account settings could not be read ({type(e).__name__})")
    if rules is None:
        try:
            rules = SymbolRules.from_exchange_info(client.public("futures", INFO))
        except Exception as e:  # noqa: BLE001
            rules = {}
            errors.append(f"exchange rules could not be read ({type(e).__name__})")
    try:
        marks = {m["symbol"]: float(m["markPrice"]) for m in client.public("futures", MARKS) if isinstance(m, dict) and m.get("symbol")}
    except Exception as e:  # noqa: BLE001
        marks = {}
        errors.append(f"demo prices could not be read ({type(e).__name__})")
    account = ["account settings could not be read"] if st is None else account_problems(st)
    coins = {}
    for sym in symbols:
        problems = [] if sym in SYMBOLS else ["not one of Version 2's ten coins"]
        problems += [] if st is None else coin_problems(st, sym)
        size, notes, facts = size_check(rules.get(sym), marks.get(sym), capital)
        row = ((st or {}).get("symbols") or {}).get(sym) or {}
        coins[sym] = dict(ready=not (account or problems or size), problems=problems + size, notes=notes, leverage=row.get("leverage"),
                          margin_type=row.get("margin_type"), **facts)
    return dict(checked_at=pd.Timestamp.now(tz="UTC").isoformat(), capital=capital, account_problems=account, errors=errors,
                hedge=None if st is None else st["hedge"], multi_assets=None if st is None else st["multi_assets"], coins=coins,
                ready=[s for s, c in coins.items() if c["ready"]], not_ready=[s for s, c in coins.items() if not c["ready"]])


def refusals(report: dict, symbols) -> list[str]:
    """Why these coins may not be armed (empty = all of them are ready)."""
    out = [f"account: {x}" for x in report["account_problems"]]
    for sym in symbols:
        c = report["coins"].get(sym)
        if c is None:
            out.append(f"{sym}: not checked")
        else:
            out += [f"{sym}: {x}" for x in c["problems"]]
    return out


def lines(report: dict) -> list[str]:
    """The report in plain words, one line per fact."""
    yes = {True: "on", False: "off", None: "NOT READ"}
    out = [f"Checked {report['checked_at'][:19].replace('T', ' ')} UTC for {report['capital']:,.2f} USDT per strategy. Nothing was changed.",
           f"Account: hedge mode {yes[report['hedge']]}, multi-assets mode {yes[report['multi_assets']]}"
           + ("" if not report["account_problems"] else "  -> NOT READY: " + "; ".join(report["account_problems"]))]
    out += [f"COULD NOT READ: {e}" for e in report["errors"]]
    for sym, c in report["coins"].items():
        lev = "?" if c.get("leverage") is None else f"{c['leverage']}x"
        head = f"{sym:9s} {'READY    ' if c['ready'] else 'NOT READY'}  leverage {lev:3s} margin {c.get('margin_type') or '?':8s}"
        if c.get("step"):
            head += f"  price step {c['tick']}  quantity step {c['step']}  smallest order {c.get('smallest_order', float('nan')):,.2f} USDT"
        out.append(head)
        out += [f"            - {x}" for x in c["problems"]]
        out += [f"            note: {x}" for x in c["notes"]]
    out.append(f"READY ({len(report['ready'])}): {', '.join(report['ready']) or '-'}")
    out.append(f"NOT READY ({len(report['not_ready'])}): {', '.join(report['not_ready']) or '-'}")
    return out
