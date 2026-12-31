"""Full detail per trade for the dashboard: numbers, timing, risk, and the reason behind each trade. Read-only, built from existing records."""
from __future__ import annotations

import pandas as pd

from . import explain as ex
from . import results as results_mod


def _ts(v):
    return None if not v else pd.Timestamp(v)


class Desk:
    def __init__(self, monitor):
        self.m = monitor
        self._entry: dict[tuple, dict] = {}       # (sid, coin, signal candle) -> reading at entry (never changes)
        self._now: dict[tuple, dict] = {}         # (sid, coin) -> newest reading
        self._now_version = None

    # ------------------------------------------------------------------ readings
    def _strategy(self, sid):
        return next((s for s in self.m.strategies if s.id == sid), None)

    def now_reading(self, st, coin) -> dict:
        if self._now_version != self.m.feed.version:
            self._now, self._now_version = {}, self.m.feed.version
        k = (st.id, coin)
        if k not in self._now:
            self._now[k] = ex.read(st, self.m.feed.data, coin)
        return self._now[k]

    def entry_reading(self, st, coin, when) -> dict:
        k = (st.id, coin, str(when))
        if k in self._entry:
            return self._entry[k]
        r = ex.read(st, self.m.feed.data, coin, when)
        if not r["error"] and pd.Timestamp(r["candle"]) != pd.Timestamp(when):
            r = dict(r, on=None, checks=[], summary="", strength=None, error="The candle behind this entry is no longer in memory.")
        if not r["error"]:                        # failures are retried when data arrives
            self._entry[k] = r
        return r

    def _backtest(self, sid):
        if self.m._backtest is None:
            self.m._backtest = results_mod.load_backtest()
        return self.m._backtest.get(sid)

    def _signal_time(self, st, pos, entry):
        if pos.get("signal_time"):
            return _ts(pos["signal_time"])
        from .feed import STEP, last_boundary

        return last_boundary(entry, st.timeframe) - STEP[st.timeframe]

    # ------------------------------------------------------------------ open trades
    def _open_positions(self):
        e = self.m.executor
        if e is None:
            return [dict(p, qty=p.get("qty") or p["notional"] / p["entry_price"]) for p in self.m.book.open_positions()]
        out = []
        for leg in getattr(e, "legs", {}).values():
            if leg["state"] in ("OPEN", "CLOSING") and leg.get("entry_price"):
                out.append(dict(leg.get("book_pos") or {}, sid=leg["sid"], name=leg["name"], coin=leg["coin"], dir=leg["dir"], entry_time=leg["entry_time"],
                                entry_price=leg["entry_price"], qty=leg["qty"], sl=leg.get("sl_price"), tp=leg.get("tp_price"), fee=leg.get("entry_fee"),
                                funding=leg.get("funding") or 0.0, slippage=leg.get("entry_slippage_usd"), order_id=leg.get("entry_order_id"), closing=leg["state"] == "CLOSING", alert=leg.get("alert")))
        return out

    def open_trades(self, now, px) -> list[dict]:
        """px must come from where the trades are: demo prices for demo trades, production prices for the paper book."""
        cfg, rows = self.m.cfg, []
        if self.m.executor is not None:                       # demo trades follow the demo book's rules (it may have no 24-hour close)
            cfg = getattr(getattr(self.m.executor, "book", None), "cfg", None) or cfg
        for p in self._open_positions():
            st = self._strategy(p["sid"])
            entry, q, d, ep = _ts(p["entry_time"]), float(p["qty"]), p["dir"], float(p["entry_price"])
            cur, sl, tp = px.get(p["coin"]), ex.num(p.get("sl"), 8), ex.num(p.get("tp"), 8)
            pnl = None if cur is None else d * (cur - ep) * q
            risk = None if sl is None else abs(ep - sl) * q
            row = dict(id=f"open:{p['sid']}:{p['coin']}:{p['entry_time']}", sid=p["sid"], strategy=p["name"], coin=p["coin"], side="long" if d > 0 else "short",
                       qty=q, notional=ex.num(q * ep, 2), entry_price=ep, price=cur, sl=sl, tp=tp, reward=None if tp is None else ex.num(abs(tp - ep) * q, 2),
                       pnl=ex.num(pnl, 2),
                       pnl_pct=None if cur is None else ex.num(100 * d * (cur / ep - 1), 3), risk=ex.num(risk, 2),
                       funding=ex.num(p.get("funding"), 4), r=None if pnl is None or not risk else ex.num(pnl / risk, 2),
                       fee=ex.num(p.get("fee"), 4), slippage=ex.num(p.get("slippage"), 4), order_id=p.get("order_id"), closing=bool(p.get("closing")), alert=p.get("alert"),
                       entry_time=entry.isoformat(), held_hours=ex.num((now - entry).total_seconds() / 3600, 3),
                       min_exit=None if cfg.min_hold_hours is None else (entry + pd.Timedelta(hours=cfg.min_hold_hours)).isoformat(),
                       max_exit=None if cfg.max_hold_hours is None else (entry + pd.Timedelta(hours=cfg.max_hold_hours)).isoformat())
            if st is not None:
                row["timeframe"] = st.timeframe
                row["at_entry"] = self.entry_reading(st, p["coin"], self._signal_time(st, p, entry))
                row["now"] = self.now_reading(st, p["coin"])
                row["confidence"] = ex.grade(row["at_entry"]["strength"], self._backtest(st.id))
            rows.append(row)
        return sorted(rows, key=lambda r: r["entry_time"], reverse=True)

    # ------------------------------------------------------------------ closed trades
    def history(self) -> list[dict]:
        e = self.m.executor
        book = e.book.closed if e is not None and hasattr(e, "book") else self.m.book.closed
        trades = e.effective_trades() if e is not None else self.m.book.closed
        rows = []
        for t in trades:
            n = results_mod.normalize(t)
            if n is None:
                continue                          # manual test trades
            close = _ts(t.get("time") or t.get("exit_time"))
            key = t.get("key") or f"{n['sid']}:{n['coin']}"
            b = t if t.get("entry_time") else next((x for x in book if x.get("key") == key and x.get("exit_time") and
                                                    abs((_ts(x["exit_time"]) - close).total_seconds()) < 60), {})
            hold = n["hold"]
            entry = _ts(b.get("entry_time")) if b.get("entry_time") else close - pd.Timedelta(hours=hold or 0)
            ep, xp, sl = ex.num(t.get("entry_price"), 8), ex.num(t.get("exit_price"), 8), ex.num(b.get("sl"), 8)
            q = ex.num(t.get("qty") or (n["notional"] / ep if n["notional"] and ep else None), 8)
            risk = abs(ep - sl) * q if ep and sl and q else None
            by, st = t.get("closed_by") or "", self._strategy(n["sid"])
            row = dict(id=f"closed:{key}:{close.isoformat()}", sid=n["sid"], strategy=n["name"], coin=n["coin"], side=n["side"], qty=q, notional=ex.num(n["notional"], 2),
                       entry_price=ep, exit_price=xp, sl=sl, tp=ex.num(t.get("tp") or b.get("tp"), 8), entry_time=entry.isoformat(), exit_time=close.isoformat(), held_hours=ex.num(hold, 2),
                       gross=ex.num(n["gross"], 4), fees=ex.num(n["fees"], 4), funding=ex.num(n["funding"], 4), net=ex.num(n["net"], 4),
                       net_pct=None if n["net"] is None or not n["notional"] else ex.num(100 * n["net"] / n["notional"], 3),
                       r=None if n["net"] is None or not risk else ex.num(n["net"] / risk, 2), slippage=ex.num(t.get("entry_slippage_usd"), 4), exit_slippage=ex.num(t.get("exit_slippage_usd"), 4),
                       pnl_source=t.get("pnl_source") or "", reason=t.get("reason") or "", closed_by=by, late="recovery" in by, exit_text=ex.exit_text(t.get("reason") or "", hold, by, self.m.cfg.max_hold_hours),
                       order_id=t.get("entry_order_id"), exit_order_id=t.get("exit_order_id"), note=t.get("correction_note") or "")
            if st is not None:
                row["timeframe"] = st.timeframe
                row["at_entry"] = self.entry_reading(st, n["coin"], self._signal_time(st, b, entry))
                row["confidence"] = ex.grade(row["at_entry"]["strength"], self._backtest(st.id))
            rows.append(row)
        return sorted(rows, key=lambda r: r["exit_time"], reverse=True)

    # ------------------------------------------------------------------ strategies
    def strategies(self) -> list[dict]:
        return [dict(sid=st.id, name=st.name, timeframe=st.timeframe, coins=list(st.bases), **ex.docs(st),
                     readings=[dict(coin=c, **self.now_reading(st, c)) for c in st.bases]) for st in self.m.strategies]
