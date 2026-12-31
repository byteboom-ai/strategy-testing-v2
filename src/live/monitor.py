"""Ties it together: live feed -> strategy signals -> paper book -> a small snapshot for the dashboard."""
from __future__ import annotations

import dataclasses
import logging
import threading
import time

import numpy as np
import pandas as pd

from ..strategies import variants
from ..config import ExecConfig
from ..indicators import atr
from .book import Book, Signal
from . import activity as activity_mod
from . import results as results_mod
from .desk import Desk
from .explain import GRADE_RULE, STRENGTH_RULE
from .demo import usdt_numbers
from .executor import load_arm, unfinished_trades
from .feed import STEP, LiveFeed, last_boundary
from .settings import LiveSettings
from .signals import input_problem
from .venue import DEMO, VenuePrices

log = logging.getLogger("live.monitor")
AI_LOOK_SECONDS = 1.0              # while an answer of the advisor is awaited, look for it this often between two cycles
WATCH_LOOK_SECONDS = 5.0           # while a trade has no stop-loss on Binance, it is looked at this often between two cycles


def _fmt_hold(hours: float) -> str:
    m = int(round(hours * 60))
    return f"{m // 60}h {m % 60:02d}m"


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


class Monitor:
    def __init__(self, settings: LiveSettings, feed: LiveFeed | None = None, book: Book | None = None, strategy_list=None,
                 clock=None, demo=None, dryrun=None, safety=None, executor=None, demo_market=None, startup=None, manager=None,
                 actor=None, hold=None, clock_watch=None, run_token=None):
        self.s = settings
        self.run_token = run_token                # this program's note in RUNNING.json (instance.py); None = no note is kept (tests, --once)
        self.displaced = ""                       # set when another program took the trade records over: then this one sends nothing more
        self._beats = 0
        self.executor = executor                  # DemoExecutor (real DEMO orders) or None (the default)
        self.manager = manager                    # triggers.Manager (tracking, triggers, and the advisor's recorded answers) or None
        self.actor = actor                        # ai_actions.Actor (Phase 6: acts on a checked decision) or None = decisions are only recorded
        self.hold = hold                          # extension.HoldPolicy (Phase 6: staying past 24 hours) or None = always closed at the limit
        self.clock_watch = clock_watch            # ai_actions.ClockWatch or None; runs on its own thread (server.py)
        self.reconcile_read_mono = None           # stopwatch time at which the exchange reading of the last reconciliation was STARTED
        self.manage_error = ""
        self.demo_market = demo_market            # DemoMarket: the only prices demo trades may use (None = no demo prices, no entries)
        self.startup = startup                    # StartupCheck: until it has passed the executor is not run at all
        self._recovered = False                   # journal settled + first exchange reconciliation done -> entries allowed
        self._reconciled_at = None
        self.safety = safety                      # SafetyGuard (halt file, loss limit, recovery checks) or None
        self.last_reconcile = None
        self.dryrun = dryrun                      # DryRunExecutor (own book + journal; sends nothing) or None
        self.demo = demo                          # read-only DemoAccount (None = not connected, e.g. in tests)
        self.clock = clock or (lambda: pd.Timestamp.now(tz="UTC"))
        self.feed = feed or LiveFeed(clock=self.clock)
        self.cfg = ExecConfig()
        self.book = book or Book(self.cfg, settings.state_dir / "live_state.json", settings.reference_capital,
                                 settings.enter_existing_signals)
        self.strategies = strategy_list if strategy_list is not None else variants.active(getattr(settings, "shorts", ()))     # () = strategies.get()
        self._raw: dict[int, dict] = {}            # sid -> latest signal row (recomputed when new data arrives)
        self._raw_version = -1
        self._snap: dict = {}
        self._lock = threading.Lock()
        self.last_cycle_error = ""
        self.last_open_rows: list[dict] = []
        self._backtest = None
        self._desk, self._history = Desk(self), []       # per-trade detail for the dashboard (display only)
        self._activity = activity_mod.build()            # the activity log of the dashboard (display only)
        self._unmanaged = unfinished_trades(settings.state_dir / "demo_exec") if executor is None else []      # open demo trades nobody manages

    # ------------------------------------------------------------------ per-strategy results (display only)
    def results_view(self, open_rows=None) -> dict:
        """Live results per strategy next to the backtest. Demo fills when demo execution is on, otherwise the paper book."""
        if self._backtest is None:
            self._backtest = results_mod.load_backtest()
        if self.executor is not None:
            trades, source = self.executor.effective_trades(), "Binance demo account (real fills, real fees)"
        else:
            trades, source = self.book.closed, "Paper book (simulated; costs estimated)"
        names = {st.id: st.name for st in self.strategies}
        rows = results_mod.strategy_results(trades, self.last_open_rows if open_rows is None else open_rows, names, self._backtest)
        return dict(rows=rows, totals=results_mod.totals(rows), source=source, min_trades=results_mod.MIN_TRADES,
                    skipped=[dict(sid=k, text=v) for k, v in results_mod.SKIPPED.items()],        # (none today)
                    generated=self.clock().isoformat())

    # ------------------------------------------------------------------ signals
    def _compute_raw(self) -> None:
        d = self.feed.data
        raw = {}
        for st in self.strategies:
            try:
                table = st.signals(d)                       # with gaps left as gaps: an unknown answer is not "signal off"
                t = table.fillna(0.0)
                if t.empty:
                    raise ValueError("no signal rows")
                row, when = t.iloc[-1], t.index[-1]
                atrs = {}
                if st.id != 4:
                    for c in row.index:
                        a = atr(d.candles[st.timeframe][c], self.cfg.atr_period)
                        atrs[c] = float(a.get(when, np.nan))
                raw[st.id] = dict(weights={c: float(v) for c, v in row.items()}, time=when, atr=atrs, error="", table=table,
                                  problem=self._input_problem(st, d, when))
            except Exception as e:  # noqa: BLE001
                raw[st.id] = dict(weights={c: 0.0 for c in st.bases}, time=None, atr={}, error=f"{type(e).__name__}: {e}"[:160], table=None,
                                  problem="the signal could not be calculated")
                log.warning("signals for %s failed: %s", st.name, raw[st.id]["error"])
        self._raw = raw
        self._raw_version = self.feed.version

    @staticmethod
    def _input_problem(st, d, when) -> str:
        try:
            return input_problem(st, d, when)
        except Exception as e:  # noqa: BLE001  (a check that fails is not a pass)
            log.exception("data check for %s failed", st.name)
            return f"the data check failed ({type(e).__name__})"

    def _signals(self, now: pd.Timestamp) -> list[Signal]:
        out = []
        for st in self.strategies:
            r = self._raw.get(st.id)
            if r is None:
                continue
            fresh = (r["time"] is not None and r["time"] + STEP[st.timeframe] == last_boundary(now, st.timeframe)
                     and self.feed.candles_fresh(st.timeframe))
            r["exit_block"] = r["problem"] or ("" if fresh else f"the newest completed {st.timeframe} candle has not arrived")
            out.append(Signal(st.id, st.name, st.timeframe, r["time"] if r["time"] is not None else now, r["weights"], r["atr"], fresh=fresh,
                              carry=st.id == 4, error=r["error"], exit_ok=not r["exit_block"], exit_block=r["exit_block"], table=r["table"],
                              hedge=not getattr(st, "independent_sides", False)))
        return out

    # ------------------------------------------------------------------ one cycle
    def cycle(self) -> None:
        try:
            self.feed.refresh()
            if self.feed.version != self._raw_version:
                self._compute_raw()
            now = self.clock()
            sigs, px = self._signals(now), self.feed.prices.copy()          # (the copy keeps its "production" label)
            c1h, ok = self.feed.data.candles.get("1h", {}), self.feed.prices_fresh()
            self.book.step(now, sigs, px, c1h, prices_ok=ok)
            if self._owner():
                if self.executor is not None:
                    self._executor_cycle(now, sigs, px, ok)
                self._owner() and self._close_all_tick(now)
            if self.dryrun is not None:           # same decisions, separate book: journals the orders that would be sent
                self._safety_tick()
                dsigs = sigs
                if self.safety is not None and self.safety.halted():
                    dsigs = [dataclasses.replace(g, fresh=False) for g in sigs]   # halted: no NEW entries; exits, stop-loss, 4-24h still run
                self.dryrun.step(now, dsigs, px, c1h, prices_ok=ok)
            self.last_cycle_error = ""
        except Exception as e:  # noqa: BLE001   (the loop must survive anything)
            from .settings import redact

            self.last_cycle_error = redact(f"{type(e).__name__}: {e}")[:200]
            log.exception("cycle failed")
        self._manage_tick()
        snap = self.build_snapshot()
        with self._lock:
            self._snap = snap

    def snapshot(self) -> dict:
        with self._lock:
            return self._snap or self.build_snapshot()

    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            self.cycle()
            end = time.monotonic() + self.s.poll_seconds
            watch_at = time.monotonic() + WATCH_LOOK_SECONDS
            while not stop.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    break
                busy, bare = self._ai_busy(), self._watch_busy()
                waits = [left] + ([AI_LOOK_SECONDS] if busy else []) + ([max(watch_at - time.monotonic(), 0.05)] if bare else [])
                stop.wait(min(waits))
                if stop.is_set():
                    break
                if busy:
                    self._ai_look()
                if bare and time.monotonic() >= watch_at:
                    self._watch_look()
                    watch_at = time.monotonic() + WATCH_LOOK_SECONDS

    def _owner(self) -> bool:
        """Is this still the one program that works on the trade records? It renews its note in RUNNING.json, and looks first whether
        another program has written its own note over it (close-all doing the work itself does that when this program gave no sign for
        three minutes). If so, the records on disk are newer than what this program has in memory: from then on it sends no order and
        writes no trade record, and says so until it is started again. A note that cannot be written is not a reason to stop."""
        if self.run_token is None:
            return True
        if self.displaced:
            return False
        try:
            from .instance import mark_running, runner

            m = runner(self.s.state_dir)
            if m is not None and m["token"] != self.run_token and self._beats:
                self.displaced = (f"another Version 2 program ({m['role']}, process {m['pid']}) took over the trade records while this one gave no sign. "
                                  "This program sends no orders and manages no trades any more: stop it and start it again")
                log.critical(self.displaced)
                if self.safety is not None:
                    self.safety.note("displaced", self.displaced)
                return False
            mark_running(self.s.state_dir, "bot", self.run_token)
            self._beats += 1
        except Exception:  # noqa: BLE001
            log.exception("the note in RUNNING.json could not be renewed")
        return True

    def _watch_busy(self) -> bool:
        """Does a trade of ours have no stop-loss on Binance right now (see DemoExecutor.needs_look)? Reads memory only."""
        try:
            if self.displaced:
                return False
            return self.executor is not None and (self.startup is None or self.startup.manages) and self.executor.needs_look()
        except Exception:  # noqa: BLE001
            return False

    def _watch_look(self) -> None:
        """Between two cycles, while a trade has no stop-loss: the executor's own careful steps for stops and unfinished exits, and nothing
        else. No signal is read and no trade is opened here. The cycle is 20 seconds long; without this the 10-second alert could come
        after 30 seconds and the 60-second last resort after 80. Whatever goes wrong is shown and the loop goes on."""
        try:
            if self._owner() and self._startup_ok():
                self.executor.retry_pending(self.clock())
        except Exception as e:  # noqa: BLE001
            from .settings import redact

            self.last_cycle_error = redact(f"{type(e).__name__}: {e}")[:200]
            log.exception("the look at a trade without a stop-loss failed (the next cycle goes on as usual)")

    def reconcile_age(self) -> float | None:
        """Seconds (by the stopwatch) since the exchange reading behind the last reconciliation was started. None = not known."""
        return None if self.reconcile_read_mono is None else time.monotonic() - self.reconcile_read_mono

    def _ai_busy(self) -> bool:
        d = getattr(self.manager, "decider", None)
        return d is not None and bool(d.flights or d.outbox)

    def _ai_look(self) -> None:
        """Between two cycles, while an answer of the advisor is awaited: record it when it is there, and let the actor and the hold
        policy see it. No market data is read and no strategy is run here. Whatever goes wrong is shown and the loop goes on."""
        try:
            from .triggers import trades_from_legs

            mk, now = self.demo_market, self.clock()
            trades = trades_from_legs(self.executor.legs) if self.executor is not None else []
            self.manager.answers(now, trades, self._demo_prices().copy(), mk is not None and mk.prices_fresh())
            self._ai_act(now)
        except Exception as e:  # noqa: BLE001
            from .settings import redact

            self.manage_error = redact(f"{type(e).__name__}: {e}")[:200]
            log.exception("looking for the advisor's answer failed (trading and safety are not affected)")

    def _advisor_context(self, trade: dict, now) -> dict:
        """What the bot knows beyond one trade, for a question to the advisor (context.py). Copies and readings only: nothing in here
        can send, change or halt anything, and it is worked out only when a question is about to be asked."""
        from . import context, explain
        from .triggers import trades_from_legs

        trades = trades_from_legs(self.executor.legs)

        def account() -> dict:
            ex, out = self.executor, dict(open_trades=len(trades), open_exposure_usd=round(self.executor.total_open_notional(), 2))
            arm = load_arm(ex.state_dir)
            out["exposure_cap_usd"] = None if arm is None else arm.max_total_notional
            if self.safety is not None:
                v = self.safety.view()
                out.update(equity_at_start_of_day_usd=v.get("start_equity"), loss_today_pct=v.get("loss_today_pct"),
                           daily_loss_limit_pct=v.get("loss_limit_pct"), halted=bool(v.get("halted")))
            return out

        return context.build(trade, now=now, trades=trades, prices=self._demo_prices().copy(),
                             strategies=self.strategies, reading=self._desk.now_reading, docs=explain.docs,
                             candles_1h=self.feed.data.candles.get("1h", {}), candles_4h=self.feed.data.candles.get("4h", {}),
                             account=account, hold_limit_hours=self.executor.book.cfg.max_hold_hours,
                             atr_average=self.manager.cfg.atr_average_candles)

    def _ai_act(self, now) -> None:
        """Phase 6. The actor checks everything again by itself and uses the executor's existing stop replacement and exit. The hold
        policy can only postpone the time limit. Neither can halt trading, clear a halt or change a safety state."""
        mk = self.demo_market
        if self.displaced:
            return
        if self.actor is not None:
            self.actor.step(now)
        if self.hold is not None:
            self.hold.consider(now, self._demo_prices().copy(), mk is not None and mk.prices_fresh())

    def _demo_prices(self) -> VenuePrices:
        """Prices for everything about a demo trade. Never the production feed: without a demo source there simply are none."""
        return self.demo_market.prices if self.demo_market is not None else VenuePrices(DEMO)

    def _startup_ok(self) -> bool:
        """The account check of this start. Not answered yet, or refused = no executor work of any kind, so nothing is sent.
        'limited' (things on the account that V2 cannot match to its records, while it has open trades): the executor works, opens nothing,
        and does not touch the coins and sides concerned. New trades are halted until a person resumes."""
        st, ex = self.startup, self.executor
        if st is None:
            return True
        e = ((self.demo.state() if self.demo is not None else None) or {}).get("exchange")
        current = bool(e and e.get("ok") and (ex is None or ex.reading_is_current(e)))
        if st.passed:
            if current and ex is not None:
                st.recheck(e)                          # while running: something new that V2 cannot match to its records (two readings in a row)
            if st.passed:
                if ex is not None:
                    ex.entry_block, ex.frozen_sides = "", set()
                return True
        elif st.result.status != "limited" or current:
            st.check(e)                                # (a reading older than our own last order would show a closed trade as unexplained)
        if ex is not None:
            limited, what = st.result.status == "limited", "account check" if st.midrun else "start-up check"
            ex.entry_block = f"the {what} found things on the account that V2 cannot match to its records" if limited else ""
            ex.frozen_sides = set(st.result.frozen) if limited else set()
            if limited and self.safety is not None:
                self.safety.halt(f"{what}: " + st.result.text[:260], "startup")             # (kept as it is when a halt that needs a person exists already)
        return st.manages

    def _executor_cycle(self, now, sigs, signal_px, ok) -> None:
        """Real demo execution. Order: start-up check -> settle unfinished orders -> safety checks -> reconcile with the exchange -> trade.
        signal_px / ok: production prices and whether they are current (needed for new entries); the trades themselves use demo prices.
        New entries are held back until the first reconciliation succeeded, and whenever trading is halted."""
        ex = self.executor
        if not self._startup_ok():
            return
        try:
            if not self._reconciled_at and not getattr(self, "_journal_settled", False):
                ex.resolve_unfinished_orders(now)
                self._journal_settled = True
            else:
                ex.finish_interrupted_entries(now)
            self._safety_tick()
            d = self.demo.state() if self.demo is not None else None
            e = d.get("exchange") if d else None
            if e and e.get("ok") and d.get("checked_at") != self._reconciled_at and ex.reading_is_current(e):
                self.last_reconcile = ex.reconcile_and_repair(e, now)
                self.reconcile_read_mono = e.get("read_started_mono")       # None = its age is unknown, and then nothing acts on a decision
                self.safety.check_reconciliation(self.last_reconcile) if self.safety else None
                self._reconciled_at = d.get("checked_at")
                self._recovered = True
            halted = self.safety is not None and bool(self.safety.halted())
            esigs = [dataclasses.replace(g, fresh=False) for g in sigs] if (halted or not self._recovered or not ok) else sigs
            mk = self.demo_market
            if mk is not None:
                mk.refresh({p["coin"] for p in ex.book.positions.values()})
            ex.step(now, esigs, self._demo_prices(), {} if mk is None else mk.candles, prices_ok=mk is not None and mk.prices_fresh(), signal_prices=signal_px)
            ex.update_funding(now)
        except Exception as e:  # noqa: BLE001  (never let an execution problem kill the loop; stop new entries instead)
            log.exception("executor cycle failed")
            if self.safety is not None:
                self.safety.halt(f"executor error ({type(e).__name__})", "system")

    def _close_all_tick(self, now) -> None:
        """A person's close-all request (scripts/emergency_stop.py close-all), handled by the program that owns the trade records, after the
        regular work of this cycle. New trades are halted first, whatever else turns out to be possible. Without a request: one small
        file is looked for and nothing else happens."""
        from . import close_all as ca

        req = ca.active(self.s.state_dir)
        if req is None:
            return
        try:
            ca.halt(self.safety)
            ex, st = self.executor, self.startup
            if ex is None:
                rep = ca.blocked(f"execution mode is '{self.s.execution_mode}', or Version 2 is not armed and has no open trade on record, so no order can be sent",
                                 self._unmanaged, now)
            elif st is not None and not st.manages:
                rep = ca.blocked("the start-up check allows no orders: " + st.result.text[:300], now=now)
            else:
                ca.step(ex, self.safety, now, self._demo_prices(), carry_on=False)
                rep = ca.survey(ex, ((self.demo.state() if self.demo is not None else None) or {}).get("exchange"), now)
            ca.answer(self.s.state_dir, req, rep, now)
        except Exception as e:  # noqa: BLE001  (shown in the request, tried again next cycle, never kills the loop)
            log.exception("close-all failed")
            ca.answer(self.s.state_dir, req, dict(ca.blocked(f"the program failed while closing ({type(e).__name__}); it tries again at the next cycle", now=now),
                                                  status="working"), now)

    def _manage_tick(self) -> None:
        """Phase 3 tracking and triggers. LOG ONLY, and LAST in the cycle: the safety checks, reconciliation, stop handling and trading of
        this cycle are already done. Whatever goes wrong in here is shown and the loop goes on: it never halts trading, never changes a
        safety state, and has no way to send an order (it is given copies of the trades, prices and candles, nothing else)."""
        if self.manager is None:
            return
        try:
            from .triggers import trades_from_legs

            mk = self.demo_market
            trades = trades_from_legs(self.executor.legs) if self.executor is not None else []
            now = self.clock()
            self.manager.context_of = self._advisor_context          # read only: what a question is told beyond its one trade
            self.manager.step(now, trades, self._demo_prices().copy(), mk is not None and mk.prices_fresh(),
                              self.feed.data.candles.get("1h", {}), self.feed.candles_fresh("1h"))
            self._ai_act(now)
            self.manage_error = ""
        except Exception as e:  # noqa: BLE001
            from .settings import redact

            self.manage_error = redact(f"{type(e).__name__}: {e}")[:200]
            log.exception("trade management failed (log only; trading and safety are not affected)")

    def _safety_tick(self) -> None:
        """Loss limit, margin, connection and reconciliation checks. Reads cached demo-account data only (no network here)."""
        if self.safety is None:
            return
        try:
            d = self.demo.state() if self.demo is not None else None
            if d is None or not self.s.keys_configured:
                return
            self.safety.check_connection(d["trading_ok_at"] if "trading_ok_at" in d else d.get("last_ok_at"))
            nums = usdt_numbers(d.get("futures"))      # USDT settlement balance only; USDC/BTC never count
            if nums:
                equity, available, _ = nums
                self.safety.check_equity(equity)
                self.safety.check_margin(available, equity)
            ex = d.get("exchange")
            if ex and ex.get("ok") and self.dryrun is not None and self.executor is None:
                from .safety import reconcile

                self.last_reconcile = reconcile(self.dryrun.broker.legs, ex, expect_on_exchange=False, now=self.clock())
                self.safety.check_reconciliation(self.last_reconcile)
        except Exception as e:  # noqa: BLE001  (a broken check must be visible, and must not stop the loop)
            log.exception("safety check failed")
            self.safety.halt(f"safety check failed ({type(e).__name__})", "system")

    # ------------------------------------------------------------------ dashboard snapshot
    def _action(self, d: int, pos: dict | None) -> str:
        """The strategy's current signal for one coin: BUY (target long), SELL (target short, or an open long that should
        be closed), HOLD (flat and no position). A target that differs from an open position means "exit it"."""
        if d > 0:
            return "BUY"
        if d < 0:
            return "SELL"
        if pos is not None:
            return "SELL" if pos["dir"] > 0 else "BUY"
        return "HOLD"

    def _eligibility(self, st, coin: str, now) -> str:
        """Why a signal that is ON may or may not become a real Demo order (executor mode only). Display text; it changes nothing."""
        ex, r = self.executor, self._raw.get(st.id) or {}
        if st.id == 4:
            return "cannot trade: Funding Carry has no order path (deferred)"
        if r.get("time") is None:
            return "no signal data"
        closes = r["time"] + STEP[st.timeframe]                         # the moment the signal's candle closed
        nxt = last_boundary(now, st.timeframe) + STEP[st.timeframe]
        started = ex.book.started_at
        if self.safety is not None and self.safety.halted():
            return "blocked: trading is halted (no new entries)"
        if not self._recovered:
            return "waiting: first exchange reconciliation not finished"
        if started and closes < pd.Timestamp(started):
            return (f"OLD signal: its candle closed {closes:%d %b %H:%M} UTC, before the executor started ({pd.Timestamp(started):%d %b %H:%M} UTC); "
                    f"not traded. Earliest entry: candle closing {nxt:%d %b %H:%M} UTC, if still ON")
        if closes != last_boundary(now, st.timeframe) or not self.feed.candles_fresh(st.timeframe):
            return "not fresh: waiting for the next candle"
        return "FRESH and eligible: an order is sent on the next cycle (if armed limits allow)"

    def _strategy_rows(self, now) -> list[dict]:
        rows = []
        real = self.executor is not None and hasattr(self.executor, "legs")
        for st in self.strategies:
            r = self._raw.get(st.id)
            if r is None or r["error"]:
                rows.append(dict(n=st.id, name=st.name, signal="N/A", detail=(r or {}).get("error") or "waiting for data",
                                 exits_paused="" if r is None else r.get("exit_block") or ""))
                continue
            paused = r.get("exit_block") or ""
            acts, notes, elig, paper = [], [], [], []
            for c, w in r["weights"].items():
                d = int(np.sign(w)) if abs(w) > 1e-9 else 0
                ppos = self.book.positions.get(f"{st.id}:{c}")                                  # paper book position (simulated)
                leg = self.executor.legs.get(f"{st.id}:{c}") if real else None                  # real Demo position (executor)
                leg = leg if leg and leg["state"] in ("OPEN", "CLOSING") else None
                pos = ({"dir": leg["dir"], "entry_time": leg["entry_time"]} if leg else None) if real else ppos
                a = self._action(d, pos)
                if real and ppos is not None:
                    paper.append(f"{c} {'long' if ppos['dir'] > 0 else 'short'} {_fmt_hold((now - pd.Timestamp(ppos['entry_time'])).total_seconds() / 3600)}")
                if a == "HOLD":
                    continue
                acts.append((a, c))
                if pos is None:
                    notes.append(f"{c}: " + ("signal ON, no real position" if real else "entering"))
                    if real and d != 0:
                        elig.append(f"{c}: " + self._eligibility(st, c, now))
                else:
                    locked = (self.cfg.min_hold_hours or 0) - (now - pd.Timestamp(pos["entry_time"])).total_seconds() / 3600
                    exiting = pos["dir"] != d
                    notes.append(f"{c}: " + (f"in position, no signal exit ({paused})" if exiting and paused
                                              else f"exit allowed in {_fmt_hold(locked)}" if exiting and locked > 0
                                              else "exiting" if exiting else f"in {'REAL' if real else ''} position {_fmt_hold(-locked + (self.cfg.min_hold_hours or 0))}".replace("  ", " ")))
            kinds = {a for a, _ in acts}
            signal = "HOLD" if not kinds else kinds.pop() if len(kinds) == 1 else "MIXED"
            detail = ", ".join(f"{a} {c}" for a, c in acts) if acts else "no signal, no position"
            rows.append(dict(n=st.id, name=st.name, signal=signal, detail=detail + ("  |  " + "; ".join(notes) if notes else ""),
                             eligibility="; ".join(elig), exits_paused=paused, paper=("paper (simulated, no orders): " + ", ".join(paper)) if paper else ""))
        return rows

    def _close_all_row(self) -> list[dict]:
        """The last close-all request of the past day, if there is one."""
        from . import close_all as ca

        req = ca.read(self.s.state_dir)
        if req is None or req["status"] == "withdrawn" or (self.clock() - pd.Timestamp(req["requested_at"])) > pd.Timedelta(hours=24):
            return []
        text = (req.get("report") or {}).get("text") or "asked for; the program acts at its next cycle"
        status = "connected" if req["status"] == "done" else "partial" if req["status"] in ca.ACTIVE else "blocked"
        return [dict(name="Close-all", status=status, detail=f"asked for at {req['requested_at'][:19]} UTC. {text}"[:400])]

    def _connections(self) -> list[dict]:
        f, s = self.feed, self.s
        age = f.price_age_seconds()
        if f.prices_at is None:
            md = dict(status="down", detail=f.errors.get("prices", "waiting for first prices"))
        elif not f.prices_fresh():
            md = dict(status="delayed", detail=f"last price {int(age)}s ago")
        elif f.errors:
            md = dict(status="delayed", detail="some data sources failing: " + ", ".join(sorted(f.errors)))
        else:
            md = dict(status="connected", detail="live prices and candles")

        if self.demo is not None:
            ds = self.demo.state()
            demo = dict(status=ds["status"], detail=ds["detail"] + (" - demo verified" if ds["demo_verified"] else ""))
        elif not s.keys_configured:
            demo = dict(status="not_connected", detail="API keys not set")
        else:
            demo = dict(status="not_connected", detail="keys found; demo connection not started")
        rows = [dict(name="Binance market data", **md), dict(name="Binance demo account", **demo)]
        if self.startup is not None:
            rows.append(dict(name="Version 2 start-up check", **self.startup.view()))
        if self.displaced:
            rows.append(dict(name="Trade records", status="blocked", detail="STOPPED, no orders of any kind: " + self.displaced))
        if self.demo_market is not None:
            m = self.demo_market
            rows.append(dict(name="Demo prices (for demo trades)", status="connected" if m.prices_fresh() and not m.error else "delayed" if m.prices_at is not None else "not_checked",
                             detail=m.error or ("demo mark prices" if m.prices_at is not None else "waiting for first prices")))
        if self._unmanaged:
            rows.append(dict(name="Open demo trades", status="blocked", detail=f"NOT MANAGED: {len(self._unmanaged)} open trade(s) on record, but execution mode is "
                             f"'{s.execution_mode}'. Only their stop-loss on Binance is active: " + "; ".join(self._unmanaged[:5])))
        if self.executor is not None and hasattr(self.executor, "protection_view"):
            p = self.executor.protection_view()
            bare = "; ".join(f"{b['key']} for {b['seconds']:.0f}s" for b in p["without_stop"])
            history = f"{p['gaps']} time(s) without a stop so far, longest {p['longest_gap_s']:.1f}s" + (f", {p['long_gaps']} longer than {p['alert_after_s']:g}s" if p["long_gaps"] else "")
            rows.append(dict(name="Stop-loss protection", status="blocked" if bare else "connected",
                             detail=(f"NO STOP-LOSS on Binance: {bare}. " if bare else
                                     f"no open trade is without a stop-loss ({p['open_trades']} open). " if p["open_trades"] else "no open trades. ") + history))
        if self.executor is not None and load_arm(s.state_dir) is None:
            rows.append(dict(name="Arming", status="partial", detail="NOT ARMED: no new trades. Open trades are still managed and closed"))
        rows += self._close_all_row()
        if self.safety is not None:
            h = self.safety.halted()
            rec = self.last_reconcile
            if h:
                rows.append(dict(name="Safety checks", status="blocked", detail="HALTED, no new entries: " + str(h.get("reason", ""))[:160]))
            else:
                lt = self.safety.loss_today
                bits = ["no halt", f"daily loss limit {self.safety.loss_limit:.0%}" + ("" if lt is None else f", today {-lt:+.2%}")]
                if rec is not None:
                    bits.append("recovery check OK" if rec.ok else f"recovery check: {sum(1 for x in rec.findings if x.severity != 'info')} finding(s)")
                rows.append(dict(name="Safety checks", status="connected" if (rec is None or rec.ok) else "partial", detail=", ".join(bits)))
        return rows

    def _demo_trading_view(self, px) -> dict | None:
        """Real demo-account numbers for the dashboard when execution is on: equity, P&L, actual open positions and fills."""
        if self.executor is None:
            return None
        ex, arm = self.executor, load_arm(self.s.state_dir)
        d = self.demo.state() if self.demo is not None else None
        nums = usdt_numbers(d.get("futures") if d else None)   # USDT only
        equity, upnl = (nums[0], nums[2]) if nums else (None, None)
        base = arm.baseline_equity if arm else None
        realized = sum(t["net_pnl"] or 0.0 for t in ex.effective_trades())
        recent = [dict(time=t["time"], strategy=t["strategy"], coin=t["coin"], side=t["side"], entry_price=t["entry_price"],
                       exit_price=t["exit_price"], pnl_usd=t["net_pnl"], reason=t["reason"], held=_fmt_hold(t["hold_hours"]))
                  for t in ex.recent_trades()]
        rows = [dict(r, pnl_usd=r["pnl_usd"], held=_fmt_hold(r["held_hours"])) for r in ex.open_rows(px)]
        return dict(open=rows, recent=recent, account=dict(
            source="demo", label="Binance demo futures account (virtual funds)", currency="USDT",
            start_balance=None if base is None else round(base, 2), balance=None if equity is None else round(equity, 2),
            pnl_total=None if (equity is None or base is None) else round(equity - base, 2), pnl_realized=round(realized, 2),
            pnl_unrealized=None if upnl is None else round(upnl, 2)))

    def _real_view(self, px) -> dict | None:
        """Everything needed to check, per real order: did Binance receive it, quantity and price, stop-loss accepted, position on the account.
        Built from the executor's records and the cached read-only exchange read; nothing here sends or changes anything."""
        if self.executor is None or not hasattr(self.executor, "journal"):
            return None
        ex = self.executor
        d = self.demo.state() if self.demo is not None else None
        e = (d or {}).get("exchange") or {}
        xpos = {f"{k[0]}|{k[1]}": v for k, v in (e.get("positions") or {}).items()} if e.get("ok") else None
        xalgo = {a.get("clientAlgoId"): a for a in (e.get("algo") or [])} if e.get("ok") else None
        jr = {r["client_id"]: r for r in ex.journal.records}
        ack = lambda cid: (jr.get(cid) or {})       # noqa: E731
        held: dict[str, float] = {}                 # strategies share one exchange position per coin and side: compare the SUM of their legs
        for leg in ex.legs.values():
            if leg["state"] in ("OPEN", "CLOSING") and leg.get("qty"):
                k = f"{leg['symbol']}|{leg['pside']}"
                held[k] = held.get(k, 0.0) + float(leg.get("remaining") or leg["qty"])
        positions = []
        for leg in ex.legs.values():
            if leg["state"] not in ("OPEN", "CLOSING", "PLANNED") or not leg.get("qty"):
                continue
            ids = leg["ids"]
            xq = None if xpos is None else xpos.get(f"{leg['symbol']}|{leg['pside']}", 0.0)
            sl_on = None if xalgo is None else ids["S"] in xalgo
            positions.append(dict(
                strategy=leg["name"], sid=leg["sid"], coin=leg["coin"], side="long" if leg["dir"] > 0 else "short", state=leg["state"],
                qty=leg["qty"], entry_price=leg.get("entry_price"), notional=None if not leg.get("entry_price") else round(float(leg["qty"]) * leg["entry_price"], 2),
                entry_order_id=leg.get("entry_order_id"), entry_status=ack(ids["E"]).get("status"),
                stop_price=_num(leg.get("sl_price")), stop_id=ids["S"], stop_algo_id=(ack(ids["S"]).get("response") or {}).get("algoId"), stop_status=ack(ids["S"]).get("status"),
                exchange_qty=xq, stop_on_exchange=sl_on, open_qty=leg.get("remaining") or leg["qty"],
                confirmed=None if xpos is None else bool(xq is not None and abs(xq - held.get(f"{leg['symbol']}|{leg['pside']}", 0.0)) < 1e-9 and sl_on),
                alert=leg.get("alert")))
        orders = []
        for r in reversed(ex.journal.records[-40:]):
            rq, rs = r.get("request") or {}, r.get("response") or {}
            orders.append(dict(time=r.get("time"), client_id=r.get("client_id"), strategy=r.get("strategy"), coin=r.get("coin"), kind=r.get("kind"),
                               status=r.get("status"), qty=rq.get("quantity"), trigger=rq.get("triggerPrice"), order_id=rs.get("orderId"),
                               algo_id=rs.get("algoId"), note=(r.get("error") or r.get("reason") or "")[:160]))
        return dict(
            label="REAL Binance Demo orders and positions (what the executor sent and what Binance shows)",
            positions=positions, orders=orders,
            exchange=None if xpos is None else dict(
                checked_at=(d or {}).get("checked_at"),
                positions=[dict(symbol=k.split("|")[0], side=k.split("|")[1], qty=v) for k, v in xpos.items()],
                conditional=sorted(c for c in xalgo if c), open_orders=len(e.get("open_orders") or [])),
            started_at=ex.book.started_at, armed=ex.summary().get("armed"))

    def _paper_view(self, px) -> dict:
        """The simulated book, kept apart from the real positions: it never sends an order."""
        rows = []
        for p in self.book.open_positions():
            v = self.book.view(p, px.get(p["coin"]))
            rows.append(dict(strategy=p["name"], coin=p["coin"], side=p["side"], entry_price=p["entry_price"], current_price=v["price"],
                             pnl_usd=v["upnl_usd"], held=_fmt_hold(v["held_hours"]), entry_time=p["entry_time"]))
        return dict(label="PAPER book (simulated: no orders are sent, costs are estimated)", open=sorted(rows, key=lambda r: r["entry_time"], reverse=True),
                    closed=len(self.book.closed))

    def _ai_view(self) -> dict:
        """What the dashboard says about the AI advisor. Always present, also when it is off, so the page never leaves it unsaid.
        It is read from what this process actually built (decision layer, actor, hold policy), not from what the settings wish for."""
        d = getattr(self.manager, "decider", None)
        cfg = d.cfg if d is not None else self.s.ai
        mode, running = cfg.mode, d is not None
        acts, extends = running and self.actor is not None, running and self.hold is not None
        if mode == "off" and not running:
            status, text = "off", "The AI advisor is off. Stops, strategy exits and the 24-hour close work as always."
        elif not running:
            status, text = "not_running", (f'[ai] mode = "{mode}" is set, but the advisor is NOT running: it needs demo execution '
                                           "(armed) and trade management switched on.")
        elif mode == "mock":
            status, text = "mock", "The MOCK advisor is on: fixed test rules, NOT Claude. Its decisions are only recorded, never carried out."
        elif acts:
            status, text = "acting", "Real Claude is on, and Python ACTS on a decision that passes every check (demo account)."
        else:
            status, text = "records", "Real Claude is on. Its decisions are only RECORDED: no stop is moved and no trade is closed or held longer."
        out = dict(mode=mode, status=status, running=running, acts=acts, extends=extends, text=text, model=None, budget_usd=None, spent_today_usd=None,
                   last_decision=None, paused_until=None, error="")
        if running:
            try:
                v = d.view()
                out.update(model=v.get("model"), budget_usd=v.get("budget_usd"), spent_today_usd=v.get("spent_today_usd"),
                           last_decision=v.get("last_decision"), paused_until=v.get("paused_until"), error=v.get("error") or "")
            except Exception as e:  # noqa: BLE001   (display only)
                out["error"] = f"{type(e).__name__}"
        return out

    def _demo_view(self) -> dict | None:
        """Read-only demo balances for the dashboard (numbers and asset names only)."""
        if self.demo is None:
            return None
        d = self.demo.state()
        return dict(status=d["status"], verified=d["demo_verified"], checked_at=d["checked_at"],
                    spot=d["spot"], futures=d["futures"])

    def _desk_view(self, now, px) -> dict:
        try:
            self._history = self._desk.history()
            rows = self._desk.open_trades(now, px if self.executor is None else self._demo_prices())
            return dict(open=rows, strategies=self._desk.strategies(), history_count=len(self._history),
                        history_version=f"{self.feed.version}:{len(self._history)}", activity_version=self._activity_version(rows),
                        grade_rule=GRADE_RULE, strength_rule=STRENGTH_RULE, error="")
        except Exception as e:  # noqa: BLE001   (a display problem must never stop trading)
            log.exception("trade detail failed")
            return dict(open=[], strategies=[], history_count=0, history_version="", activity_version=activity_mod.version(self._activity), grade_rule=GRADE_RULE, strength_rule=STRENGTH_RULE, error=type(e).__name__)

    def history(self) -> list[dict]:
        return self._history

    def _activity_version(self, open_rows) -> str:
        """Rebuild the activity log from the records the bot already keeps (activity.py reads only; nothing is sent or written)."""
        try:
            e, m = self.executor, self.manager
            book = e.book if e is not None and hasattr(e, "book") else self.book
            decider = getattr(m, "decider", None)
            self._activity = activity_mod.build(
                open_rows=open_rows, history=self._history, orders=list(getattr(getattr(e, "journal", None), "records", None) or ()),
                events=list(getattr(book, "events", None) or ()), triggers=dict(getattr(getattr(m, "store", None), "logged", None) or {}),
                decisions=dict(getattr(getattr(decider, "log", None), "logged", None) or {}),
                actions=dict(getattr(getattr(self.actor, "log", None), "logged", None) or {}), names={st.id: st.name for st in self.strategies})
        except Exception:  # noqa: BLE001   (a display problem must never stop trading: the last log that could be built stays)
            log.exception("activity log failed")
        return activity_mod.version(self._activity)

    def activity(self) -> dict:
        return self._activity

    def candles(self, coin: str, tf: str) -> list[list]:
        """Closed candles already in memory: [open time ms, open, high, low, close]. Never downloads anything."""
        df = self.feed.data.candles.get(tf, {}).get(coin)
        if df is None:
            return []
        return [[int(t.timestamp() * 1000), float(o), float(h), float(lo), float(c)]
                for t, o, h, lo, c in df[["open", "high", "low", "close"]].tail(360).itertuples()]

    def build_snapshot(self) -> dict:
        now = self.clock()
        px = self.feed.prices
        open_rows = []
        for p in self.book.open_positions():
            v = self.book.view(p, px.get(p["coin"]))
            open_rows.append(dict(strategy=p["name"], coin=p["coin"], side=p["side"], entry_price=p["entry_price"],
                                  current_price=v["price"], pnl_usd=v["upnl_usd"], pnl_pct=v["upnl_pct"],
                                  held=_fmt_hold(v["held_hours"]), held_hours=v["held_hours"], entry_time=p["entry_time"]))
        open_rows.sort(key=lambda r: r["entry_time"], reverse=True)
        recent = [dict(time=t["exit_time"], strategy=t["name"], coin=t["coin"], side=t["side"], entry_price=t["entry_price"],
                       exit_price=t["exit_price"], pnl_usd=t.get("net_pnl"), reason=t["reason"], held=_fmt_hold(t["hold_hours"]))
                  for t in reversed(self.book.closed[-25:])]
        realized = sum(t.get("net_pnl") or 0.0 for t in self.book.closed)
        unreal = sum(r["pnl_usd"] or 0.0 for r in open_rows)
        start = self.s.reference_capital * len(self.strategies)
        demo_view = self._demo_trading_view(self._demo_prices())       # demo trades: demo prices only
        if demo_view is not None:
            open_rows, recent = demo_view["open"], demo_view["recent"]
        self.last_open_rows = open_rows
        return dict(
            results=self.results_view(open_rows),
            updated=now.isoformat(), mode=self.s.mode,
            execution=(dict(self.executor.summary(), mode="demo") if self.executor is not None else
                       dict(self.dryrun.summary(), mode="dryrun") if self.dryrun is not None else dict(mode="off")),
            account=(demo_view["account"] if demo_view is not None else
                     dict(source="paper", label="Paper account (shown until the demo account is connected)",
                          start_balance=round(start, 2), balance=round(start + realized + unreal, 2),
                          pnl_total=round(realized + unreal, 2), pnl_realized=round(realized, 2), pnl_unrealized=round(unreal, 2),
                          currency="USDT")),
            connections=self._connections(), demo=self._demo_view(), ai=self._ai_view(),
            safety=None if self.safety is None else self.safety.view(self.last_reconcile),
            manage=None if self.manager is None else dict(self.manager.view(), error=self.manage_error,
                                                          **({} if self.actor is None else dict(actions=self.actor.view()))),
            real=self._real_view(px), paper=self._paper_view(px),
            strategies=self._strategy_rows(now), skipped=[],             # in the set but switched off: none (News trading was archived, it is not in the set)
            open_trades=open_rows, recent_trades=recent, desk=self._desk_view(now, px), prices=dict(px),
            min_hold=self.cfg.min_hold_hours, max_hold=self.cfg.max_hold_hours, poll_seconds=self.s.poll_seconds,
            demo_max_hold=None if self.executor is None else getattr(getattr(getattr(self.executor, "book", None), "cfg", None), "max_hold_hours", self.cfg.max_hold_hours),
            shorts=[st.id for st in self.strategies if getattr(st, "shorts", False)],      # strategy numbers that may also sell short (owner switch; empty = none)
            error=self.displaced or self.last_cycle_error or (self.startup.view()["detail"] if self.startup is not None and self.startup.result.status in ("refused", "limited") else ""),
        )
