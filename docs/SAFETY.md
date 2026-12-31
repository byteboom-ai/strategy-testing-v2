# Orders and safety: how it behaves in detail

The short version is in the [README](../README.md). This page is for the person who runs the bot or changes its order code. Everything here is about the Binance
**Demo** account; Version 2 has no way to send an order anywhere else.

Where this page says "4-24h rules" or "24-hour close", it means the file's default. With `V2_TIME_LIMIT=false` demo trades have no 24-hour close; the 4-hour minimum
for a signal exit or a Claude EXIT stays. The take-profit is watched by the bot and is not an order on Binance: the stop-loss is the only order that protects a trade.

## Emergency stop, loss protection, restart recovery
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

## Sending orders (off by default)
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

## A trade must never be without its stop-loss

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

## Which coins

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
moving the stop, signal exit, a fired stop, a refused stop, and close-all. All of that on the fake exchange: up to 31 December 2026 the real demo account
has had orders in BTC and ETH only. Arming sends nothing either, and with
`V2_EXECUTION_MODE=off` no order can be sent.
