# Strategy Lab: 10 crypto strategies, backtest, then Binance demo trading

Steps 1-5 are done in this folder. Step 6 (live demo runner) comes next.

**Current setup:** historical data comes from **Binance** (public API, no key). The backtest covers the **previous 6 months
(180 days)**. **Nine strategies are active** (numbers 1-4 and 6-10). Number 5, News Trading, is archived: it has no usable news data and
was never validated. Its code is kept in `src/strategies/archive/` and is not part of anything that runs or reports.

## Run it (on your own computer, it needs internet)

```bash
pip install -r requirements.txt
python scripts/download_data.py        # Step 1: Binance 1d/4h/1h candles, spot 1h (BTC/ETH), funding; Fear & Greed, MVRV -> data/
python scripts/validate_data.py        # Step 1b: checks coverage, gaps, alignment, funding; says which strategies are READY
python scripts/run_backtest.py         # Step 5: previous 6 months (180 days), strategies 1-4 and 6-10 -> results/
python scripts/run_backtest.py --only 1,2,3,4
python scripts/run_backtest.py --pct-stops --sl 0.02 --tp 0.04   # fixed % SL/TP instead of ATR
```

Code check without internet (fake data, results are meaningless):

```bash
STRAT_DATA_DIR=/tmp/synth python scripts/make_synthetic.py
STRAT_DATA_DIR=/tmp/synth python -m pytest -q      # engine, 4-24h holding rule, funding carry, no look-ahead per strategy
```

## Where things are

| Step | What | File |
|---|---|---|
| 1 | Data download and loading | `src/data_loader.py`, `scripts/download_data.py` |
| 2 | Backtest engine: 1h execution, fees, slippage, SL/TP, 4-24h holding rule | `src/engine.py`, `src/carry_engine.py` (funding carry), `src/config.py` (`ExecConfig`) |
| 3 | Strategies 1-4 | `src/strategies/s01..s04` |
| 4 | Strategies 6-10 (5, News Trading, is archived) | `src/strategies/s06..s10`, `src/strategies/archive/s05_news.py` |
| 5 | Backtest runner and results table | `scripts/run_backtest.py` -> `results/` |
| 6 | Binance demo-trading runner (live dashboard is built; orders come next) | next |

All SL/TP and holding-time settings live in `ExecConfig` in `src/config.py`.

## The SL/TP and 4-24h holding rule

Applies to every active strategy, including Funding Carry.

* **1h execution.** Every strategy keeps its own signal timeframe (1d or 4h) but trades are simulated on 1h
  candles. A signal decided at the close of a signal candle is executed at the open of the first 1h candle after it.
* **Minimum hold 4h.** A signal exit is only allowed 4 hours after the fill, and only if the exit signal
  is still there at that moment (deferred exit). If the signal flips and reverts earlier, nothing happens.
* **Stop-loss and take-profit are active immediately**, from the entry candle (1.5 x ATR / 3 x ATR of the signal
  timeframe, or fixed % with `--pct-stops`). If both are inside one candle, the stop-loss counts first.
* **Maximum hold 24h.** Anything still open 24h after the fill is closed at the close of that 1h candle
  (`reason = time`). If the signal is still on, a new trade opens on the next candle (`reenter_after_time`).
* **Incomplete trades.** A position still open when the data ends is closed as `end_of_data`, flagged
  `incomplete=True`, and is outside the rule. It is counted separately and not in win rate or average hold time.
* Trade files have `hold_hours` and `reason` (`signal`, `sl`, `tp`, `time`, `end_of_data`).

### Funding Carry (strategy 4)

Simulated hourly in `src/carry_engine.py` on the **real spot and perpetual prices** of each leg (spot candles
are downloaded separately, `data/spot_<COIN>_1h.csv`). Funding is paid on the perp short at the real settlement
timestamps, and only to a position that was already open before the settlement. Fees and slippage are paid on both
legs, on entry and exit. SL/TP act on the combined P&L of the two legs (fractions `sl_pct` / `tp_pct` of one
leg's notional, checked at open, high, low and close of each candle, assuming both legs make their extremes
together). The position is delta-neutral, so these rarely trigger.

Under the rule, carry is expected to **lose money**: closing and reopening both legs every day costs about 0.4%
against about 0.03% a day of funding. The runner therefore prints a **separate research baseline table** with all
strategies without holding limits (for carry: the old "hold while funding pays" version). It is for comparison only,
not the manager's strategy.

## Things to confirm with your manager

1. **The rule is expensive for strategies that stay in the market.** Closing and reopening every 24h costs fees
   and slippage. Ask whether 24h should really force a re-entry when the signal is still on.
   `python scripts/hold_rule_study.py` puts numbers on that question, offline: today's rule against no 24-hour close and against two kinds of
   extension (breakeven only; breakeven and 2% profit), each with and without take-profit. It writes `results_hold_study/REPORT.md` and changes
   nothing: the rule in `src/config.py` is still 4 to 24 hours, and changing it is the manager's decision. The extension rows use a fixed
   stand-in rule, not the AI (see `src/hold_study.py`). `tests/test_s4_hold_study.py` proves the engine is unchanged for everything else.
2. **Funding carry is bound by the rule too** and will probably show a loss (see above). Confirm that this is intended.
3. **The table gives results, not rules.** The exact entry and exit rules are my standard versions
   (see the docstring at the top of each strategy file). Ask whether the manager has specific ones.
4. **News trading (5) is archived** (see Data). To bring it back, a data source and a validation have to be approved first. Then: provide a
   daily score (-1 to +1) in `data/news_sentiment.csv` (columns `time,value`) and follow the steps in `src/strategies/archive/__init__.py`.
5. **Pairs trading (10)** is ETH vs BTC. **Top-3 (9)** picks from 10 large coins, long only. Change in the files if the manager meant otherwise.
6. The `first 4 are implemented` code may exist somewhere in the company. This folder does not depend on it.

## Data

| Data | Source | Notes |
|---|---|---|
| Perp 1d / 4h / 1h candles, 10 coins | Binance USD-M futures (ccxt, public) | 1000 candles per call, UTC-aligned |
| Spot 1h candles, BTC and ETH | Binance spot | for the Funding Carry spot leg |
| Funding rates, BTC and ETH | Binance USD-M, from `since` forward, 1000 per call | normally every 8h at 00:00, 08:00, 16:00 UTC |
| Fear & Greed | alternative.me | full daily history |
| MVRV | CoinMetrics community API | delayed one day in the strategy (no look-ahead) |
| News sentiment | none | not needed: strategy 5 is archived |

Default download sizes: 400 days of 1d/4h (warm-up for the 200-day average), 200 days of 1h and of funding
(180-day test window plus margin). Run `python scripts/validate_data.py` after downloading and before any backtest.

Binance is the only exchange used: historical data, live data and (next) demo trading, so backtest and demo trading share the same prices, funding and fees.

Things to keep in mind:
* Costs in `ExecConfig` (per side): Binance perpetual taker fee 0.05%, Binance spot taker fee 0.10% (Funding Carry spot leg only), slippage 0.02% (a simulation assumption, not measured). Funding Carry pays the perp fee + spot fee + slippage on both legs at entry and at exit. Funding history is downloaded for all 10 coins because the engine charges it on every perpetual trade.
* **Strategy 5 (News Trading) is archived.** The candidate repository `arturoolivera/CryptoNewsImpactAnalysis` was inspected and
  rejected: about 3 weeks of data from early 2024, no license, and a strength score trained on market returns. The strategy
  code is kept in `src/strategies/archive/s05_news.py`. It is not in the active set, so the backtest runner, `validate_data.py`, the dashboard and
  the reports do not list it. The saved backtest table `results/summary.csv` was made before this and still has its old empty row for number 5.
* Binance settles funding every 8h for BTC and ETH, but some other contracts use 4h. Only BTC and ETH funding is used.

## Not tested against the live exchange

The Binance download functions are tested against a fake exchange only; they have not been run against Binance yet. `download_data.py` prints a `!!` line when the history it gets is shorter than requested.

## Version 2: separate from Version 1

This folder is **Version 2**. Version 1 runs from its own folder and must never be touched from here.

| | Version 1 | Version 2 |
|---|---|---|
| Keys file | `.env` | `.env.v2` (names start with `V2_`; Version 1's names are ignored) |
| Settings file | - | `config/v2.toml` (no secrets) |
| State folder | `state/` | `state_v2/`, marked with `V2_INSTANCE.json`; a folder without that mark is refused |
| Dashboard | port 8765 | port 8766 (8765 is refused) |
| Binance demo account | its own | a **second, separate** demo account |
| Order ids | `S-1-BTC-L-26122210` | the same plus `-V2` |
| Docker / deploy folder | `~/bot` | `strategy-bot-v2`, `~/bot-v2` |

* **First start ever**: the demo account must be empty (no positions, no orders). The result is saved in `state_v2/V2_INSTANCE.json`, so it is asked once only.
* **Every later start**: Version 2 compares the account with its own records. Its own open trades are fine. A position or order it cannot
  explain stops trading (exit code 2 or "STOPPED" on the page); nothing is closed or cancelled by guesswork.
* **Two prices, never mixed**: strategy signals and the paper book use production **market data** (public, no key). Everything about a
  demo trade (size, stop checks, open profit) uses **demo** prices. The only place both are used is the check that they differ by less than 1%.
* Orders can only go to `demo-fapi.binance.com`.

Design notes, and what was checked on the demo exchange, on the fake exchange only, or is only planned (Close Everything): [docs/V2_DESIGN.md](docs/V2_DESIGN.md).

**Trade management, part 1 (log only).** While demo execution is on, V2 tracks every open trade (best price, largest profit seen, pullback, distance to
the stop), calculates RSI, MACD, ADX, ATR, EMA 20/50, Rate of Change and relative volume on completed 1-hour candles, and writes a *trigger* to
`state_v2/triggers.jsonl` when an evaluation would be needed: profit first reaches +1/+2/+3%, a sharp pullback or adverse move, unusual volatility,
or weakening momentum. It calls no AI, moves no stop and sends no order. Settings: `[manage]` in `config/v2.toml`. Details and limits:
`docs/V2_DESIGN.md`, section 10.

**Trade management, part 2 (records only).** A *mock* advisor with fixed rules answers each trigger with HOLD, UPDATE_STOP_LOSS or EXIT. Python checks
every answer (format, contradictions, age, the 4-hour rule, and that a stop only moves in the trade's favour, on the price grid, away from the price) and
writes the result to `state_v2/decisions.jsonl` as "would do". In this part nothing is executed and no real AI is called.
Details and limits: `docs/V2_DESIGN.md`, section 11.

**Trade management, part 3 (records only).** The advisor is asked on a side worker, so the 20-second loop never waits for it; a worker that never
answers is abandoned at the deadline (Python cannot kill a thread, so abandoned workers are counted and capped). Each question is written down with a cost
reservation before it is asked, and a restart rebuilds what is owed from the logs: no third attempt, no late answer used. An accepted UPDATE_STOP_LOSS or
EXIT is marked "actionable" only if the stop is read from Binance DEMO at that moment and is exactly the stop in the records; the mark ends 5 seconds
after that read, and nothing acts on it. The mock's stop is never on the losing side of the breakeven price with costs (real entry fee, estimated exit
fee, slippage allowance, funding so far); if a cost figure is missing it proposes no stop. Details and limits: `docs/V2_DESIGN.md`, section 12.

**Trade management, part 4 (real Claude; off by default).** `[ai] mode` is `off`, `mock` or `real`. In `real` mode the same questions go to Claude
through the `anthropic` library (credential from `.env.v2`: `V2_ANTHROPIC_AUTH_TOKEN` or `V2_ANTHROPIC_API_KEY`; without one the bot refuses to start
and never uses the mock instead). The answer is untrusted text and passes the same checks. With `[ai] execute = false` decisions are only recorded: no stop moves, no trade is closed on
them and no trade is held past 24 hours. The mock's decisions are never carried out, whatever `execute` says. In real mode with
`execute = true` Python checks everything again and then moves the stop with the existing cancel-first replacement or closes that one trade
(`state_v2/actions.jsonl`). A profitable trade with a safe stop may stay past 24 hours, 4 hours at a time, only on a fresh decision of real Claude and
never past 72 hours (`[hold]`, `state_v2/hold.jsonl`). **Real Claude has not been called yet; this was tested with a fake provider and a fake exchange
only.** Details, limits and the step-by-step demo test: `docs/V2_DESIGN.md`, sections 13 and 14.

### Trade monitor: one Discord message per closed trade
A separate program in the folder [trade_monitor](trade_monitor/README.md). It only reads Version 2's records, collects a trade's whole history in
silence and sends one Discord report after the trade has closed. It has no exchange keys and no Claude access, and the bot does not notice whether it
runs. The webhook is the environment variable `DISCORD_WEBHOOK_URL`. Start instructions: `trade_monitor/README.md`.

## Live monitoring dashboard (monitor mode: no orders)

Real-time Binance **public** market data -> the nine strategies' signals -> paper positions that follow the 4-24h rule -> a
simple dashboard. No API key is needed and **no orders are placed** in this version.

    python scripts/run_live.py              # dashboard at http://127.0.0.1:8766
    python scripts/run_live.py --once       # one cycle, text summary, no server

**Real Claude through a Claude subscription (built, off, not yet run against Claude).** A subscription can be used by a script only
through the Claude Code program. With `V2_AI_PROVIDER=claude_code` (or `provider = "claude_code"` in `[ai]`) the bot starts that program
for each question, with no tools, in an empty folder of its own, and hands it the token from `V2_CLAUDE_CODE_OAUTH_TOKEN` (made with
`claude setup-token`). The bot's own code never sends that token anywhere, and the program never sees a Binance key. The answer passes
the same checks as every other answer. A subscription is not billed per question; the cost the program reports at API prices is what
counts against the daily budget. First step: `python scripts/ai_connection_test.py` (shows the plan), then `--send` for one question
about an invented trade. Details: `docs/V2_DESIGN.md`, section 19.

**On a server (Coolify).** Use `docker-compose.coolify.yml` (build pack "Docker Compose", location `/docker-compose.coolify.yml`, branch
`v2-safety-and-prep`). The keys and the dashboard password are typed into Coolify's "Environment Variables" page, never into a file in
this repository. With `V2_DASHBOARD_PASSWORD` set, every page and figure asks for a name (`V2_DASHBOARD_USER`, "admin" if not set) and that
password; only `/healthz` answers without them, and it shows nothing. The trade records live in the Docker volume `state_v2`: a new server
starts with an empty one, so the first start and the arming are done again there. Only one bot may run per demo account: stop the one on
your own computer first. Steps: `docs/V2_DESIGN.md`, section 18.

The page shows only: account balance and total P&L; connection status (Binance market data, Binance demo);
a BUY / SELL / HOLD table for the nine strategies; open trades (coin, entry, current price, P&L, time held); recent
completed trades with profit or loss. Until a demo account is connected the balance is a **paper account**
(9 x $1,000, with estimated fees and slippage as in the backtest).

How it behaves
* Candles are only re-downloaded when a new one has closed; signals only ever use closed candles. Prices refresh every 20 s.
* Entries are as in the backtest. Exits: stop-loss 1.5 x ATR, active immediately (only prices after the entry fill count); a signal exit only after 4 h and only if a valid, completed
  candle says the signal is off; anything still open after 24 h is closed; after a stop or 24 h exit a new trade may open from the next hour.
  **Take-profit 3 x ATR (since 31 Dec 2026)**, from the real fill like the stop. The bot watches it on the live price (it is not an order on
  Binance) and closes the trade at the market when the price is there.
* **Claude gives a signal, the bot calculates the prices (since 31 Dec 2026).** Claude answers HOLD or EXIT and names no price. After a HOLD
  the bot sets the stop-loss to 1.5 x ATR and the take-profit to 3 x ATR from the current price, each only if that is better for the trade;
  the stop is never loosened. Claude is also asked when the price has covered three quarters of the way to the take-profit; without an
  answer the profit is taken there. See section 28 of `docs/V2_DESIGN.md`.
* Missing, old, broken or failed market data is never read as "signal off" (`src/live/signals.py`). The Strategies tab then shows
  "Signal exits paused" with the reason. The stop-loss and the 24 h limit keep working.
* One position per strategy and coin; one entry per strategy, coin, direction and hour (the key is stored, so repeated polls,
  double signals and restarts cannot open the same trade twice). No new entries while data is stale or prices are missing.
* State is saved atomically in `state_v2/live_state.json` and reloaded on start; stop-loss and the 24 h limit are
  re-checked against the candles that closed while the app was off. A damaged state file is moved aside, never overwritten.
* Network errors: short retries (1 s), the old data stays in use, the connection row shows "Delayed" or "Down", and the next poll tries again.
* Starting a second copy fails because the port is already taken.

Credentials: copy `.env.v2.example` to `.env.v2` (git-ignored) or set real environment variables
(`V2_BINANCE_DEMO_API_KEY`, `V2_BINANCE_DEMO_API_SECRET`, plus the demo endpoint URLs). Keys are never shown on the page, never in the API response and are redacted from logs; the page
only shows "API keys not set" or "keys found". The server has no endpoint that can trade or change settings.


## Binance demo connection (read-only)
The dashboard also reads the **Binance Demo** account balances (spot `https://demo-api.binance.com/api`, USD-M futures
`https://demo-fapi.binance.com`). Set `V2_BINANCE_TRADING_MODE=demo` plus the two key variables in `.env.v2`. Only those demo hosts are
accepted (production hosts are rejected, no fallback), only allow-listed read-only GET requests exist in the code, and this version
cannot place or cancel orders, change positions or transfer funds. See `src/live/demo.py` and `tests/test_live_demo.py`.

## Demo execution - dry run (Step 2)
`V2_EXECUTION_MODE=dryrun` builds and journals the orders that *would* be sent to Binance Demo futures (hedge mode, 1x), sized as
futures equity / 9, checked against the exchange's symbol rules, with a stop-loss and the 4-24h rules. **Nothing is sent**: `src/live/execution.py`
contains no network code. Its records live in `state_v2/demo_dryrun/` (separate from the paper state). `python scripts/dryrun_report.py`
shows what would be sent right now.

## Safety layer (emergency stop, loss protection, restart recovery)
`src/live/safety.py`. A **halt** (file `state_v2/HALT.json`) stops NEW demo entries; exits, stop-losses and the 4-24h rules keep working. It survives
restarts and is cleared by `python scripts/emergency_stop.py resume --yes`. Two kinds clear themselves once the cause is gone:
a reconciliation halt (3 clean comparisons in a row, at least 2 minutes after the halt) and a connection halt (the account
reachable again for 2 minutes). A halt that needs a person and arrives during one of these two (a close-all, a manual halt, a stop-loss alarm, the loss
limit) takes its place and stays until a person resumes; the earlier reason is kept inside it and `status` shows both. In every other case the first reason is kept. The daily loss baseline is kept by every resume, also a manual one: only `resume --yes --reset-loss-baseline` drops it, and that is recorded. Every other halt needs a person. Automatic halts: daily loss >= 2% of futures equity
(`daily_loss_limit` in `config/v2.toml`), free margin < 5%, demo futures account (balance, positions, orders) unreadable > 10 min, whatever the spot account says, repeated order errors, or a reconciliation finding that needs
a human. `emergency_stop.py halt|status|resume|flatten-plan|close-all` works even if the dashboard hangs. `flatten-plan` sends nothing: it only
lists what a close-everything would need.

**close-all** (`python scripts/emergency_stop.py close-all`, code in `src/live/close_all.py`) closes every open trade of Version 2 on the demo account.
It shows what it will do and asks you to type `CLOSE ALL`. Then, in this order: new trades are halted (and stay halted); each trade is closed for its
own recorded quantity through the normal exit (cancel its stop, sell its quantity, check Binance, record); the account is read again. `DONE` is printed
only when the records hold no unfinished trade and none of Version 2's orders is left on Binance. A partial fill or a Binance error is `NOT DONE`: the
trade stays on record as closing and is tried again. What Version 2 has no record of is never touched, only listed. A coin and side that holds something
unexplained is not closed by the program either: it is listed for a person to close on the exchange. A running Version 2 does the work itself at its next
cycle (the command hands it over in `state_v2/CLOSE_ALL.json` and waits); with none running, the command does the work and keeps at it for about ten
minutes. With `V2_EXECUTION_MODE=off`
no order can be sent, so the command then only says what is open. `resume --yes` ends a close-all that is not finished. See `tests/test_s1_close_all.py`.

## Demo order execution (built, OFF by default)
`src/live/orders.py` (the only code that can send an order; strict validation), `src/live/executor.py` (entry -> stop-loss from the real fill ->
exit, write-ahead journal, duplicate protection, restart recovery). Orders can only be sent when `V2_EXECUTION_MODE=demo`,
`V2_BINANCE_TRADING_MODE=demo`, the first-start check has passed and `python scripts/arm_execution.py arm --symbols BTCUSDT --yes` has been run (symbols and size caps).
`arm_execution.py disarm` stops NEW trades only. Trades that are still open keep their stop-loss and are managed and closed as usual, also after a restart or
with a damaged `ARMED.json`. `V2_EXECUTION_MODE=off` sends nothing at all: with an open trade on record the start and the dashboard then warn that nobody manages it.
The first test is one minimum-size BTC trade: `python scripts/first_test_trade.py` (plan only) / `--yes-place-demo-order`.
Several strategies share one Binance position per coin and side. Each trade keeps its own quantity record, and nothing larger than what is still
open of that trade is ever sent (see `docs/V2_DESIGN.md`, section 5). The profit of a trade comes from its own fills, fees and share of the funding
(`src/live/accounting.py`), never from Binance's "realized profit", which is measured from the average price of all strategies together.
Trade database: `state_v2/demo_exec/trades.db` (SQLite: `trades`, `orders`, `safety_events`, view `strategy_summary`) is a permanent copy of the
JSON records for reading and sharing; the bot never reads it. `python scripts/export_trades_db.py` writes a shareable copy to `exports/trades_v2.db`.

**Version 2 has its own database.** Every database it writes carries Version 2's mark, and a file is refused, unopened for writing and unchanged, when it lies
outside the marked `state_v2/` folder or belongs to anything else, such as Version 1's `trades.db`. The scripts refuse a state folder that is not Version 2's.
Once a day the records and the database are copied to `state_v2/backups/<date>/`; nothing there is replaced or deleted by the bot.
`tests/test_v2_database_isolation.py` proves this, including a full bot run in which every file access is traced.

**Start-up check.** At every start Version 2 compares the demo account with its own records. Something it cannot match to a record (a position or an order
it did not place) blocks all NEW trades until a person resumes. Version 2's own open trades are still managed and closed, except on the coin and side that
holds the unexplained item: there nothing is sent at all, and only the stop-loss already on Binance protects the trade. With nothing of its own open, or with
damaged records, the start is refused as before. See `tests/test_s1_limited_start.py`.

**The same check goes on while Version 2 runs.** With every new account reading the account is compared with the records again. Something unexplained
that two readings in a row show on the same coin and side is handled like a limited start: no new trades until a person resumes, and that coin and
side are not touched. When it is gone, the freeze ends by itself; the halt waits for a person.

**One program at a time.** The program that works on the trade records says so in `state_v2/RUNNING.json` and renews that every cycle. A second start
within 3 minutes of such a note stops (`python scripts/run_live.py --take-over` starts anyway, when you know the other program has ended). close-all
hands its work to a bot that has reported in the last 3 minutes, also when its dashboard does not answer, and never works beside another close-all.
A bot that finds another program's note written over its own sends nothing more and says so until it is started again.
See `tests/test_s7_one_program.py`.

**A trade without a stop-loss is watched.** Binance cannot change a stop order, so moving one means: cancel the old stop, then place the new one. For a moment
(about 2 seconds on the demo) the trade has no stop on Binance. `watch_protection` in `src/live/executor.py` counts that time for every open trade, from the
confirmed cancel, keeps it on disk and shows it on the dashboard (row "Stop-loss protection"). Every cycle the usual careful steps try to put the stop back.
After 10 seconds without one: critical alert, no new trades. After 60 seconds: if Binance shows less than the trade's quantity, a stop is placed for what it
does show, never for more, and Binance refusing that stop closes the trade at market for its own quantity. While Binance does not answer (position unreadable,
or a stop that was sent and never confirmed), no order is sent and the alert repeats with the time. A time of 10 seconds or more is written into the safety
events. See `tests/test_s1_stop_watch.py`.

What the watch does not take on trust (`tests/test_s7_stop_watch_gaps.py`, `tests/test_s7_account_check.py`):

* **A stop cancelled by hand.** Every 20 seconds each stop is looked up by its own id. One that Binance shows as cancelled counts as missing from the
  moment it was last seen, so the alert and the repair do not wait for the next account comparison.
* **Speed.** While any trade is without a stop, the stops are looked at every 5 seconds instead of every 20 (for at most 5 minutes per trade).
* **A stop of the wrong size or price.** The account comparison checks both. Wrong size: the stop is replaced by one of the right size, cancel first.
  Wrong price: nothing is sent, trading halts and a person decides.
* **A stop Binance accepted and then did not show.** It does not count as protection. It is waited for 15 seconds, then placed again.
* **"Not there."** One answer "no such order" is not believed; Binance is asked a second time, 2 seconds later. A new stop that got no clear answer and
  is not there is placed again every cycle; the trade is not closed for it.
* **A trade that is being closed** and has no stop any more is retried at least every 15 seconds, and the alert says how long it has had no stop.
* **An error inside the program** while one trade is handled stops only that trade's step: a critical alert, no new trades, and the other trades are
  still watched, repaired and closed.
* **What cannot be explained** (a trade gone from Binance with no order of ours behind it) halts trading with its own source, `unexplained`. No clean
  comparison clears it; a person does. Such a trade no longer counts toward the 1,600 USDT total.

**An unclear answer from Binance is never read as "refused".** Two kinds of answer look like a refusal and are not one (`src/live/demo.py`). "Not confirmed
in time" (HTTP 408, or codes -1000, -1001, -1006, -1007): Binance may have carried the order out, so it is looked up by its own id and never sent a second
time; while the lookup is impossible, nothing more is sent for that trade. "Too many requests" (HTTP 429 or 418, codes -1003, -1015): Binance took nothing,
so the order is simply tried again; a stop-loss that could not be placed for this reason does not close the trade, it raises the alert and is placed again
every cycle. Only a real refusal of a stop-loss closes the trade, as before. See `tests/test_s6_unknown_answers.py`.

**All ten coins are prepared; seven are armed (30 December 2026): BTC, ETH, XRP, SOL, ADA, DOGE, LINK.** BNB, LTC and AVAX are left out: on the demo
account their margin type is CROSSED, Version 2 was tested with ISOLATED only, and no margin setting was changed. The limits are unchanged (200 USDT per
strategy, 210 per order, 1,600 in total). Top-3 coins still ranks all ten coins: when it picks one of the three left out, that trade is blocked ("not in armed
symbols") and Top-3 holds fewer than three coins; in the last 180 days of data that was 53 of its 150 new-coin entries. The order code accepts the ten coins
of the universe, but a coin is traded only when it is in `ARMED.json`. `python scripts/coin_readiness.py` (read-only: no order, no setting, no file) says for every coin
whether it is set up the way Version 2 was tested: hedge mode, leverage 1x, margin type ISOLATED, known size rules, a demo price, and an order size inside
Binance's limits. `arm_execution.py arm` runs the same check and refuses a coin that is not ready. The running bot reads the same three settings again just
before every new trade and blocks the trade when one differs or cannot be read; exits and stop-losses are never held up by this. Version 2 has no code that
can change a margin type. Binance's separate size rules for market orders (`MARKET_LOT_SIZE`) are read too, and an entry whose stop-loss would sit closer than
two price steps is blocked before anything is sent. The eight newer coins are traded by one strategy only, Top-3 coins, with a third of its capital per coin.
**Pairs trading opens both sides or none.** Before either side is sent, every check is made for both, and the total limit and the margin are checked
for the two together. One side that cannot be opened blocks both. If Binance itself refuses the second order after the first has filled, the open side
is not closed by the program: new trades are halted and the trade carries a critical alert. Within one signal, exits now come before entries, so a
strategy that changes coins frees its room under the total limit first. See `tests/test_s7_pairs_together.py`.
`tests/test_s3_ten_coins.py` runs a long and a short trade on each of the ten coins with their real Binance rules: quantity, smallest order, stop price,
moving the stop, signal exit, a fired stop, a refused stop, and close-all. All of that on the fake exchange: no real order has been sent for the eight newer coins. Arming sends nothing either, and with
`V2_EXECUTION_MODE=off` no order can be sent.

Emergency stop: `python scripts/emergency_stop.py halt|status|resume --yes|flatten-plan|close-all`.

Real Claude, first contact: `python scripts/ai_connection_test.py` shows one example question and the most it can cost, and sends nothing.
`--send` (and the typed words `ASK CLAUDE`) sends that one question, about an invented trade, and reports tokens, answer time, cost and whether
the answer passes the bot's checks. No Binance connection, no file written, `[ai] mode` unchanged. It needs `V2_ANTHROPIC_AUTH_TOKEN` or
`V2_ANTHROPIC_API_KEY` in `.env.v2`.

**The AI is off, and is measured before anything is raised.** `config/v2.toml` ships with `[ai] mode = "off"`, `execute = false` and
`[hold] extension_enabled = false`. `python scripts/ai_usage_report.py` is a read-only report from `state_v2/decisions.jsonl`: tokens in and out,
answer times, cost per question and per day against the daily budget, questions per trade per day against their limits, and what went wrong. It sends no
question, changes no setting and writes no file. Until the bot has run with real Claude in "records only" mode (which needs approval), it reports that
there is nothing to measure. No limit and no budget is raised before it says "ENOUGH TO JUDGE". See `docs/V2_DESIGN.md`, section 17.

## Strategy results panel (display only)
The dashboard has a "Strategy results" table: per strategy closed trades, win rate, net P&L after fees and funding, average per trade, open trades,
how trades closed (stop-loss / signal / 24h limit), the backtest next to it, and a verdict that only appears after 10
closed trades. Source: real demo fills when demo execution is on, otherwise the paper book. Manual test trades are excluded.
Downloads: `/api/results.csv` and `/api/results.txt` (read-only). Code: `src/live/results.py`; it never writes trade records or sends orders.
