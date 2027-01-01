"""The trading rules and the positions they lead to. No exchange, no orders: the demo executor and the dry run each work with a book of their own.

Rules (entries, stop-loss, take-profit and holding times as in the backtest):
  * entry at the first opportunity after a signal candle has closed, at the current price;
  * the stop-loss (1.5 x ATR) is active from the moment of entry, and only prices from after the entry fill can trigger it;
  * the take-profit (3 x ATR, the owner's rule of 31 Dec 2026) is a price the BOT watches: when the current price is at or beyond it the
    trade is closed at the market. It is not an order on the exchange. A new one can be set from outside (executor.set_target);
  * a signal exit is only allowed once 4h have passed, and only when a NEWER valid completed signal candle really switched the signal off
    (missing, old or damaged data is never read as "signal off", see _signal_off);
  * whatever is still open after 24h is closed. (Phase 6, execution book only: a `hold_policy` may let a trade stay past that,
    one period at a time; see extension.py. Without one, or when it is unsure, the trade is closed as always);
  * after a time / stop-loss exit the same signal may open a new trade from the NEXT hour on;
  * after an exit decided by Claude (reason "ai") the strategy must first have a candle that closed AFTER the exit. On the same candle it would
    only repeat the signal Claude has just judged, and the trade would be back within the hour for another round of fees.

Safety:
  * at most ONE position per (strategy, coin);
  * at most ONE entry per (strategy, coin, direction, hour): the entry key is remembered, also across restarts, so a
    repeated poll, a double signal or a restart can never open the same trade twice;
  * state is written atomically after every change and reloaded on start; stop-loss and time are re-checked against the
    candles that closed while the app was off.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from ..config import ExecConfig
from .fsutil import replace_with_retry, set_aside
from .signals import direction

log = logging.getLogger("live.book")
MAX_KEYS = 3000
MAX_LIST = 300


def _iso(t: pd.Timestamp) -> str:
    return pd.Timestamp(t).tz_convert("UTC").isoformat()


def _ts(s: str) -> pd.Timestamp:
    return pd.Timestamp(s).tz_convert("UTC")


@dataclass
class Signal:
    """What a strategy wants right now, from its latest CLOSED signal candle."""
    sid: int
    name: str
    timeframe: str
    signal_time: pd.Timestamp                 # open time of that signal candle
    weights: dict                             # coin -> target weight (signed)
    atr: dict                                 # coin -> ATR of the signal candle (None if unknown)
    fresh: bool = True                        # False when the data is not up to date: no new entries
    carry: bool = False                       # funding carry: two legs, no single price to track
    error: str = ""
    exit_ok: bool = False                     # True only when this candle and all data behind it were checked and are current
    exit_block: str = "not checked"           # why exit_ok is False (shown on the dashboard)
    table: object = None                      # the strategy's own answers per candle and coin, with gaps left as gaps (NaN)
    hedge: bool = True                        # a long and a short asked for together are the two sides of ONE bet (Pairs trading). False = a
                                              # strategy with short selling switched on: its long and its short are separate trades


class Book:
    def __init__(self, cfg: ExecConfig | None = None, path: Path | None = None, capital: float = 1000.0,
                 enter_existing: bool = True, broker=None):
        self.broker = broker                       # optional observer (dry-run / demo execution); never changes decisions
        self.cfg = cfg or ExecConfig()
        self.path = Path(path) if path else None
        self.capital = capital
        self.enter_existing = enter_existing
        self.positions: dict[str, dict] = {}       # "sid:COIN" -> position
        self.closed: list[dict] = []
        self.events: list[dict] = []
        self.processed: list[str] = []             # entry keys already used (ordered, bounded)
        self._processed_set: set[str] = set()
        self.last_exit_slot: dict[str, str] = {}   # "sid:COIN" -> hour slot of the last non-signal exit
        self.started_at: str | None = None
        self.hold_policy = None                    # extension.HoldPolicy or None. It can only postpone the time limit, nothing else
        self.frozen = None                         # function(position) -> True: this trade is not to be touched now (see executor.frozen_sides)
        self.load()

    # ------------------------------------------------------------------ persistence
    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            s = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception as e:  # noqa: BLE001  (a damaged state file must not be silently replaced)
            bak = set_aside(self.path)
            log.error("state file unreadable (%s); moved to %s and starting empty", type(e).__name__, bak.name)
            return
        self.positions = s.get("positions", {})
        self.closed = s.get("closed", [])
        self.events = s.get("events", [])
        self.processed = s.get("processed", [])
        self._processed_set = set(self.processed)
        self.last_exit_slot = s.get("last_exit_slot", {})
        self.started_at = s.get("started_at")
        self.event("restart", f"state restored: {len(self.positions)} open position(s), {len(self.closed)} closed trade(s)")

    def save(self) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        s = dict(positions=self.positions, closed=self.closed[-MAX_LIST:], events=self.events[-MAX_LIST:],
                 processed=self.processed[-MAX_KEYS:], last_exit_slot=self.last_exit_slot, started_at=self.started_at,
                 saved_at=_iso(pd.Timestamp.now(tz="UTC")))
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=1), encoding="utf-8")
        replace_with_retry(tmp, self.path)                 # atomic: a crash leaves the old file or the new one, never half

    def event(self, kind: str, text: str, now: pd.Timestamp | None = None) -> None:
        now = now if now is not None else pd.Timestamp.now(tz="UTC")
        self.events.append(dict(time=_iso(now), kind=kind, text=text))
        del self.events[:-MAX_LIST]
        log.info("%s: %s", kind, text)

    # ------------------------------------------------------------------ helpers
    def _remember(self, key: str) -> None:
        self.processed.append(key)
        self._processed_set.add(key)
        if len(self.processed) > MAX_KEYS:
            for k in self.processed[:-MAX_KEYS]:
                self._processed_set.discard(k)
            del self.processed[:-MAX_KEYS]

    def open_positions(self) -> list[dict]:
        return list(self.positions.values())

    def round_trip_cost(self, notional: float) -> float:
        """Estimated fee + slippage for entry and exit, with the same assumptions as the backtest."""
        return 2 * notional * (self.cfg.fee_rate + self.cfg.slippage)

    def _notify(self, hook: str, *args):
        """Tell the broker about a decision the book already made. A broker problem must never alter the book.
        Returns the broker's answer (an entry hook may answer False = 'not opened'); None when there is no answer."""
        fn = None if self.broker is None else getattr(self.broker, hook, None)
        if fn is None:                                       # no broker, or one that has nothing to say about this
            return None
        try:
            return fn(*args)
        except Exception:  # noqa: BLE001
            log.exception("broker %s failed", hook)
            return None

    def external_close(self, key: str, now: pd.Timestamp, price: float | None, reason: str) -> bool:
        """Close a position because the EXCHANGE already did (e.g. its stop-loss fired while we were away). No broker call."""
        if key not in self.positions:
            return False
        broker, self.broker = self.broker, None
        try:
            self._close(key, now, price, reason)
        finally:
            self.broker = broker
        self.save()
        return True

    def close_by_decision(self, key: str, now: pd.Timestamp, price: float | None, reason: str) -> bool:
        """Close ONE position because a checked decision says so (Phase 6: an EXIT decision that Python checked, reason "ai"). The same path as every other
        exit: the broker is told and sells that trade's own quantity. Re-entry waits for the strategy's next candle (waits_after_ai_exit)."""
        if key not in self.positions or self._is_frozen(self.positions[key]):
            return False
        self._close(key, pd.Timestamp(now), float(price) if price is not None else None, reason)
        self.save()
        return True

    def close_by_person(self, key: str, now: pd.Timestamp, price: float | None) -> bool:
        """Close ONE position because a person ordered it (the close-all command, reason "manual"). The same path as every other exit: the
        broker is told and sells that trade's own quantity. Not for the AI: its exits go through close_by_decision and the checks before it."""
        if key not in self.positions or self._is_frozen(self.positions[key]):
            return False
        self._close(key, pd.Timestamp(now), float(price) if price is not None else None, "manual")
        self.save()
        return True

    def _time_exit(self, pos, now, px) -> str:
        """The exit reason at or after the holding limit, or '' when a hold policy lets the trade stay. Anything unclear closes it."""
        if self.hold_policy is None:
            return "time"
        try:
            stay, reason = self.hold_policy.verdict(pos, now, px)
            return "" if stay is True else (reason or "time")
        except Exception:  # noqa: BLE001
            log.exception("hold policy failed for %s: the trade is closed at its limit", pos.get("key"))
            return "time"

    # ------------------------------------------------------------------ closing
    def _close(self, key: str, now: pd.Timestamp, price: float | None, reason: str) -> None:
        p = self.positions.pop(key)
        held = (now - _ts(p["entry_time"])).total_seconds() / 3600
        pnl = net = None
        if price is not None and not p.get("carry"):
            pnl = p["dir"] * (price / p["entry_price"] - 1) * p["notional"]
            net = pnl - self.round_trip_cost(p["notional"])
        rec = dict(p, exit_time=_iso(now), exit_price=price, reason=reason, hold_hours=round(held, 2),
                   gross_pnl=None if pnl is None else round(pnl, 4), net_pnl=None if net is None else round(net, 4))
        self.closed.append(rec)
        del self.closed[:-MAX_LIST]
        if reason != "signal":
            self.last_exit_slot[key] = _iso(now.floor("1h"))
        self.event("exit", f"{p['name']} {p['coin']} {p['side']} closed ({reason}) after {held:.1f}h"
                           + ("" if net is None else f", {net:+.2f} after estimated costs"), now)
        self._notify("on_close", rec, now)

    # ------------------------------------------------------------------ the cycle
    def step(self, now: pd.Timestamp, signals: list[Signal], prices: dict, candles_1h: dict,
             prices_ok: bool = True) -> None:
        """One evaluation. Safe to call as often as you like: everything is idempotent."""
        if self.started_at is None:
            self.started_at = _iso(now)
        changed, seen = False, set()
        for sg in signals:
            wanted = []
            for coin, w in sg.weights.items():
                seen.add(f"{sg.sid}:{coin}")
                did, p = self._step_leg(now, sg, coin, w, prices.get(coin), candles_1h.get(coin), prices_ok)
                changed |= did
                if p is not None:
                    wanted.append(p)
            changed |= self._enter(sg, wanted, now)          # the exits of this signal come first, then its entries
        for key in [k for k in self.positions if k not in seen]:            # no signal at all for this trade: its stop-loss and the 24h limit still count
            pos = self.positions[key]
            reason, px = self._exit_reason(pos, now, False, prices.get(pos["coin"]), candles_1h.get(pos["coin"]), prices_ok)
            if reason:
                self._close(key, now, px, reason)
                changed = True
        if changed:
            self.save()

    def _enter(self, sg: Signal, wanted: list, now) -> bool:
        """Open the entries one signal asks for in this step. A signal that is long one coin and short another at the same moment is a
        hedge (Pairs trading): one side without the other is a different, one-directional trade. So when both sides are to be opened in
        the same step, the broker is first asked whether ALL of them can be opened. If one cannot, none is opened, and the same entries
        are not asked for again in this hour. A broker without an opinion (the dry run) changes nothing."""
        if not wanted:
            return False
        together = len(wanted) > 1 and not sg.carry and sg.hedge and any(p["dir"] > 0 for p in wanted) and any(p["dir"] < 0 for p in wanted)
        if together and self._notify("can_open_together", wanted, now) is False:
            for p in wanted:
                self._remember(p["entry_key"])
                self.event("entry_dropped", f"{sg.name} {p['coin']}: not opened. Both sides of the pair open together or not at all, and one cannot be opened", now)
            return True
        opened, failed = [], []
        for p in wanted:
            self.positions[p["key"]] = p
            self._remember(p["entry_key"])
            self.event("entry", f"{sg.name} {p['coin']} {p['side']} opened at {p['entry_price']:g} (${p['notional']:,.0f})", now)
            if self._notify("on_open", p, now) is False:     # the broker could not open it for real: forget the position, keep the key
                self.positions.pop(p["key"], None)
                self.event("entry_dropped", f"{sg.name} {p['coin']}: entry was not executed", now)
                failed.append(p)
            else:
                opened.append(p)
        if together and opened and failed:                   # every check had passed, and then the exchange did not take one side
            self.event("pair_one_sided", f"{sg.name}: {', '.join(p['coin'] for p in opened)} opened, {', '.join(p['coin'] for p in failed)} not", now)
            self._notify("on_one_sided", opened, failed, now)
        return True

    def waits_after_ai_exit(self, key: str, candle_closed: pd.Timestamp) -> bool:
        """True while this trade's last exit was Claude's and the strategy's newest candle (closed at `candle_closed`) is not newer than it.
        Read from the saved closed trades, so a restart does not forget it."""
        last = next((r for r in reversed(self.closed) if r["key"] == key), None)
        return last is not None and last["reason"] == "ai" and candle_closed <= _ts(last["exit_time"])

    def _step_leg(self, now, sg: Signal, coin: str, w: float, price, c1h, prices_ok: bool) -> tuple[bool, dict | None]:
        """-> (did something change, the entry this coin asks for or None). The entry is opened by _enter, not here."""
        key = f"{sg.sid}:{coin}"
        d = int(np.sign(w)) if abs(w) > 1e-9 else 0
        pos = self.positions.get(key)
        changed = False
        exited_by_signal = False
        if pos is not None:
            reason, px = self._exit_reason(pos, now, self._signal_off(pos, sg, coin), price, c1h, prices_ok)
            if reason:
                self._close(key, now, px, reason)
                exited_by_signal = reason == "signal"
                changed = True
                pos = None
        if pos is not None or d == 0 or not sg.fresh or sg.error or not prices_ok or price is None:
            return changed, None
        slot = _iso(now.floor("1h"))
        if not exited_by_signal and self.last_exit_slot.get(key) == slot:
            return changed, None                             # re-entry only from the next hour on
        if self.waits_after_ai_exit(key, sg.signal_time + pd.Timedelta(hours=_tf_hours(sg.timeframe))):
            return changed, None
        if not self.enter_existing and self.started_at \
                and sg.signal_time + pd.Timedelta(hours=_tf_hours(sg.timeframe)) < _ts(self.started_at):
            return changed, None                             # only signals that appeared after the app started may open trades
        ek = f"{sg.sid}:{coin}:{d}:{slot}"
        if ek in self._processed_set:
            return changed, None                             # this exact entry was already taken (poll/restart safe)
        a = sg.atr.get(coin)
        if not sg.carry:
            if a is None or not np.isfinite(a) or a <= 0:
                return changed, None
            sl_d, tp_d = self.cfg.sl_atr * a, self.cfg.tp_atr * a
        gross = sum(abs(x) for x in sg.weights.values())
        scale = min(1.0, self.cfg.max_gross / gross) if gross > 0 else 1.0
        notional = self.capital * abs(w) * scale * self.cfg.leverage
        if notional <= 0:
            return changed, None
        return changed, dict(key=key, sid=sg.sid, name=sg.name, coin=coin, dir=d, side="carry" if sg.carry else ("long" if d > 0 else "short"),
                             entry_time=_iso(now), entry_price=float(price), notional=round(notional, 4), signal_time=_iso(sg.signal_time),
                             sl=None if sg.carry else float(price - d * sl_d), tp=None if sg.carry or not tp_d > 0 else float(price + d * tp_d),
                             carry=sg.carry, entry_key=ek)

    @staticmethod
    def _signal_off(pos, sg: Signal, coin: str) -> bool:
        """Did the strategy really switch this trade's signal off? A target of 0 is not enough: it also appears when data is missing. All of
        this must hold: the newest candle and its data were checked (exit_ok); it is newer than the candle that opened the trade; the same
        calculation still says the signal was ON at that opening candle (if not, the calculation changed, not the market); and it now gives
        a real answer that is different."""
        if sg.error or not sg.exit_ok or not pos.get("signal_time"):
            return False
        opened = _ts(pos["signal_time"])
        latest = direction(sg.table, coin, sg.signal_time)
        return sg.signal_time > opened and direction(sg.table, coin, opened) == pos["dir"] and latest is not None and latest != pos["dir"]

    def _is_frozen(self, pos) -> bool:
        try:
            return self.frozen is not None and bool(self.frozen(pos))
        except Exception:  # noqa: BLE001  (it cannot be told: do not touch it)
            log.exception("frozen check failed for %s", pos.get("key"))
            return True

    def _exit_reason(self, pos, now, signal_off: bool, price, c1h, prices_ok) -> tuple[str | None, float | None]:
        if self._is_frozen(pos):                             # no exit decision of any kind: its stop-loss on the exchange stays as it is
            return None, None
        et = _ts(pos["entry_time"])
        held = (now - et).total_seconds() / 3600
        dr = pos["dir"]
        if not pos.get("carry"):
            # stop-loss first, then the take-profit (the live price only: the bot cannot sell at a price a candle saw while it was away).
            # stop-loss: Candles also cover the time the app was off, but only those that OPENED at or after the entry fill count: the high
            # and low of the hour in which it filled may be older than the trade. The live price below (and, for a demo trade, the stop order
            # on the exchange) watches the rest of that hour. Demo trades carry Binance's own fill time; without an exchange the fill is the moment of the entry.
            # A stop that was MOVED (pos["sl_since"]) is judged the same way: only candles that opened at or after the move can have reached
            # the new price. Older candles saw the old stop, and their lows and highs were never tested against the new one.
            if c1h is not None and len(c1h):
                since = _ts(pos.get("fill_time") or pos["entry_time"])
                if pos.get("sl_since"):
                    since = max(since, _ts(pos["sl_since"]))
                seg = c1h[c1h.index >= since]
                if ((seg["low"] <= pos["sl"]) if dr > 0 else (seg["high"] >= pos["sl"])).any():
                    return "sl", pos["sl"]
            if prices_ok and price is not None and (price - pos["sl"]) * dr <= 0:
                return "sl", float(price)
            if pos.get("tp") is not None and prices_ok and price is not None and (price - pos["tp"]) * dr >= 0:
                return "tp", float(price)
        px = float(price) if (prices_ok and price is not None) else None
        if self.cfg.max_hold_hours is not None and held >= self.cfg.max_hold_hours - 1e-9:
            reason = self._time_exit(pos, now, px)
            if reason:
                return reason, px
        if signal_off and (self.cfg.min_hold_hours is None or held >= self.cfg.min_hold_hours - 1e-9):
            return "signal", px
        return None, None

    # ------------------------------------------------------------------ for the dashboard
    def view(self, pos: dict, price) -> dict:
        now = pd.Timestamp.now(tz="UTC")
        held = (now - _ts(pos["entry_time"])).total_seconds() / 3600
        upnl = None
        if price is not None and not pos.get("carry"):
            upnl = pos["dir"] * (price / pos["entry_price"] - 1)
        net = None if upnl is None else upnl * pos["notional"] - self.round_trip_cost(pos["notional"])
        mn, mx = self.cfg.min_hold_hours or 0, self.cfg.max_hold_hours
        return dict(pos, held_hours=round(held, 2), exit_locked_hours=round(max(0.0, mn - held), 2),
                    force_close_in_hours=None if mx is None else round(max(0.0, mx - held), 2),
                    upnl_pct=None if upnl is None else round(100 * upnl, 3),
                    upnl_usd=None if net is None else round(net, 2), price=price)


def _tf_hours(tf: str) -> float:
    return {"1d": 24.0, "4h": 4.0, "1h": 1.0}[tf]
