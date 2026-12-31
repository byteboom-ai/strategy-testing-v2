"""Phase 3: decide WHEN an evaluation of an open trade would be needed, and write that down. THIS FILE ONLY RECORDS.
(Phases 4 to 6 hang an advisor behind each trigger: the mock, or real Claude. Its checked answers are recorded by advisor.py. Nothing
in this file acts on them; with [ai] execute = true, ai_actions.py may. Phase 6 adds one more reason to ask: a holding-time review.)

Nothing here calls an AI, moves a stop, closes a trade or sends an order. The manager is given a read-only list of open trades,
the Binance DEMO prices, the production 1-hour candles and (optionally) a function that reads demo 1-minute candles. It writes
two files of its own (tracking.py) and nothing else.

Two kinds of evidence, never merged:
  observed   the 20-second demo price was really seen at that level;
  possible   the high/low of a completed demo 1-minute candle touched that level at some moment in that minute.
             A candle high/low is never a fill and never becomes a profit figure.
A third kind, "indicator", comes from completed production 1-hour candles and is only ever a ratio.

Every event has a fixed id, so the same thing found twice (by a price and by a candle, or before and after a restart) is one record:
  <trade>:M1                 profit milestone +1% (one per trade, whichever evidence finds it first)
  <trade>:PULLBACK:<n>       sharp pullback from the n-th best price (one per best price)
  <trade>:NEARSTOP:<stop>    distance to the stop nearly used up (one per stop price)
  <trade>:ADVERSE:<candle>   <trade>:VOLATILITY:<candle>   <trade>:MOMENTUM:<candle>      (one per 1h candle)
  <trade>:T<n>               the n-th combined trigger of the trade
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

import pandas as pd

from . import manage_indicators as mi
from .settings import ManageConfig, redact
from .tracking import Store
from .venue import refuse_production

log = logging.getLogger("live.manage")
RECOVERED = "recovered, earlier record unknown"
FRESH_SECONDS = 120                # a trade first seen later than this after its fill has a past the manager did not watch
MINUTE = pd.Timedelta(minutes=1)
MINUTE_LIMIT = 1000                # 1-minute candles per request; a longer gap is read over several cycles
CANDLE_NOTE = "candle-derived: the mark price touched this level at some moment in that minute. Not a fill, no exact profit."


def _ts(v) -> pd.Timestamp:
    t = pd.Timestamp(v)
    return t.tz_localize("UTC") if t.tzinfo is None else t.tz_convert("UTC")


def _iso(v) -> str:
    return _ts(v).isoformat()


def _r(v, nd=8):
    return None if v is None else round(float(v), nd)


def _mkey(m: float) -> str:
    return f"M{m * 100:g}"


def trades_from_legs(legs: dict) -> list[dict]:
    """The open trades, copied out of the executor's records. Read only: the records themselves are never touched."""
    out = []
    for g in legs.values():
        if g.get("state") != "OPEN" or not g.get("entry_price") or not g.get("fill_time"):
            continue
        out.append(dict(id=g["ids"]["E"], key=g["key"], coin=g["coin"], dir=1 if g["dir"] > 0 else -1, qty=str(g.get("remaining") or g["qty"]),
                        entry_price=float(g["entry_price"]), fill_time=g["fill_time"], sl=float(g["sl_price"]) if g.get("sl_price") else None,
                        tp=float(g["tp_price"]) if g.get("tp_price") else None,     # the take-profit the bot watches (no order on the exchange)
                        # Phase 5, for the breakeven price and the stop check. Copies; a figure the records do not hold stays None
                        qty_filled=str(g["qty"]), entry_fee=g.get("entry_fee"), funding=float(g.get("funding") or 0.0), stop_id=(g.get("ids") or {}).get("S"),
                        entry_time=g.get("entry_time"),                        # the moment the holding time is counted from (Phase 6)
                        # confirmed = the stop order was accepted by Binance and no replacement of it is under way
                        stop_confirmed=bool(g.get("sl_price")) and (g.get("protect") or {}).get("S") == "NEW" and not g.get("replacing")))
    return out


def confirmed_stop(t: dict):
    """The stop price that is confirmed on Binance for this trade, or None. A recorded price that is not confirmed is never used."""
    return t.get("sl") if t.get("stop_confirmed") and t.get("sl") is not None else None


def minute_fetcher(client):
    """Completed demo 1-minute MARK-price candles (the price the stops trigger on). A public, allow-listed GET on the demo host."""
    def fetch(coin: str, start: pd.Timestamp, now: pd.Timestamp) -> pd.DataFrame:
        rows = client.public("futures", "/fapi/v1/markPriceKlines",
                             {"symbol": f"{coin}USDT", "interval": "1m", "startTime": int(start.timestamp() * 1000), "limit": MINUTE_LIMIT})
        df = pd.DataFrame([[float(x) for x in r[1:5]] for r in rows], columns=["open", "high", "low", "close"],
                          index=pd.to_datetime([r[0] for r in rows], unit="ms", utc=True))
        return df[df.index + MINUTE <= now]
    return fetch


class Manager:
    def __init__(self, cfg: ManageConfig, folder: Path, minute_fetch=None, decider=None, hold=None):
        self.cfg, self.fetch = cfg, minute_fetch
        self.decider = decider                     # advisor.DecisionLayer (the mock or real Claude; it only records) or None
        self.hold = hold                           # extension.HoldPolicy or None: says when a holding-time review is due
        self.context_of = None                     # set by the loop: (trade, now) -> what the bot knows beyond this trade (context.py)
        self.store = Store(folder)
        self._told: dict[str, set] = {}            # trade -> every event id a written trigger carried (exact, from the log)
        self.warnings: list[str] = []
        self.minute_error = ""
        self.last_trigger: dict | None = None
        for n in self.store.notes + (list(decider.notes) if decider is not None else []):
            self._warn(n)
        for st in self.store.trades.values():
            self._from_log(st)

    def _warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
            del self.warnings[:-20]
            log.warning("trade management: %s", text)

    # ====================================================================== one cycle
    def step(self, now, trades: list[dict], prices, prices_ok: bool, candles_1h: dict | None, candles_ok: bool = True) -> None:
        """Update every open trade and write what is due. `prices` must be DEMO prices; `candles_1h` are production candles."""
        if not self.cfg.enabled:
            return
        refuse_production(prices)
        now, before = _ts(now), json.dumps(self.store.trades, sort_keys=True)
        try:
            live = {t["id"] for t in trades}
            for tid, st in self.store.trades.items():
                if tid not in live and not st.get("closed"):
                    st["closed"] = _iso(now)                       # nothing more is tracked or triggered for a trade that is gone
            for t in trades:
                self._adopt(t, now)
            minute, ind = self._minute_candles(now, trades), {}
            for t in trades:
                st, coin = self.store.trades[t["id"]], t["coin"]
                if coin not in ind:
                    ind[coin] = self._indicators((candles_1h or {}).get(coin), candles_ok, now)
                px = prices.get(coin) if prices_ok else None
                self._from_candles(st, t, minute.get(coin), ind[coin])     # closed minutes first: they are older than the price of this moment
                self._observe(st, t, now, px, ind[coin])
                self._hourly(st, t, ind[coin])
                self._write_milestones(st, t)
                self._hold_review(st, t, now, px)
                self._emit(st, t, now, px, ind[coin], (candles_1h or {}).get(coin))
                self._decide(st, t, now, px, ind[coin], (candles_1h or {}).get(coin))
            self._answers_for_closed_trades(now, live)
        finally:
            if json.dumps(self.store.trades, sort_keys=True) != before:
                self.store.save()

    def _indicators(self, df, candles_ok: bool, now) -> dict:
        if not candles_ok:
            return dict(ready=False, why="the 1h candles are not current")
        try:
            return mi.snapshot(df, now, self.cfg.atr_average_candles)
        except Exception as e:  # noqa: BLE001   (the price-based triggers go on without the indicators)
            self._warn(f"indicators failed ({type(e).__name__})")
            return dict(ready=False, why=f"indicator error ({type(e).__name__})")

    def answers(self, now, trades: list[dict], prices, prices_ok: bool) -> None:
        """Between two cycles: only look whether an answer that is awaited has arrived, and record it. Nothing is tracked, no trigger is
        written and no new question is sent here."""
        if not self.cfg.enabled or self.decider is None or not self.decider.flights:
            return
        refuse_production(prices)
        now, before = _ts(now), json.dumps(self.store.trades, sort_keys=True)
        try:
            for t in trades:
                st = self.store.trades.get(t["id"])
                if st is not None and self.decider.waiting_for(t["id"]) is not None:
                    self._decide(st, t, now, prices.get(t["coin"]) if prices_ok else None, None, None, only_collect=True)
        finally:
            if json.dumps(self.store.trades, sort_keys=True) != before:
                self.store.save()

    def _hold_review(self, st: dict, t: dict, now: pd.Timestamp, px=None) -> None:
        """Phase 6: shortly before a trade's holding limit, one more reason to ask the advisor. One per period (fixed id)."""
        if self.hold is None or self.decider is None:
            return
        try:
            due = self.hold.review_due(t, now, px)
        except Exception as e:  # noqa: BLE001   (no review = no extension: the trade is closed at its limit as always)
            self._warn(f"holding-time review failed ({type(e).__name__})")
            return
        if due:
            self._event(st, f"{st['id']}:HOLD:{due['n']}", "hold_review", "clock", now, **{k: v for k, v in due.items() if k != "n"}, period=due["n"])

    # ====================================================================== a trade is seen
    def _adopt(self, t: dict, now: pd.Timestamp) -> None:
        st = self.store.trades.get(t["id"])
        if st is not None:
            st["closed"] = None
            if st.get("sl0") is None:
                st["sl0"] = t["sl"]
            return
        fill = _ts(t["fill_time"])
        late = (now - fill).total_seconds() > FRESH_SECONDS
        st = dict(id=t["id"], key=t["key"], coin=t["coin"], dir=t["dir"], entry_price=t["entry_price"], fill_time=_iso(fill), sl0=t["sl"],
                  first_seen=_iso(now), closed=None,
                  best_observed=None, best_observed_at=None, max_profit_observed=None, bests=[],
                  candle_extreme=None, candle_extreme_at=None, minute_done=_iso(fill.floor("1min")), hour_done=None,
                  milestones={}, pending=[], seen=[], seq=1, last_trigger_at=None, to_decide=[],
                  swing=0, pullback_fired=-1, near_stop_fired=None, stop_ref=None, vol_high=False,
                  rebuilt=late,                                             # best price before `first_seen` comes from candles, not from watching
                  unknown_history=late and self.store.log_missing,          # both record files were gone: what was recorded earlier is unknown
                  candle_gap=False)
        self.store.trades[t["id"]] = st
        self._from_log(st)
        if st["unknown_history"]:
            text = (f"{t['key']} ({t['id']}): no earlier record of this trade exists ({'manage.json and ' if self.store.state_lost else ''}triggers.jsonl "
                    "missing). Milestones found now are labelled '" + RECOVERED + "' and are evaluated once more. Exactly-once cannot be promised for them.")
            self._warn(text)
            self.store.append(dict(id=f"{t['id']}:N:recovered", kind="note", trade=t["id"], key=t["key"], time=_iso(now), label=RECOVERED, text=text))
        elif late:
            self._warn(f"{t['key']} ({t['id']}): tracking was rebuilt. Milestones come from the trigger log; the best price before "
                       f"{st['first_seen']} comes from 1-minute candles and is approximate.")

    def _from_log(self, st: dict) -> None:
        """Bring a trade's state up to what the trigger log proves: logged milestones, and triggers already written."""
        tid = st["id"]
        st.setdefault("to_decide", [])
        st.setdefault("stop_ref", None)
        triggers = self.store.records(tid, "trigger")
        told = self._told[tid] = {r.get("id") for g in triggers for r in g.get("reasons", [])}
        for rec in self.store.records(tid, "milestone"):
            k, cur = rec.get("milestone"), None
            cur = st["milestones"].get(k)
            if cur is None:
                cur = st["milestones"][k] = {x: rec[x] for x in ("evidence", "at", "price", "profit", "candle", "label") if x in rec}
                if rec["id"] not in told and all(p["id"] != rec["id"] for p in st["pending"]):
                    st["pending"].append(self._milestone_reason(rec["id"], k, cur))        # logged, but no trigger carried it yet
            cur["state"] = "logged"
            later = self.store.logged.get(rec["id"] + ":observed")
            if later and not cur.get("observed_later"):
                cur["observed_later"] = later.get("observed_later")
        while (rec := self.store.logged.get(f"{tid}:T{st['seq']}")) is not None:      # written just before a crash, or before the state was lost
            done = {r.get("id") for r in rec.get("reasons", [])}
            st["pending"] = [p for p in st["pending"] if p["id"] not in done]
            st["seen"] = (st["seen"] + [i for i in done if i and i not in st["seen"]])[-400:]
            st["last_trigger_at"] = max(filter(None, [st["last_trigger_at"], rec.get("time")]))
            st["seq"] += 1
        if self.decider is not None:
            # what the two logs prove is still owed: a trigger without a result, or one whose only attempt failed for a technical reason
            st["to_decide"] = [q for q in st["to_decide"] if self.decider.next_attempt(q["trigger"]) == q["attempt"]]
            for g in triggers:
                n = self.decider.next_attempt(g["id"])
                if n is None or any(q["trigger"] == g["id"] for q in st["to_decide"]):
                    continue
                failed = self.decider.attempts(g["id"])
                wait = None if not failed else (_ts(failed[-1]["time"]) + pd.Timedelta(minutes=self.cfg.cooldown_minutes)).isoformat()
                st["to_decide"].append(dict(trigger=g["id"], attempt=n, not_before=wait, reasons=g.get("reasons", [])))

    # ====================================================================== observed prices (every 20 seconds)
    def _pullback_limit(self, ind: dict) -> float:
        if ind.get("ready") and ind.get("atr_pct"):
            return max(self.cfg.pullback_min, self.cfg.pullback_atr * ind["atr_pct"])
        return self.cfg.pullback_without_atr

    def _observe(self, st: dict, t: dict, now: pd.Timestamp, px, ind: dict) -> None:
        if px is None or not px > 0:
            return
        d, entry, px = st["dir"], st["entry_price"], float(px)
        profit = d * (px / entry - 1)
        if st["best_observed"] is None or d * (px - st["best_observed"]) > 0:
            st.update(best_observed=px, best_observed_at=_iso(now), swing=st["swing"] + 1, bests=(st["bests"] + [[_iso(now), px]])[-30:])
        st["max_profit_observed"] = _r(max(profit, st["max_profit_observed"] if st["max_profit_observed"] is not None else profit))
        for m in self.cfg.milestones:
            if profit >= m:
                self._milestone(st, m, "observed", now, recovered=st["unknown_history"] and _iso(now) == st["first_seen"],
                                price=px, profit=_r(profit, 6))
        back = d * (st["best_observed"] - px) / st["best_observed"]
        if back >= self._pullback_limit(ind) and st["pullback_fired"] < st["swing"]:
            st["pullback_fired"] = st["swing"]
            self._event(st, f"{st['id']}:PULLBACK:{st['swing']}", "sharp_pullback", "observed", now, best_price=st["best_observed"], price=px,
                        pullback=_r(back, 6), limit=_r(self._pullback_limit(ind), 6))
        self._near_stop(st, t, px, "observed", now)
        self._near_target(st, t, px, now)

    def _near_target(self, st: dict, t: dict, px: float, at) -> None:
        """The price has covered most of the way to the take-profit: ask once per take-profit, BEFORE it is reached. HOLD = the
        move is still healthy: the bot sets both prices anew from the price of that moment (executor.levels). EXIT = close now. Without an
        answer the bot takes the profit at the take-profit.
        Only prices the program really saw count: the take-profit itself is watched on the live price alone. The way is measured from where
        the price was when this take-profit was first seen (for the one the trade was opened with: from the fill price)."""
        tp = t.get("tp")
        if tp is None:
            return
        ref = st.get("target_ref")
        if ref is None or ref["target"] != tp:
            ref = st["target_ref"] = dict(target=tp, price=st["entry_price"] if ref is None else px, at=_iso(at))
        room, left = st["dir"] * (tp - ref["price"]), st["dir"] * (tp - px)
        if room > 0 and left <= self.cfg.target_distance_left * room:
            self._event(st, f"{st['id']}:NEARTP:{tp:g}", "near_target", "observed", at, take_profit=tp, price=px,
                        distance_left=_r(left / st["entry_price"], 6), distance_when_set=_r(room / st["entry_price"], 6))

    def _near_stop(self, st: dict, t: dict, px: float, evidence: str, at, **more) -> None:
        """Measured against the stop that is CONFIRMED on Binance now, never against a stop the trade no longer has. Each new confirmed
        stop starts a new measurement: the room is the distance from the price at that moment to that stop (for the stop the trade was
        opened with: from the fill price). Without a confirmed stop nothing is measured."""
        sl = confirmed_stop(t)
        if sl is None:
            return
        ref = st["stop_ref"]
        if ref is None or ref["stop"] != sl:
            if evidence != "observed":                           # a candle cannot say where the price was when this stop was confirmed
                return
            first = st.get("sl0") == sl and ref is None
            ref = st["stop_ref"] = dict(stop=sl, price=st["entry_price"] if first else px, at=st["fill_time"] if first else _iso(at))
        if st["near_stop_fired"] == sl or (evidence != "observed" and _ts(at) < _ts(ref["at"])):     # a minute from before this stop does not count
            return
        room, left = st["dir"] * (ref["price"] - sl), st["dir"] * (px - sl)
        if room > 0 and left <= self.cfg.stop_distance_left * room:
            st["near_stop_fired"] = sl
            self._event(st, f"{st['id']}:NEARSTOP:{sl:g}", "near_stop", evidence, at, stop=sl, distance_left=_r(left / st["entry_price"], 6),
                        distance_when_confirmed=_r(room / st["entry_price"], 6), stop_confirmed_at=ref["at"], **more)

    # ====================================================================== demo 1-minute candles ("possible")
    def _minute_candles(self, now: pd.Timestamp, trades: list[dict]) -> dict:
        """coin -> completed 1-minute candles not processed yet. A failure or a slow answer skips the rest of this cycle's check;
        the same candles are asked for again next time, so nothing is lost."""
        out: dict = {}
        if not (self.cfg.minute_candles and self.fetch):
            return out
        start: dict = {}
        for t in trades:
            done = _ts(self.store.trades[t["id"]]["minute_done"])
            start[t["coin"]] = min(done, start.get(t["coin"], done))
        t0, err = time.monotonic(), ""
        for coin, done in start.items():
            if done + 2 * MINUTE > now:                      # the next candle has not closed yet
                continue
            if time.monotonic() - t0 > self.cfg.minute_timeout_seconds:
                err = "1-minute candle check ran out of time; the rest is skipped this cycle"
                break
            try:
                out[coin] = self.fetch(coin, done + MINUTE, now)
            except Exception as e:  # noqa: BLE001
                err = redact(f"1-minute candles {coin}: {type(e).__name__}: {e}")[:200]
                break
        if err and err != self.minute_error:
            log.warning(err)
        self.minute_error = err
        return out

    def _from_candles(self, st: dict, t: dict, df, ind: dict) -> None:
        if df is None or not len(df):
            return
        d, entry, done, first_seen = st["dir"], st["entry_price"], _ts(st["minute_done"]), _ts(st["first_seen"])
        rows = df[df.index > done]                              # every candle once; the minute of the fill itself is never used
        if not len(rows):
            return
        if rows.index[0] > done + MINUTE and not st["candle_gap"]:
            st["candle_gap"] = True
            self._warn(f"{st['key']} ({st['id']}): 1-minute candles are missing between {(done + MINUTE).isoformat()} and "
                       f"{rows.index[0].isoformat()}. What happened in that time is unknown.")
        limit = self._pullback_limit(ind)
        for when, row in rows.iterrows():
            good, bad = (row["high"], row["low"]) if d > 0 else (row["low"], row["high"])
            good, bad, at = float(good), float(bad), when.isoformat()
            history = st["rebuilt"] and when < first_seen       # this minute passed before the manager was watching the trade
            for m in self.cfg.milestones:
                if d * (good - entry * (1 + d * m)) >= 0:
                    self._milestone(st, m, "possible", when, recovered=st["unknown_history"] and history,
                                    candle={"time": at, "high" if d > 0 else "low": good})
            # the best price BEFORE this candle opened. A best price seen while the candle was running does not count: nobody knows
            # whether the candle's low came before or after it. The same holds for the candle's own high and low.
            ref = [b for a, b in st["bests"] if _ts(a) <= when][-1:] + [x for x in (st["candle_extreme"],) if x is not None]
            ref, fired = (None if not ref else max(ref) if d > 0 else min(ref)), False
            if ref is not None and not history:
                back = d * (ref - bad) / ref
                if back >= limit and st["pullback_fired"] < st["swing"]:
                    fired = True
                    self._event(st, f"{st['id']}:PULLBACK:{st['swing']}", "sharp_pullback", "possible", when, best_price=ref,
                                candle={"time": at, "low" if d > 0 else "high": bad}, limit=_r(limit, 6), note=CANDLE_NOTE)
            if not history:
                self._near_stop(st, t, bad, "possible", when, candle={"time": at, "low" if d > 0 else "high": bad}, note=CANDLE_NOTE)
            if st["candle_extreme"] is None or d * (good - st["candle_extreme"]) > 0:
                st.update(candle_extreme=good, candle_extreme_at=at)
                if ref is None or d * (good - ref) > 0:
                    st["swing"] += 1
            if fired:
                st["pullback_fired"] = st["swing"]              # a high in the very candle that made the pullback is not a new best price to fall from
            st["minute_done"] = at

    # ====================================================================== completed 1-hour candles ("indicator")
    def _hourly(self, st: dict, t: dict, ind: dict) -> None:
        if not ind.get("ready") or st["hour_done"] == ind["candle"]:
            return
        st["hour_done"] = candle = ind["candle"]                 # each completed candle is judged once per trade
        opened, fill, d, tid = _ts(candle), _ts(st["fill_time"]), st["dir"], st["id"]
        if opened + mi.HOUR <= fill:                             # closed before the trade existed
            return
        against = mi.momentum_against(ind, d)
        if len(against) >= self.cfg.momentum_needed:
            self._event(st, f"{tid}:MOMENTUM:{candle}", "momentum_weakening", "indicator", opened + mi.HOUR, candle=candle, conditions=against,
                        adx_context=dict(adx=ind["adx"], trend=ind["adx_trend"]))
        high = ind["atr_vs_average"] is not None and ind["atr_vs_average"] >= self.cfg.atr_spike
        if high and not st["vol_high"]:
            self._event(st, f"{tid}:VOLATILITY:{candle}", "unusual_volatility", "indicator", opened + mi.HOUR, candle=candle,
                        atr_vs_average=ind["atr_vs_average"], limit=self.cfg.atr_spike)
        st["vol_high"] = bool(high)
        if opened >= fill and d * ind["candle_move"] <= -self.cfg.adverse_atr * ind["atr_pct"]:      # a candle that began before the fill is not judged
            self._event(st, f"{tid}:ADVERSE:{candle}", "sharp_adverse_move", "indicator", opened + mi.HOUR, candle=candle,
                        candle_move=ind["candle_move"], atr_pct=ind["atr_pct"])

    # ====================================================================== recording
    def _event(self, st: dict, eid: str, kind: str, evidence: str, at, **detail) -> None:
        # an id is used once. Exact: every id a written trigger carried (from the log, however long ago) and every id still waiting.
        # `seen` covers the short time before a trigger is written, and the case that the log itself was lost.
        if eid in self._told.get(st["id"], ()) or any(p["id"] == eid for p in st["pending"]) or eid in st["seen"]:
            return
        st["seen"] = (st["seen"] + [eid])[-400:]
        st["pending"].append(dict(id=eid, type=kind, evidence=evidence, at=_iso(at), **detail))

    @staticmethod
    def _milestone_reason(mid: str, k: str, m: dict) -> dict:
        return {x: v for x, v in dict(id=mid, type="milestone", milestone=k, evidence=m.get("evidence"), at=m.get("at"), label=m.get("label")).items()
                if v is not None}

    def _milestone(self, st: dict, m: float, evidence: str, at, recovered: bool = False, **detail) -> None:
        k, mid = _mkey(m), f"{st['id']}:{_mkey(m)}"
        cur = st["milestones"].get(k)
        if cur is None:
            cur = st["milestones"][k] = dict(state="pending", evidence=evidence, at=_iso(at), **detail)
            if recovered:
                cur["label"] = RECOVERED
            st["pending"].append(self._milestone_reason(mid, k, cur))
        elif cur["evidence"] == "possible" and evidence == "observed" and not cur.get("observed_later"):
            # the record stays "possible": that is how it was found. The later sighting is added next to it, not instead of it.
            cur["observed_later"] = dict(at=_iso(at), **detail)

    def _write_milestones(self, st: dict, t: dict) -> None:
        """Step 1: 'reached, not logged' is saved. Step 2: the log line with its fixed id. Step 3: 'logged' (saved at the end of the cycle).
        A crash between any two steps is settled at the next start by comparing with the ids in the log."""
        todo = [k for k, m in st["milestones"].items() if m["state"] == "pending"]
        if todo:
            self.store.save()
        for k in todo:
            m, mid = st["milestones"][k], f"{st['id']}:{k}"
            rec = dict(id=mid, kind="milestone", trade=st["id"], key=st["key"], coin=st["coin"], side="long" if st["dir"] > 0 else "short",
                       milestone=k, **{x: v for x, v in m.items() if x not in ("state", "observed_later")})
            if m["evidence"] == "possible":
                rec["note"] = CANDLE_NOTE
            self.store.append(rec)
            m["state"] = "logged"
        for k, m in st["milestones"].items():
            if m.get("observed_later") and f"{st['id']}:{k}:observed" not in self.store.logged:
                self.store.append(dict(id=f"{st['id']}:{k}:observed", kind="note", trade=st["id"], key=st["key"], milestone=k, time=m["observed_later"]["at"],
                                       observed_later=m["observed_later"],
                                       text="this milestone was first found by a 1-minute candle (possible); the demo price was now also observed there"))

    def _emit(self, st: dict, t: dict, now: pd.Timestamp, px, ind: dict, df) -> None:
        """One combined trigger for everything that is waiting. During the cooldown it keeps waiting; it is never dropped."""
        if not st["pending"]:
            return
        last = st["last_trigger_at"]
        if last is not None and (now - _ts(last)).total_seconds() < self.cfg.cooldown_minutes * 60:
            return
        rec = dict(id=f"{st['id']}:T{st['seq']}", kind="trigger", trade=st["id"], key=st["key"], seq=st["seq"], time=_iso(now),
                   action="none (Phase 3 only records)", reasons=list(st["pending"]), picture=self._picture(st, t, now, px, ind, df))
        self.store.append(rec)
        self.last_trigger = dict(id=rec["id"], time=rec["time"], key=st["key"], reasons=[r["type"] for r in rec["reasons"]])
        st["seen"] = (st["seen"] + [r["id"] for r in rec["reasons"] if r["id"] not in st["seen"]])[-400:]
        self._told.setdefault(st["id"], set()).update(r["id"] for r in rec["reasons"])
        if self.decider is not None:
            st["to_decide"].append(dict(trigger=rec["id"], attempt=1, not_before=None, reasons=rec["reasons"]))
        st.update(pending=[], seq=st["seq"] + 1, last_trigger_at=rec["time"])

    def _decide(self, st: dict, t: dict, now: pd.Timestamp, px, ind: dict | None, df, only_collect: bool = False) -> None:
        """Phases 4 and 5: let the (mock) advisor answer what is owed and RECORD the checked result. Nothing is done with the result here
        or anywhere else: no stop is moved, no trade is closed. The question goes to a side worker; this loop never waits for it longer
        than `inline_wait_seconds` and otherwise looks for the answer in a later cycle. A technical failure is tried once more after the
        cooldown, under the same trigger id; a rejected answer is not. One question per trade at a time."""
        if self.decider is None or not st["to_decide"]:
            return
        seen = px is not None and px > 0
        args = dict(now=now, hours_held=(now - _ts(st["fill_time"])).total_seconds() / 3600)
        try:
            waiting = self.decider.waiting_for(t["id"])
            if waiting is not None:                                  # asked in an earlier cycle: is the answer there?
                q = next((q for q in st["to_decide"] if q["trigger"] == waiting), None)
                rec = self.decider.collect(waiting, trade=t, trade_open=True, stop_now=confirmed_stop(t), price_now=float(px) if seen else None, **args)
            elif only_collect:
                return
            else:
                ready = [q for q in st["to_decide"] if q["not_before"] is None or now >= _ts(q["not_before"])]
                if not ready:
                    return
                q = ready[0]
                first = [x for x in ready if x["attempt"] == 1]
                if q["attempt"] == 1 and len(first) > 1:
                    # several triggers of this trade are owed at once (the advisor was slow, paused or busy): ONE question, about the
                    # newest, carrying every reason. The older ones are recorded as combined into it, and are not asked about.
                    q, seen_ids = first[-1], set()
                    for x in first[:-1]:
                        self.decider.skip(trigger=x["trigger"], attempt=1, trade=t, reasons=x["reasons"], now=now, stop=confirmed_stop(t),
                                          code="merged", why=f"combined into the newer question {q['trigger']}; not asked on its own")
                        st["to_decide"].remove(x)
                    q["reasons"] = [r for x in first for r in x["reasons"] if not (r.get("id") in seen_ids or seen_ids.add(r.get("id")))]
                rec = self.decider.evaluate(trigger=q["trigger"], attempt=q["attempt"], trade=t, reasons=q["reasons"],
                                            picture=dict(self._picture(st, t, now, px, ind, df), context=self._context(t, now)),
                                            stop=confirmed_stop(t), price=float(px) if seen else None, **args)
            self.decider.error = ""
        except Exception as e:  # noqa: BLE001   (the recorder of decisions broke: tracking and triggers go on, the question stays owed)
            self.decider.error = redact(f"{type(e).__name__}: {e}")[:200]
            self._warn(f"decision recording failed ({type(e).__name__})")
            return
        if rec is None or q is None:                                 # still with the advisor, or held back: it stays owed
            return
        # the result is in the decision log already. Only now is the list of what is owed brought up to it (and saved with the state).
        st["to_decide"].remove(q)
        if self.decider.next_attempt(q["trigger"]) == rec["attempt"] + 1 and rec["outcome"] == "failed":
            st["to_decide"].append(dict(q, attempt=rec["attempt"] + 1, not_before=(now + pd.Timedelta(minutes=self.cfg.cooldown_minutes)).isoformat()))

    def _answers_for_closed_trades(self, now: pd.Timestamp, live: set) -> None:
        """A question may still be with the advisor when its trade closes. Its answer is recorded as what it is (too late), never used."""
        if self.decider is None:
            return
        for trigger, fl in list(self.decider.flights.items()):
            if fl.trade["id"] in live:
                continue
            try:
                self.decider.collect(trigger, now=now, trade=None, trade_open=False, stop_now=None, price_now=None,
                                     hours_held=(now - _ts(fl.trade["fill_time"])).total_seconds() / 3600)
            except Exception as e:  # noqa: BLE001
                self.decider.error = redact(f"{type(e).__name__}: {e}")[:200]

    def _context(self, t: dict, now: pd.Timestamp) -> dict:
        """What the bot knows beyond this one trade (context.py), for a QUESTION only: it is not kept in the trigger record. Never raises."""
        if self.context_of is None:
            return dict(unknown="not given by the loop")
        try:
            return self.context_of(t, now)
        except Exception as e:  # noqa: BLE001   (the question goes out without it, and says so)
            self._warn(f"the wider picture for a question failed ({type(e).__name__})")
            return dict(unknown=f"could not be worked out ({type(e).__name__})")

    def _picture(self, st: dict, t: dict, now: pd.Timestamp, px, ind: dict, df) -> dict:
        d, entry, best, sl, stop = st["dir"], st["entry_price"], st["best_observed"], t.get("sl"), confirmed_stop(t)
        seen = px is not None and px > 0
        return dict(
            position=dict(trade=st["id"], strategy_coin=st["key"], side="long" if d > 0 else "short", qty=t.get("qty"), entry_price=entry,
                          fill_time=st["fill_time"], hours_held=_r((now - _ts(st["fill_time"])).total_seconds() / 3600, 3),
                          stop=stop, stop_confirmed=stop is not None, stop_recorded=sl, stop_at_entry=st["sl0"], take_profit=t.get("tp")),
            observed=dict(source="Binance DEMO mark price, 20-second checks",
                          price=float(px) if seen else None, profit=_r(d * (px / entry - 1), 6) if seen else None,
                          best_price=best, best_price_at=st["best_observed_at"], max_profit=st["max_profit_observed"],
                          pullback_from_best=_r(d * (best - px) / best, 6) if seen and best else None,
                          distance_to_stop=_r(d * (px - stop) / px, 6) if seen and stop is not None else None,       # to the CONFIRMED stop only
                          distance_to_take_profit=_r(d * (t["tp"] - px) / px, 6) if seen and t.get("tp") is not None else None,
                          watched_since=st["first_seen"] if st["rebuilt"] else st["fill_time"]),
            possible=dict(source="completed Binance DEMO 1-minute mark-price candles", note=CANDLE_NOTE,
                          extreme_price=st["candle_extreme"], extreme_candle=st["candle_extreme_at"], read_up_to=st["minute_done"],
                          history_incomplete=bool(st["candle_gap"])),
            milestones={k: {x: v for x, v in m.items() if x != "state"} for k, m in st["milestones"].items()},
            indicators=ind,
            recent_candles=dict(source="production 1h candles (time, open, high, low, close, volume); for context, never a demo trade price",
                                rows=mi.recent_candles(df, now, self.cfg.recent_candles) if ind.get("ready") else []),
            rebuilt=bool(st["rebuilt"]), label=RECOVERED if st["unknown_history"] else None,
        )

    # ====================================================================== dashboard
    def view(self) -> dict:
        rows = [dict(key=st["key"], trade=tid, best_observed=st["best_observed"], max_profit_observed=st["max_profit_observed"],
                     candle_extreme=st["candle_extreme"], milestones={k: m.get("evidence") for k, m in st["milestones"].items()},
                     waiting=len(st["pending"]), triggers=st["seq"] - 1, rebuilt=bool(st["rebuilt"]))
                for tid, st in self.store.trades.items() if not st.get("closed")]
        return dict(enabled=self.cfg.enabled, log_only=True, trades=rows, warnings=list(self.warnings), minute_candles_error=self.minute_error,
                    last_trigger=self.last_trigger, ai=dict(mode="off") if self.decider is None else self.decider.view(),
                    **({} if self.hold is None else dict(hold=self.hold.view())))
