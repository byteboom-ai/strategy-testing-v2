# Version 2 design notes

Status words used here:

* **BUILT** - in the code and covered by tests against a fake exchange.
* **PLANNED** - written down only. No code exists. It must not be called safe until it has been checked on the Binance demo account.

## 1. Separation from Version 1 - BUILT

| What | How |
|---|---|
| Keys | Only `.env.v2`, only names starting with `V2_`. `.env` is never opened. |
| Settings | `config/v2.toml`; a `V2_...` environment variable wins. |
| State | `state_v2/`, claimed with `V2_INSTANCE.json`. A folder that has files but no such mark is refused. |
| Port | 8766. Port 8765 is refused in the settings code. |
| Order ids | End in `-V2`. The order code can neither create nor cancel an id without it. |
| Hosts | Private requests go only to the Binance demo hosts. |

Limit: the software cannot prove that the keys belong to a different account from Version 1's. It can only see that the account is empty on
the first start, and that nothing unknown appears later.

## 2. Start-up check - BUILT

First start ever: no positions and no open orders of any kind, otherwise V2 stops. The passed check is written to `V2_INSTANCE.json` in one
step (write, flush, rename), so a crash leaves it either done or not done. A damaged mark is an error, never a "first start".

Every later start:

| Found on the account | Result |
|---|---|
| Positions and orders that V2's own records explain | continue, then reconcile |
| Less than recorded (for example a stop fired while V2 was off) | continue; reconciliation records the exit |
| More quantity than recorded, or a coin/side with no record | stop |
| An order without a V2 id, or a V2 id missing from the records | stop |
| A different account code from the first start | stop |
| Account cannot be read | wait and ask again; nothing is sent |

While V2 is stopped by this check, it does not manage its own trades either. Their stop-loss orders stay on Binance, but signal exits and the
24-hour close do not run until a person has looked.

**While it runs** (`StartupCheck.recheck` in `src/live/instance.py`, tests in `tests/test_s7_one_program.py`). The same comparison is made
with every new account reading that is newer than V2's own last order. One reading proves nothing. When two different readings in a row
show the same coin and side holding something V2's records do not explain, the result is the same as a limited start: new trades are
halted until a person resumes (the halt says "account check"), and that coin and side are not touched; V2's other trades are managed as
usual. Unlike a start, a running V2 never stops completely for this, and when the unexplained thing is gone the freeze ends by itself
(the halt does not). Before this, such a finding only caused a reconciliation halt, which clears itself, and the side was still acted on.

**One program at a time** (`RUNNING.json` in the state folder; `mark_running`, `other_runner` in `src/live/instance.py`). The program that
works on the trade records writes a note (which program, process number, time) and renews it every cycle.

| Who | What it does with the note |
|---|---|
| `scripts/run_live.py` at its start | A note younger than 3 minutes from another program: the start stops. `--take-over` starts anyway, for a person who knows the other program has ended |
| The running bot, every cycle | Renews its note. If another program has written its own note over it, the bot sends no order and writes no trade record any more, and says so until it is started again (its memory is older than the records on disk) |
| `emergency_stop.py close-all` | A fresh note of a bot: the work is handed to the bot, also when its dashboard does not answer. A fresh note of another close-all: nothing is sent. Otherwise it writes its own note, renews it at every look, and takes it away at its end |

The test for a running program used to be "does something answer on the dashboard port". A bot whose dashboard hung, or that ran on
another port, was not seen, and close-all then worked on the same records beside it. No process is ever asked whether it is alive
(on Windows that test can end the process); only the time of the note counts.

### An entry that was interrupted

If V2 ends, or Binance stops answering, between "entry filled" and "stop-loss confirmed", the entry is looked up by its order id and completed:
real price, stop-loss, 24 hours counted from the real entry. If it cannot be protected it is closed. This runs at every start and in every cycle
until it is settled. Version 1's code does not have this step.

## 3. Prices - BUILT

Production public data: strategy signals. Demo data: size, stop checks, exits and profit of demo trades. Price tables carry
the market they came from, and the executor refuses a table marked "production". Both are used together in one place only: no entry when they differ by more than 1%.

The stop **distance** still comes from the production candles of the signal, because that is part of the unchanged entry rule. It is applied to
the real demo fill price.

## 4. Moving a stop-loss: cancel first - BUILT; normal case checked on the Binance demo account, failure cases on the fake exchange only

Binance cannot change a stop order; it can only be cancelled and placed again. "New first, then cancel" (the earlier plan, Option B) was dropped:
for a moment the two stops of one trade would add up to more than the trade and could sell another strategy's share. Rule now: the active stops
never add up to more than the open position. The price of that rule: for a moment the trade has no stop on Binance.

`replace_stop` in `src/live/executor.py`:

1. Checks, with nothing sent: the new price is better for the trade than the old one and not yet reached; the old stop is active for exactly the
   trade's open quantity; Binance shows the trade's quantity. Otherwise nothing is touched.
2. The plan is written to disk (`replacing`, stage `planned`).
3. The old stop is cancelled. Whatever the answer (also a timeout), the old stop is looked up before anything else happens.
4. Only when Binance confirms "cancelled, never fired": stage `cancelled`, the position is read once more, the new stop is placed for exactly the
   trade's open quantity and looked up until it is active.

| What happens | What the bot does |
|---|---|
| Cancel has no clear answer, old stop still active | Gives up; the old stop stays at its old price |
| Cancel has no clear answer, lookup fails too | Sends nothing, alert; asks again every cycle |
| Old stop fired (in full or in part) before or during the cancel | Books its fill once, places no new stop, closes only the rest of this trade |
| New stop refused | Closes this trade at market, its own quantity only |
| New stop accepted and then not found | Looked up once more just before closing: there = taken over; still not there = closes this trade at market, its own quantity only |
| New stop answered with "not confirmed in time" (HTTP 408, or Binance codes -1000, -1001, -1006, -1007) | Not a refusal. The stop is looked up by its own id: there = taken over; not there (asked twice, 2 seconds apart) = the trade is NOT closed, alert, placed again every cycle; lookup fails = nothing more is sent, alert |
| New stop not taken because Binance limits requests (HTTP 429 or 418, codes -1003, -1015) | Not a refusal. The trade is NOT closed; the alert says so and the stop is placed again every cycle |
| New stop sent, no answer, lookup fails | Sends nothing more, alert; takes the stop over once Binance shows it |
| Position unreadable or smaller than our records | Sends nothing, alert (after the cancel the alert says the trade has no stop) |
| Program ends at stage `planned` | On restart the old stop is looked up: active = given up; cancelled = carried on; fired = booked |
| Program ends at stage `cancelled` | On restart: a new stop that already exists is taken over, otherwise it is placed |

Not confirmed on the demo exchange: how long the moment without a stop really lasts (cancel answer, two questions, new stop), and how Binance
answers each of these requests. While the machine is off in that moment, the trade has no stop until the program runs again.

The watch on a trade without a stop (`watch_protection`, `_watch_one`, `_stop_look` in `src/live/executor.py`; fake exchange only):

| What is watched | How |
|---|---|
| A stop that is recorded as active | Looked up by its own id every 20 seconds (`STOP_CHECK_S`). Cancelled = missing since it was last seen; fired = booked; wrong quantity = replaced, cancel first; no answer = nothing is done on it |
| How often | Every cycle (20 s). While a trade is without a stop: every 5 s (`WATCH_LOOK_SECONDS` in `src/live/monitor.py`), for at most 5 minutes per trade |
| "No such order" | Believed only when Binance says it twice, 2 seconds apart (`_resolve`) |
| A stop accepted and not shown after five looks | Not counted as protection (`stop_unconfirmed`); waited for 15 seconds, then placed again |
| The account comparison | Also compares the quantity and the price of every stop (`wrong_protection_size`: repaired; `wrong_protection_price`: halt, a person decides) |
| A trade that is closing and has no stop | Its exit is retried at least every 15 seconds; the time without a stop is in the alert |
| The time between our own cancel and what follows | Written to disk before the cancel is sent (`cancel_at`), so a program that ends in between still counts it |
| An error in the program for one trade | Caught per trade (`_guarded`): critical alert, halt "system", the other trades are still handled |
| A trade or a part of it gone without an order of ours | Halt with source `unexplained`: only a person clears it. The trade no longer counts toward the total limit |

Left as it was, on purpose: the last resort (after 60 seconds a smaller stop for what Binance shows, and a market close when that is refused) acts
only when Binance answers. While Binance does not answer, the program cannot know whether a stop exists, and a second stop or a blind market order
could sell another strategy's share. It alerts and asks again.

## 5. Shared positions: whose quantity is it? - BUILT

Binance keeps one position per coin and side, whoever bought it. The bot keeps the ownership itself. For every trade:

    open quantity = entry fill - its own finished exit orders - what its own stop-loss sold

| Rule | Where |
|---|---|
| No exit and no stop is ever larger than the open quantity of its own trade | `_exit_leg`, `_ensure_protection` in `src/live/executor.py` |
| Before anything is sold, the other trades' quantities are taken off what Binance shows | `_ours` |
| A stop that left the list is looked up first. If it fired, its real fill is booked once and nothing is put back | `_settle_stop`, `_settle_fired`, `_repair_stop` |
| A stop that sold only a part: exactly the rest of that trade is closed | `_after_stop` |
| It is not known what a stop did: nothing new is sent for that trade, and after a minute a person is told | `_doubt` |
| A stop status Binance has not documented counts as "unknown", never as "cancelled" | `_algo_status` |
| A stop is cancelled before the bot sells, and looked up again after the cancel in case it fired first | `_cancel` |
| A new stop always gets a new id, and only after Binance confirms that the old one never fired | `_restore` |
| A leftover stop of ours is cancelled only when every unit on that side belongs to a known open trade | `_cancel_orphan` |
| A strategy cannot open a new trade while its last one is not finished | `open_leg` |

The limit of this: it is our own record. Binance does not know the owners. If somebody trades by hand on the same coin and side, the bot sees a
size it cannot explain, stops new entries and leaves the rest to a person.

Tested only against the fake exchange. To confirm on the demo account: which status words a fired stop really goes through, how late the
position and the fills appear, and what a partly filled stop looks like.

## 6. Profit of one trade - BUILT

    gross = (own exit price - own entry price) x quantity, in the trade's direction
    net   = gross - own entry fee - own exit fees + own share of the funding

* Slippage is already inside the fill prices. It is shown, never subtracted again.
* Funding is read from the account and shared by size over the trades that were open at that moment. With longs and shorts on one coin, the
  public funding rate decides who paid and who received. A payment is booked once (its id is remembered). One that fits no trade is listed and
  given to nobody.
* A trade that vanished from Binance without explanation ends, for funding, at the moment it was first seen gone.
* Figures Binance does not show are estimated and labelled, or left empty. They are never written as 0.

## 7. When is a "signal off" real? - BUILT

All of this must hold (`src/live/signals.py`, `_signal_off` in `src/live/book.py`):

1. The newest completed candle of the strategy's own timeframe is there for all its coins, with no gap, enough history and possible prices.
2. The extra data the strategy uses (funding, Fear & Greed, MVRV) has the value for that candle.
3. That candle is newer than the one that opened the trade.
4. The same calculation still says "on" at the opening candle. If not, the data changed, not the market.
5. The newest answer is a real, different answer, not an empty one.

Otherwise the trade stays open with its stop-loss and its 24-hour limit. Entry rules do not use these checks and are unchanged.

## 8. Which prices can trigger the stop? - BUILT

Only prices from after the entry fill. The bot looks at the stop in three ways:

| Check | When |
|---|---|
| The stop order on Binance (demo trades only) | All the time, from the entry on |
| The live price | Every cycle (20 seconds), from the entry on |
| Closed 1h candles | Candles that OPENED at or after the fill. They also show what happened while the program was off |

* The candle of the hour in which the trade was filled does not count. It has one high and one low for the whole hour, and nobody can tell from it
  whether they came before or after the fill. The next candle counts from its first price.
* The fill time of a demo trade is the time Binance gives for the last fill, not the moment of our decision. Without a time from Binance it is the
  moment we learned of the fill, which is never too early. The stop price is worked out from the real fill price.

## 9. Close Everything - BUILT as a command, tested on the fake exchange only

`python scripts/emergency_stop.py close-all`; code in `src/live/close_all.py`; tests in `tests/test_s1_close_all.py`. It is a command-line action.
Nothing in the dashboard can send an order: the dashboard only shows the last close-all and its result (row "Close-all").

* The user must confirm explicitly by typing `CLOSE ALL`. Without those words nothing is halted and nothing is sent.
* It halts new entries first. The halt stays until a person resumes, also when a reconciliation or connection halt was there first: the
  manual halt takes that one's place, so it cannot clear itself (`tests/test_s6_halt_stays.py`).
* It closes only the quantities in V2's own records and cancels only V2's own order ids, through the executor's normal exit and its gates. The
  `flatten-plan` command lists the whole account, so it is not used as the list.
* It reads the account again and shows what is really left. "DONE" appears only when V2's records hold no unfinished trade and none of V2's
  orders is on Binance. A partial fill or a Binance error is "NOT DONE"; the trade stays on record as closing and is tried again.
* Anything that is not V2's is shown and left alone.
* A coin and side that the start-up check froze (it holds something V2 cannot match to its records) is not closed by the program. V2's recorded
  quantity may be wrong there, and selling it could sell somebody else's share. It is listed for a person to close on the exchange.
* The program that owns the records does the work. A running V2 keeps them in memory, so the command writes `state_v2/CLOSE_ALL.json` and the
  bot acts at its next cycle. With no V2 running, the command does the work itself and keeps looking for about 10 minutes (100 looks;
  it used to stop after about one minute, before the third retry of an exit that Binance refused). The request ends by itself after 10 minutes.
* Only one program works on the trade records at a time: see "One program at a time" in section 2.
* With `V2_EXECUTION_MODE=off` no order can be sent. The command then only says what is open.
* Not done yet: a run against the real demo account. That needs separate approval.

What Phase 0 prepared: V2 order ids, V2-only records, and the function that separates "ours" from "not ours" (`src/live/instance.py`).

## 10. Trade management, part 1: tracking and triggers - BUILT, log only

Python decides WHEN an evaluation of an open trade would be needed and writes that down. It calls no AI, moves no stop, closes
nothing and sends no order. Code: `src/live/manage_indicators.py`, `src/live/tracking.py`, `src/live/triggers.py`; settings: `[manage]`
in `config/v2.toml`; records: `state_v2/manage.json` (+ `manage.bak.json`) and `state_v2/triggers.jsonl`.

It only runs next to the real demo executor (`V2_EXECUTION_MODE=demo` and armed). With execution off or in dry-run nothing is tracked.

**What is calculated**

* On completed production 1-hour candles: RSI 14, MACD 12/26/9, ADX 14, ATR 14, EMA 20/50, Rate of Change 10, volume against the
  average of the 20 candles before. The candle still forming is never used. Too little, old or damaged data gives "not ready",
  never a number. The strategies' own indicators, timeframes and entry rules are untouched.
* For each open trade, from Binance DEMO mark prices only: best price since entry, largest profit seen, pullback from the best
  price, distance to the stop. Production candles are only ever used as ratios (ATR as a share of the price, crossings); a
  production price level is never compared with a demo price.

**Three kinds of evidence, never merged**

| Label | Source | Meaning |
|---|---|---|
| `observed` | the 20-second demo mark price | the price was really seen there |
| `possible` | high/low of a completed demo 1-minute mark-price candle | the price touched that level at some moment in that minute |
| `indicator` | a completed production 1-hour candle | a ratio or a crossing, no price |

A candle high/low is never a fill and never becomes a profit figure. A `possible` record stays `possible`; if the price is later
really seen there, that sighting is written next to it (`observed_later`), not instead of it. The minute in which the order filled
is never used, and neither is a candle that has not closed. High and low of one candle are never put in an order.

**Triggers** (numbers in `[manage]`)

| Trigger | Rule | Evidence |
|---|---|---|
| Profit milestone | profit from the real fill price first reaches +1%, +2%, +3% | observed or possible |
| Sharp pullback | back from the best price by 1 x ATR, at least 0.5% (1% while ATR is not available) | observed or possible |
| Near the stop | distance to the stop is down to 25% of what it was at entry | observed or possible |
| Sharp adverse candle | one completed 1h candle against the trade by 1 x ATR (not the candle the trade was opened in) | indicator |
| Unusual volatility | ATR above 1.8 x its 50-candle average, when it starts | indicator |
| Momentum weakening | at least 2 of 4 turn against the trade on one candle: RSI crosses 50, MACD histogram crosses zero, ROC crosses zero, close crosses EMA 20 or EMA 20 crosses EMA 50. Long: downward crossings. Short: upward. | indicator |

ADX measures strength, not direction. It is reported with every trigger as context and never counts as a condition.

**One event, one record.** Every event has a fixed id: `<trade>:M1` (one per trade, whichever evidence finds it first),
`<trade>:PULLBACK:<n>` (one per best price), `<trade>:NEARSTOP:<stop>`, `<trade>:MOMENTUM:<candle>` and so on. An id is written
at most once, so a price and a candle finding the same thing, or a restart, cannot make a second record. Each 1-minute candle is
processed once.

**Cooldown and queue.** Everything waiting for a trade goes into ONE combined trigger (`<trade>:T<n>`) with the full picture:
position, stop, tracking, milestone history, indicators, recent candles and the reasons. After a trigger, 15 minutes must pass
before the next one for that trade. What happens meanwhile is kept and goes into the next trigger; a milestone is delayed, never
dropped. A milestone is written in three steps (saved as reached, log line, saved as logged), so a crash between two steps is
settled at the next start by the ids in the log.

**After a failure**

| What happened | What the program does | What is lost |
|---|---|---|
| Crash in the middle of writing | finishes the missing step from the ids in the log | nothing |
| `manage.json` damaged or missing | uses `manage.bak.json` (one save older), then the log for anything newer; the damaged file is kept | nothing |
| `manage.json` and backup gone, log intact | milestones and written triggers come back exactly from the log; a logged milestone no trigger carried yet is queued again | the watched best price: it restarts now, and the earlier part comes from 1-minute candles, marked `rebuilt` |
| Last log line half written | skips it, keeps it in the file, copies it to `triggers.damaged.txt`, writes on a new line | that record; a lost trigger line is not written again |
| Log missing, `manage.json` intact | starts a new log; milestones are not logged a second time | the old history |
| Both gone | reads the candles since the fill. A milestone they show is recorded as `possible` with the label `recovered, earlier record unknown`, evaluated once more, and a warning is raised | exactly-once for those milestones: it cannot be promised here |

Candles can only be read as far back as Binance serves them. A gap is flagged (`history_incomplete`) and a warning says that what
happened in that time is unknown. Old moves found while rebuilding are not reported as fresh pullbacks.

**It cannot get in the way.** The step runs last in every cycle, after the safety checks, reconciliation, stop handling and
trading of that cycle, inside its own error guard. An error is shown on the dashboard data as a management error; it raises no
halt and changes no safety state. The manager is handed copies of the open trades, the demo prices and the candles. It imports no
order code, no executor and no HTTP library; its only request is one public demo GET for 1-minute candles, through its own
read-only client with a 5-second timeout. If that request fails or the time is used up, the candle check is skipped for the
cycle and the same candles are asked for again later.

**Limits**

* Not run against Binance yet: every test is offline. The first run with real demo trades is a separate step.
* The thresholds are first guesses. How many triggers they produce is unknown until that run.
* A move shorter than 20 seconds that does not show in a 1-minute mark-price candle is not seen.
* A slow but successful candle request can delay the next cycle by a few seconds (at most one 5-second timeout after the
  5-second budget is used up).
* (`near the stop` now follows the confirmed stop: see section 11.)
* No dashboard page yet; the data is in the snapshot under `manage`.

## 11. Trade management, part 2: a mock advisor and the checks on its answer - BUILT, records only

When a trigger (section 10) is written, a MOCK advisor answers it, Python checks the answer, and the result is written to
`state_v2/decisions.jsonl` as "would do" with `executed: false`. That is all. No stop is moved, no trade is closed, no order is
sent, and no real AI is called. Code: `src/live/decisions.py` (the checks), `src/live/advisor.py` (mock rules and the recorder);
settings: `[ai]` in `config/v2.toml`.

**Only `off` and `mock` exist.** Any other mode stops the start. The recorder refuses to be built around anything but the mock.
The stop-moving code of section 4 is still called from nowhere in the bot.

**The answer** must be exactly one JSON object and nothing else:
`{"trigger": "<id>", "decision": "HOLD" | "UPDATE_STOP_LOSS" | "EXIT", "stop_price": <number, only with UPDATE_STOP_LOSS>, "reason": "<short text>"}`.
Nothing is repaired: no text is cut away, no number is rounded.

**The mock rules** (for testing the path only; they say nothing about good trading)

| Situation | Mock answer |
|---|---|
| Milestone +1% / +2% / +3% | UPDATE_STOP_LOSS to entry / entry +1% / entry +2% (shorts mirrored), if that is better than the confirmed stop |
| Sharp pullback or momentum weakening, in profit, 4 hours or older | EXIT |
| Anything else | HOLD |

"Entry" here is the plain fill price. That is a simplification. Before a real model manages stops, breakeven must include the
entry and exit fees and the other trading costs.

**What is rejected**

| Check | Rejected when |
|---|---|
| Format | not valid JSON, not one object, any text around it, unknown or missing field, wrong type, NaN or Infinity |
| Decision | not one of the three words |
| Contradiction | HOLD or EXIT with a stop price; UPDATE_STOP_LOSS without one; a field given twice |
| Old answer | for another trigger; older than 60 seconds; the trade closed, or its confirmed stop changed, since the question |
| Stop price | not a positive finite number; not on the exchange's price grid (it is rejected, never rounded) |
| Stop direction | not strictly better than the stop confirmed on Binance (long: higher, short: lower) |
| Stop distance | closer to the current demo price than `min_stop_gap` (0.2%), or on the wrong side of it |
| Missing basis | no confirmed stop, no current demo price, or the price grid is not known |

`min_stop_gap` is a first value for testing. It is not a distance that is safe in every market.
Every rejection means: the confirmed stop stays, nothing is done. The record shows what was asked for and why it was refused.

**Failures**

| What happened | Result |
|---|---|
| The advisor raises an error, gives no answer, or takes longer than 20 seconds | technical failure; tried ONCE more after the cooldown, as attempt 2 of the same trigger |
| The second attempt fails too | recorded; that is the end of it |
| The answer is rejected (malformed, contradictory, unsafe, old) | recorded; never retried |
| Today's budget would be passed | no question is sent; recorded; not retried |
| The program ends after the question was sent and before the result was recorded | at the next start that attempt is closed as a technical failure (`interrupted`); it is not asked again under the same number |
| The decision log is damaged or missing | handled like the trigger log (section 10) |
| Anything in this code breaks | shown as a management error; tracking, triggers, safety, stops and reconciliation go on |

**No duplicates.** Every question and every result has a fixed id: `<trigger>:A<n>` is written before attempt n is asked,
`<trigger>:D<n>` holds what became of it. An id is written once. After a restart the two logs show exactly what is still owed:
a trigger without a result, or one whose only attempt failed for a technical reason.

**Near the stop now follows the confirmed stop.** The rule of section 10 is measured against the stop that is confirmed on
Binance at this moment (the stop order was accepted and no replacement is under way). Each new confirmed stop starts a new
measurement from the price at that moment; for the stop a trade was opened with, from the fill price. Without a confirmed stop
nothing is measured, and the picture of a trigger says `stop_confirmed: false`.

**An event id is used once, exactly.** Besides the short list of recent ids, every id that a written trigger carried is taken
from the trigger log itself, however long ago it was written.

**Limits**

* A mock proves the path, not the judgement. It says nothing about what a real model will decide.
* Nothing is executed. Joining an accepted decision to the stop-moving code is a later phase.
* Not run against Binance: every test is offline. Like section 10, this only runs next to real demo trades.
* "Confirmed" means: our record says Binance accepted the stop and no replacement is running. Section 12 adds a read of the
  exchange at the instant an accepted answer is recorded.
* (Solved in section 12: a call that never returns no longer holds up the loop, and an interrupted question stays charged.)

## 12. Trade management, part 3: a decision that could be acted on, still without acting - BUILT, records only

Phase 5 closes the gaps that section 11 left open. It still executes nothing: no order, no stop change, no exit, no real AI call.
Files: `advisor.py` (changed), `stop_check.py` and `breakeven.py` (new). `executor.py`, `orders.py`, `safety.py` and `monitor.py`
are not changed.

### The advisor works on a side worker

The loop hands a question to a worker thread and goes on. It waits for the answer at most `inline_wait_seconds` (0.2, never more
than 1) in the cycle that asked; after that it only looks, once per cycle. One question per trade at a time, `max_in_flight` in all.

A worker that has not answered after `timeout_seconds` is **abandoned**: the attempt is recorded as a technical failure
(`timeout`) and whatever the worker may still answer is never used.

**Python cannot kill a thread.** An abandoned worker stays alive until its call returns by itself. This is made harmless,
not solved:

* the worker holds a copy of the question and nothing else: no trade records, no exchange client, no files;
* abandoned workers that are still alive are counted, and at `max_stuck_workers` (2) no new question is sent, so they cannot
  pile up. The questions stay owed and are asked when a worker has come back;
* a real model client must have its own network timeout, so that a call does end. That belongs to the phase that adds real calls.

After `pause_after_failures` (3) technical failures in a row no question is sent for `pause_minutes` (30). The pause is worked
out from the decision log, so it survives a restart.

### Interrupted questions

| Step | Written to disk (flushed) |
|---|---|
| Before the advisor is asked | `<trigger>:A<n>`: the question marker with its cost reservation |
| When the answer is there and checked | `<trigger>:D<n>`: the result, with the actionable mark if any. One line, one id, written once |
| After that | the list of what is still owed (`manage.json`), which is only a convenience: it is rebuilt from the two logs at every start |

* A marker without a result means the program ended in between. At the next start that attempt is closed as `interrupted`.
  Its answer, if one ever comes, is never used.
* A trigger gets at most two attempts, in order. A third is refused in code, whoever asks and whatever the state file says.
* The actionable mark is part of the result line, so one decision can never have two of them.
* Money: the reservation (`reserve_per_call_usd`) is charged before asking and replaced by the real cost when the answer is
  recorded. A question whose answer is lost (program ended, timeout, advisor error) stays charged at the reservation.
* A half-written result line is not trusted: that attempt counts as interrupted. Worst case: one more question, never a second
  actionable record.

### Is the stop really there? (stop freshness)

An accepted UPDATE_STOP_LOSS or EXIT is marked `actionable: true` only if, after the answer arrived:

1. trading is not halted, and the last reconciliation was clean;
2. the open conditional orders are read from Binance DEMO (one allow-listed, signed GET through the read-only client);
3. exactly one open stop belongs to this trade, and it is the one in the bot's records: same id, live, right symbol and side,
   same price as when the question was sent and as in the records now, same quantity as the trade;
4. the read was **started** at most `stop_fresh_seconds` ago (5; the code refuses more);
5. trading is still not halted after the read.

The mark ends `actionable_seconds` after the read was started (5; the code refuses more). Any failure is recorded with its
reason (`actionable_code`) and is not retried. HOLD and rejected answers cause no read at all.

**The mark is not a permission, and nothing reads it.** A stop can fire in the instant after any read. Whatever may act on a
decision in a later phase must read the exchange again itself, inside the executor, immediately before it cancels the old stop;
and the cancel-first rule of section 4 remains the last guard (if the old stop cannot be cancelled, nothing is placed).

### Breakeven with costs

`breakeven.py` works out the stop price at which a trade ends at zero: the real entry fill price and entry fee, an estimated
exit fee, a slippage allowance (`breakeven_slippage`) and the funding booked to the trade so far. The result is moved onto the
price grid away from a loss.

A figure that is missing gives **no** breakeven, never a guessed one: entry fee not readable, trade partly closed, funding not
read from Binance within `funding_max_age_seconds`, the last funding read failed, price grid unknown. The mock then proposes no
stop. With a breakeven price, the mock never proposes a stop on its losing side.

The validator of section 11 does not yet enforce breakeven on a real model's answer. That rule belongs to the phase that
adds real AI stop management.

### Isolation

* Emergency stop, daily loss limit, reconciliation and stop handling run before the management step in every cycle and import
  none of the management files. The management files import no order code, no executor and no safety code.
* During a halt no question is sent, and an answer that arrives is thrown away unread (`halted`).
* The only request Phase 5 can send is the read in point 2 above.

### Limits

* Not run against Binance. Execution is off, so no trade exists and the stop read has never run on the demo account. Its
  timing, and the exact answer of the demo server for that request under load, are untested.
* The gap after the read cannot be closed, only narrowed (see above).
* Time is this machine's clock. The 5 seconds are measured on a stopwatch that does not jump, but the mark's end time is a
  wall-clock time; a future executor must not rely on it alone.
* "The last reconciliation was clean" has no age check of its own; reconciliation runs every cycle before the management step.
* Funding charged after the calculation is not in the breakeven price. Exit fee and slippage are estimates; demo fees may
  differ from a live account's.
* A mock proves the path, not the judgement, and it cannot show how a real model client behaves when abandoned (whether the
  call is still billed, how long it lives).
* The stop read takes up to 3 seconds of the loop when Binance is slow (only for an accepted UPDATE_STOP_LOSS or EXIT).

## 13. Required before any real AI decision can connect to execution - BUILT, tested on the fake exchange only

These four requirements were mandatory before any AI decision could be connected to order execution. All four are now built.
**How they were checked:** by automated tests on this machine, with a fake exchange and a stand-in advisor. None of them has
run against the Binance demo account or with real Claude yet (section 14, "What is and is not verified").

### 13.1 Fee-inclusive breakeven enforcement - BUILT

A proposed stop that is better than the current stop but still on the losing side of the breakeven price **with costs** is
rejected (`below_breakeven`). If a cost figure is missing, the stop is rejected too (`breakeven_unknown`): no stop is accepted
on a guess. The rule is applied twice: when the answer is checked (`advisor.py`) and again at the moment of acting
(`ai_actions.py`), with the costs of that moment. Switch: `[ai] stop_must_clear_breakeven` (true).

Consequence, on purpose: while a trade's price is still below its breakeven with costs, the advisor cannot tighten the stop at
all. The original stop stays. Tests: `tests/test_p6_real_advisor.py`, `tests/test_p6_actions.py`.

### 13.2 Reconciliation freshness - BUILT

Every exchange reading carries a stopwatch time. Acting needs a clean comparison with Binance whose reading is not older than
`[ai] reconcile_max_age_seconds` (90). An older or unclean comparison stops the "actionable" mark and stops the actor. The same
rule applies to granting a holding extension.

### 13.3 Stop-read latency - BUILT

The read of the stop from Binance no longer runs in the main loop. It runs on the advisor's side worker, right after the answer
arrives. The loop only looks at the finished result. While an answer is awaited the loop also looks once a second between its
20-second cycles, so a decision does not wait for the next cycle. A slow or stuck read costs the loop nothing; the decision
simply gets no mark.

### 13.4 Clock accuracy - BUILT

* The age of an answer is the larger of the wall-clock age and the stopwatch age, so a clock that jumps cannot make an old
  answer look new.
* The "actionable" mark ends by a stopwatch deadline held in memory. It does not survive a restart, on purpose.
* A side thread compares this machine's clock with Binance's every 30 seconds (one public read of the demo server's time).
  Acting, and granting an extension, need a recent comparison (`clock_max_age_seconds`, 120) that was quick and shows a
  difference of at most `max_clock_offset_seconds` (2). No measurement means no action.

## 14. Trade management, part 4: real Claude, acting on decisions, and holding past 24 hours - BUILT; real Claude NOT yet called

### The path of one decision

```
Python loop (every 20 s)          tracking and triggers, exactly as in section 10. No AI call in the loop.
  -> a trigger is owed             +1/+2/+3%, sharp pullback, adverse move, unusual volatility, weakening momentum,
                                   near the stop, or a holding-time review. Several at once become ONE question.
  -> limits, checked BEFORE asking cooldown 15 min, 6 questions per trade per day (then only important ones), never more
                                   than 10, daily budget with the worst-case cost of this question, pause after failures.
  -> side worker asks the advisor  one request, no tools. The model sees the trade, never a key, never Binance.
  -> the answer is UNTRUSTED text  format, allowed fields, action name, trigger id, age, length, 4-hour rule, price grid,
                                   stop only in the trade's favour, distance to the price, breakeven with costs.
  -> stop read from Binance DEMO   on the side worker; the mark lives 5 seconds.
  -> execute = true AND real mode: the actor checks everything again NOW and then uses the EXISTING cancel-first stop
                                   replacement, or the EXISTING exit of that one trade.
```

**One switch decides whether anything the advisor says changes anything:** `[ai] execute = true` together with `mode = "real"`
(in the code: `AIConfig.acts`, asked by the decision layer, the actor, the hold policy and the start script). In every other case
the checked answers are records and nothing else:

| `[ai] mode` | `execute` | Stop moved / trade closed on the advisor's word | Trade held past 24 hours |
|---|---|---|---|
| `real` | `true` | yes, after every check | yes, under the rules below |
| `real` | `false` | no (recorded only) | no: every trade is closed at 24 hours |
| `mock` | either | no: the mock's fixed test rules are never carried out | no |
| `off` | either | no advisor | no |

With `execute = false` no actor and no hold policy are even built, no holding review is asked (or paid) for, and a trade that
was extended in an earlier run is closed at the first check of the new run.

There is one pipeline. The real advisor (`src/live/claude_advisor.py`) plugs into the same place as the mock: the same request
builder, queue, reservation, time limit, one retry, checks and `decisions.jsonl`. The advisor's name must equal `[ai] mode`;
the two are never swapped, and real mode never falls back to the mock.

### What the model is asked

* **Decision:** exactly one of HOLD, UPDATE_STOP_LOSS (with a price) or EXIT, plus a short reason, as one JSON object. The
  provider is asked to hold the answer to that format; Python checks it again in any case.
* **Evidence, kept apart:** the trade (id, coin, side, real fill price, quantity, confirmed stop, entry time), prices this bot
  *observed* on the demo account (current price, best price, largest profit, pullback, distance to the stop), what *completed*
  candles show, indicators of completed 1-hour candles (RSI, MACD, ADX, ATR, EMA 20/50, Rate of Change, relative volume), the
  last completed candles, money (profit before and after costs, AI cost so far, kept apart from trading costs), the hard rules,
  the holding-time facts, and its own earlier decisions about this trade with what became of them. A current price is never
  presented as a candle close.
* **No fixed rules:** the instructions say that +1/+2/+3% are reasons to look again, not instructions, and that there is no
  fixed take-profit. Nothing in Python turns a milestone into a stop or an exit.

### Acting (`src/live/ai_actions.py`), only with `[ai] execute = true` in real mode

Before anything is sent, at that moment: execution on and armed; trading not halted; start-up check passed; reconciliation clean
and recent; clock compared and close; the mark alive; the trade still open with the same quantity and the same confirmed stop;
a price read now. For a stop: on the grid, better than the current stop, far enough from the price, at or beyond breakeven with
costs. For an exit: the execution book still holds the trade. (Until 1 January 2027 it also had to be 4 hours old; see section 31.)

Then, and only then: `executor.replace_stop` (section 4, unchanged, with its own failure handling: if the new stop cannot be
placed, the executor closes that trade rather than leave it unprotected) or the execution book closes that one trade (the
executor sells that trade's own quantity and cancels its own stop). Another strategy's share of the same Binance position is
never touched.

Records: `state_v2/actions.jsonl`. "About to act" is written before acting and the result after it. A decision is acted on at
most once. A decision from before a restart is never carried out. An action interrupted by a restart is recorded as
interrupted and is not done again; an unfinished stop replacement is finished by the executor's own start-up recovery.

After an exit by the advisor (`ai`) the same signal may open a new trade only once the strategy has a candle that closed after the
exit (section 31). After a stop-loss or time exit it may from the next hour.

### Holding past 24 hours (`src/live/extension.py`, `[hold]` in config)

* Without an extension every trade is closed at 24 hours, as before. Extensions exist only when Python acts on decisions
  (`execute = true`, real mode). With `execute = false` the 24-hour limit holds for every trade, whatever the advisor says.
* The shipped setting is `[hold] extension_enabled = false`: no trade is held past 24 hours, also with `execute = true`. It stays
  off until the manager has decided about the 24-hour rule (section 16). Switching it on is a second, separate decision.
* Shortly before the limit (45 minutes) the real advisor is asked once whether the trade may stay. A trade below +2% is not
  asked about: no answer could extend it.
* The trade stays for **one period of 4 hours** only if all of this holds: the advisor's checked answer to that review says
  keep (HOLD or a stop update), it is from **real** mode and not older than 60 minutes; profit from the real fill price is at
  least +2%; the stop is confirmed and at or beyond breakeven with costs; trading is not halted; reconciliation is clean and
  recent; the clock check passes.
* Every further period needs a new review and a new decision. No answer, a bad answer, an old answer or an EXIT means: closed
  at the end of the period it has.
* While extended, the trade is closed at once when the profit falls below +2%, the stop is no longer confirmed or no longer
  covers the costs, trading is halted, or the bot runs with `execute = false`. (A halt blocks new entries only; exits still
  run. So a halted bot does not keep a trade past its normal limit.)
* Nothing is held longer than `absolute_max_hours` (72), whatever the advisor says. "No maximum" cannot be configured.
* A trade that was closed or refused at a limit can never be extended afterwards, also after a restart (`state_v2/hold.jsonl`).
* The exchange-side stop stays in place the whole time. The stop-loss, signal-off exit, emergency stop, daily loss limit and
  reconciliation do not depend on the advisor and work when it is down.
* The mock advisor cannot extend a trade.

### Failures

| What happens | What the bot does |
|---|---|
| Real mode without a credential, or with both | Refuses to start. Never uses the mock instead. |
| Timeout, network error, provider error | Stop kept. One more try after the cooldown. Three in a row: 30-minute pause. |
| Wrong credential, rate limit | Stop kept, nothing charged, one more try. |
| Answer cut off, schema not kept, empty | Stop kept, real cost charged, one more try. |
| Refusal, bad JSON, unknown field or action, too long | Rejected. Stop kept. Not asked again for that trigger. |
| Budget, cooldown or call limit reached | The question is not sent. Stop kept. |
| Restart while asking | The question is closed as interrupted and its reservation stays charged. A late answer is never used. |
| New stop cannot be placed | The executor's existing fail-safe closes that trade (section 4). |
| Halt, account mismatch, emergency stop | The advisor is not asked and nothing it said is carried out. |

### Settings and secrets

`[ai]` and `[hold]` in `config/v2.toml`; shipped with `mode = "off"` and `execute = false`. The credential is read from
`.env.v2` only: `V2_ANTHROPIC_AUTH_TOKEN` **or** `V2_ANTHROPIC_API_KEY` (exactly one), optional `V2_ANTHROPIC_BASE_URL` for an
approved gateway. It is given to the provider's library and nothing else: not logged, not stored, not in any record.

* **How it is sent.** With the installed library (`anthropic` 2.25) the auth token and the API key are both sent the same way,
  as the header `Authorization: Bearer <value>`. A gateway that accepts a bearer token at its own https address
  (`V2_ANTHROPIC_BASE_URL`) therefore fits; a gateway that insists on an `x-api-key` header does not. Neither has been tried
  against a real service.
* **Not supported:** the login of the Claude Code terminal program, a saved profile of the `ant` command-line tool
  (`ant auth login`), and anything else that is not one of the two variables above.
* **Other programs' variables.** The library also reads plain `ANTHROPIC_...` variables by itself; one of them
  (`ANTHROPIC_CUSTOM_HEADERS`) can add headers to every request and even replace the credential. Before the library is loaded
  the bot therefore removes every `ANTHROPIC_...` variable from its own process (the start message names them; `V2_...` names
  are not touched, and nothing outside the bot's process changes). The finished client is then checked: if it would not send
  exactly this bot's credential to exactly this bot's address, real mode does not start.

### What is and is not verified

* **Verified by automated tests on this machine:** everything above, against a fake HTTP server under the real `anthropic`
  library, a fake exchange, and a stand-in advisor (`tests/test_p6_*.py`).
* **NOT verified:** real Claude has never been called. Whether the service accepts the request as built, how long it takes,
  what it costs per question, and how good its decisions are, is unknown. No decision has been carried out on the Binance demo
  account. The fake exchange proves the logic, not Binance's behaviour.
* A mock or replayed run is never proof of real AI performance.

### Demo test procedure (run by a person, step by step; nothing here starts by itself)

Each step is a config change and a restart. Go on only when the step before looks right. The emergency stop works at every step:
`python scripts/emergency_stop.py halt`.

1. **Credential.** Put the token into `.env.v2` as `V2_ANTHROPIC_AUTH_TOKEN=...` (never into chat, code or config).
   **Then one question, without trading:** `python scripts/ai_connection_test.py` shows what would be sent and the most it can
   cost, and sends nothing. With `--send` and the typed words `ASK CLAUDE` it sends exactly one question about an invented trade
   and reports whether the credential and the question were accepted, the tokens, the answer time, the cost, and whether the
   answer passes the bot's checks. It has no connection to Binance, writes no file, charges no budget and leaves `[ai] mode`
   as it is. It answers "does real Claude work with this bot at all" before execution is switched on for the next steps.
   Tests: `tests/test_s8_ai_connection_test.py` (fake provider; the script has not been run against the real service).
2. **Mock, records only.** `[ai] mode = "mock"`, `execute = false`. Start the bot. Expect `decisions.jsonl` lines with
   `"mode": "mock"` and "recorded only". This checks the machinery at no cost.
3. **Real, records only.** `mode = "real"`, `execute = false`. Start. The start message must say "REAL Claude ... is ON" and
   "Decisions are only RECORDED" and "Holding past 24h: OFF". After the first trigger check in `decisions.jsonl`:
   `"mode": "real"`, the model name, tokens, cost, latency, and a sensible reason. Nothing is done with the decision: no stop
   moves, no trade is closed on it, and no trade is held past 24 hours. Let it run for a day; compare the cost with the budget.
   If the first call fails with `bad_request`, set `structured_output = false` and report it.
   Then run `python scripts/ai_usage_report.py` (section 17): the real tokens, answer times and cost, and how close each limit
   came. No limit and no budget is raised before that report says "ENOUGH TO JUDGE" and a person has read it.
4. **Real, acting.** Only after step 3 looks right: `execute = true`. Start. Expect "Python ACTS on a decision" and
   "Holding past 24h: possible" (only if `[hold] extension_enabled` was switched on as well; shipped: off). Watch
   `actions.jsonl`; after a stop update, confirm on the Binance demo site that the trade has exactly one stop at the new price.
5. **24 hours.** Let one trade reach its limit. Check `hold.jsonl`: either a grant with its reason or a refusal with its
   reason, and that the trade was closed when the rule says so.

Stop at any surprise: `python scripts/emergency_stop.py halt`, then read `decisions.jsonl`, `actions.jsonl` and `hold.jsonl`.

## 15. All ten coins - PREPARED, tested on the fake exchange only; seven armed (BTC, ETH, XRP, SOL, ADA, DOGE, LINK), BNB, LTC and AVAX left out (CROSSED margin)

Nine of the ten strategies' trades are on BTC and ETH. The eight newer coins (BNB, XRP, SOL, ADA, DOGE, LINK, LTC, AVAX) are traded by
one strategy only, Top-3 coins, which puts a third of its capital into each of three coins.

**What decides whether a coin is traded.** The order code (`src/live/orders.py`) has always accepted the ten coins. The real switch is
`state_v2/ARMED.json`: a coin that is not listed there gets no order. That file lists BTCUSDT and ETHUSDT and was not changed.

**Ready or not** (`src/live/readiness.py`, read-only). A coin is ready when all of this holds:

| Check | Expected | Why |
|---|---|---|
| Position mode | hedge | every order names its side (LONG / SHORT) |
| Multi-assets mode | off | only the USDT balance is counted as margin |
| Leverage | 1x | the sizes and the margin check assume it |
| Margin type | ISOLATED | what BTC and ETH use; nothing else was ever tested on the demo |
| Size rules | known | quantity step, price step, smallest and largest order |
| Demo price | available | needed for the size and for the 1% price comparison |
| Order size | inside Binance's limits | for a full-size order and for a third of it |

The same check is used in three places:
1. `python scripts/coin_readiness.py`: the report for a person. It sends nothing, changes nothing and writes no file.
2. `python scripts/arm_execution.py arm`: refuses a coin that is not ready, and then writes nothing.
3. The running bot, just before every new trade (`_plan` in `src/live/executor.py`): the three settings are read from Binance again.
   A setting that differs, or a read that fails, blocks that trade and nothing is sent. Only new trades are concerned: stop-losses,
   exits and close-all never wait for it.

**Not decided here.** In December 2026 the demo account showed BNB, LTC and AVAX with margin type CROSSED and the other seven with
ISOLATED. Version 2 has no code that can change a margin type, and none was added. Until a person changes those three on Binance, or
decides that CROSSED is acceptable (then `EXPECTED_MARGIN_TYPE` is the one line to change, with tests), they stay not ready.

**Size rules.** Binance can give market orders their own rules (`MARKET_LOT_SIZE`) next to the general ones (`LOT_SIZE`). Version 2
sends market orders only, so `SymbolRules.from_exchange_info` keeps the stricter of the two and also the largest order allowed. Rules
it cannot understand leave the coin out, which makes it not tradable. Rounding is always down: a trade can be smaller than planned,
never larger. With whole-coin steps that can matter: 66.67 USDT of AVAX at about 31 USDT is 2 coins, about 6% less than planned.

**The stop-loss.** Its price is rounded to the coin's price step. An entry whose stop would sit closer than two price steps to the
entry price is blocked before anything is sent. With stops of 1.5 ATR this does not happen on any of the ten coins; it is a guard.

**Total size.** With 200 USDT per strategy the eight trading strategies need about 1,600 USDT when all are in a trade, and Pairs
trading can need more because it holds two coins. The armed total limit is 1,600: with everything on at once the last trade is
blocked by the limit. Raising the limit is a person's decision.

**Pairs trading opens both sides or none** (`Book._enter` in `src/live/book.py`, `open_together` in `src/live/executor.py`, tests in
`tests/test_s7_pairs_together.py`). It is long one coin and short the other; one side alone is a different, one-directional trade.
Each side used to be checked and opened by itself, so a second side that was blocked (below Binance's smallest order, over the total
limit, not enough margin, coin not armed, account settings not as tested) left the first one open and unhedged. Now, when a signal
that is long one coin and short another wants to open both in the same step, every check is made for both first, with nothing sent,
and the total limit and the margin are checked for the sum. One side that cannot be opened blocks both; each gets a BLOCKED record
with the reason, and the pair is asked for again in the next hour, not every cycle. A side that comes back alone while the other is
still open (after its stop-loss) is opened alone, as before. Strategies that are long in several coins (Top-3) are not concerned.

What no check can foresee: Binance refusing the second order after the first has filled. The program does not close the open side
(it has its stop-loss and its time limit, and how long a trade must stay open is the manager's rule). New trades are halted with the
source `pair`, which only a person clears, and the trade carries a critical alert that says the pair is one-sided.

**Exits before entries.** Within one signal the book now runs every exit first and then the entries. A strategy that lets go of one
coin and takes another in the same step (Top-3 changing a coin, Dual momentum switching between BTC and ETH) frees its room under the
total limit before it uses it. The decisions themselves (when to exit, when to enter, at what size) are unchanged.

**Tested** (`tests/test_s3_ten_coins.py`, fake exchange with the real rules of the ten coins): a long and a short trade on every
coin (quantity, smallest order, stop price and side, moving the stop, signal exit, a stop that fires, a refused stop, close-all),
the settings check, the size rules, the readiness report and arming. **Not tested:** a real demo order on any of the eight newer coins.

## 16. The 24-hour rule: an offline study - DONE as a study; the rule itself is unchanged

The 24-hour close is the manager's rule (`src/config.py`, `max_hold_hours = 24`). Nothing in this section changes it.
`scripts/hold_rule_study.py` runs the saved six months again under four holding rules and writes `results_hold_study/REPORT.md`:

| | Rule |
|---|---|
| A | today: closed at 24 hours (and opened again on the next candle when the signal is still on) |
| B | no 24-hour close: the strategy's exit signal (after the 4-hour minimum) or the stop-loss ends the trade |
| C1 | 24 hours, then 4 hours at a time, 72 at most, while the stop sits at breakeven with costs |
| C2 | as C1, and the trade must be, and stay, at least 2% in profit |

Each rule is run with the take-profit of the saved backtest (3 x ATR) and without one, which is how the bot trades. "A with
take-profit" is the saved backtest itself; the study compares the two, strategy by strategy, before it reports, and says so
when they differ.

**C1 and C2 are not the AI.** A fixed rule stands in for it: the trade is kept only while the strategy's own signal still points
the same way. The rows show what the limits around the AI allow and cost, not the quality of Claude's decisions, and nothing the AI
might do before 24 hours is in them.

**Breakeven or 2%.** The original requirement for staying past 24 hours was protection at breakeven (C1). The settings of the
bot also require at least 2% profit (`[hold] min_profit = 0.02`, section 14), which is C2. They are different rules with different
results. The study shows both and chooses neither.

**How it is kept away from everything else.** The engine got one optional argument, `at_limit`, used by `src/hold_study.py` only.
Without it the engine runs exactly as before; a test compares trades and equity. No strategy, no result script and no file under
`src/live` passes it or imports the study. The script refuses to write into `data/`, `results/`, the state folders or the code.
See `tests/test_s4_hold_study.py`.

## 17. Measuring the AI before raising anything - BUILT as a read-only report; no real figures yet

The limits around the advisor are first values: 1 USD per day, at most 10 questions per trade per day (only important ones from
the 6th), answers of at most 3,000 tokens, 45 seconds per answer. None of them is raised on a guess.

**1 January 2027: the daily budget is 15 USD (owner's choice).** On 31 December the 1 USD was used up at about 16:15 UTC and Claude was not
asked again until midnight. One question is counted at 0.08 to 0.09 USD at most (measured on built examples), and 12 trades were open at
some time that day, so 10 questions for each of them come to about 11 USD at the very most. At 15 USD the limit per trade is what
normally ends the questions, and the budget is the stop behind it. The other limits are unchanged.

`python scripts/ai_usage_report.py` (`src/live/ai_usage.py`) reads `state_v2/decisions.jsonl`, where the bot records every
question it sent, and shows:

| Figure | From the records |
|---|---|
| Tokens in and out per question | middle value, 95% mark, largest, total |
| Time per answer | middle value, 95% mark, slowest; how many came close to or passed the time limit |
| Cost | per question and per UTC day, as a share of the daily budget; questions not asked because the budget was used up |
| Questions per trade per day | the most on one trade; how often the limits held a question back |
| What went wrong | answers cut off at the length limit, no answer in time, lost answers, rejected answers |

It ends with one of two lines. "NOT ENOUGH TO JUDGE YET" when there are fewer than 30 billed answers, 2 days or 3 trades. Otherwise
"ENOUGH TO JUDGE", with the limits that were reached or came within 80%, or the plain statement that none was.

The report sends no question, needs no key, changes no setting and writes no file; it does not repair or move a damaged line of
the log. With `mode = "off"` (the shipped setting) or `"mock"` there is nothing real to measure, and it says exactly that. Real
figures need the stage "real, records only" of section 14, which has to be approved first. See `tests/test_s5_ai_usage.py`.

## 18. Running on a server with Coolify - PREPARED; the Docker build is checked by GitHub, the server itself is not checked yet

What is in the repository for this: `docker-compose.coolify.yml`, the dashboard password, and `/healthz`.

* **Why a separate compose file.** `docker-compose.yml` is for a plain server: it reads `.env.v2` from the folder, keeps the records in the
  folder `./state_v2` and opens the dashboard only to the server itself. Under Coolify there is no `.env.v2` (it is never in the repository),
  the dashboard is reached through Coolify's proxy, and a named volume gets the right owner by itself. So the Coolify file names every value
  it needs (`${NAME:?}` = Coolify refuses to deploy while it is empty), has no `ports:`, and keeps the records in the volume `state_v2`.
* **The dashboard password.** Behind a proxy the page can be reached by anyone who knows the address. With `V2_DASHBOARD_PASSWORD` set, the
  server answers 401 to every request without the right name and password (HTTP Basic, compared in constant time). The password is read in
  `settings.py` only, is kept out of `repr`, and is on the list of values that are cut out of every log line. Without a password nothing
  changes; a start on a non-local address without one prints a warning. In the Coolify file the password may be left empty (the owner's
  choice, 30 December 2026): the page then shows the balance and the trades to anyone who has the address, and can still change nothing. Over plain `http://` the password travels unencrypted: give the
  service an `https://` domain in Coolify.
* **`/healthz`** is what Docker's health check asks. It needs no password and answers only `{"ok": true}`.
* **Records.** They are not in the repository. A new server starts with an empty `state_v2` volume: the first start needs an empty demo
  account, and the coins are armed again (`python scripts/arm_execution.py arm --symbols ... --yes` in the container's terminal, then a
  restart). Deleting the volume, or the Coolify resource with its volumes, deletes the records.
* **One bot per demo account.** The "one program at a time" note only sees programs that share one records folder. A bot on a server and a
  bot on a PC do not see each other: the second one finds positions it cannot explain and stops trading. Stop the other one first.
* **Deploys.** Coolify does not do rolling updates for compose resources: the old container is stopped, then the new one starts. An orderly
  stop removes the "program at work" note; after a hard stop the new container waits until the note is three minutes old.

Order of the first deploy: 1. stop every other bot on this demo account; 2. deploy with `V2_EXECUTION_MODE=off` and read the dashboard
(connections green, account empty, first start passed); 3. set `V2_EXECUTION_MODE=demo` and redeploy; 4. arm in the terminal; 5. restart.

## 19. Real Claude through a Claude subscription - BUILT, off; tested with a fake program only, not yet run against Claude

The owner wants the advisor to use a Claude subscription and not an API credential billed per question (30 December 2026).

* **What is allowed.** Anthropic's documentation: `claude setup-token` makes a one-year token "for CI pipelines, scripts, or other
  environments where interactive browser login isn't available"; the subscription login is "designed to support ordinary use of Claude
  Code and other native Anthropic applications"; programs that talk to Claude themselves "should use API key authentication". So a
  subscription token may be used by the unmodified Claude Code program and must not be sent by this bot's own code. The documentation
  also says plan limits "assume ordinary, individual usage"; it does not say whether a bot that runs all day counts. That judgement is
  the owner's.
* **How it is built.** `[ai] provider = "claude_code"` (or `V2_AI_PROVIDER=claude_code`, which wins over the file) chooses a second door:
  `claude_code_advisor.py` starts the `claude` program once per question (`-p`, JSON output, the same instructions, the same answer
  format) and reads the one result it prints. `claude_advisor.build` hands over to it; the API door refuses this provider, and the
  subscription token has its own name (`V2_CLAUDE_CODE_OAUTH_TOKEN`), so it cannot end up in an API request by mistake.
* **What the program gets.** No tools (`--tools ""`), no settings, plugins, MCP servers or commands of anyone, no saved session,
  permission mode "dontAsk". An empty folder and a home folder of its own. An environment made from a short fixed list (PATH and the
  like) plus the token: no `V2_...` name, so no Binance key and no dashboard password. It cannot read the bot's folder or records.
* **What comes back** is untrusted text and goes through `decisions.check` and every later check exactly like the other advisors'.
  Nothing about acting changes: `[ai] execute`, the actor and the hold policy are as in section 14.
* **Money and limits.** Nothing is billed per question. The program reports what the question would have cost at API prices; that is
  recorded as the cost, so `daily_budget_usd` also limits how much of the subscription the bot uses. The subscription's own limits are
  shared with the owner's own use of Claude: when they are reached the bot gets no answer ("rate_limit"), the stop-loss stays, and
  stops, strategy exits and the 24-hour close go on as always.
* **On the server.** The Docker image carries a fixed version of the program (`CLAUDE_CODE_VERSION` in the Dockerfile) that does not
  update itself. The Coolify file passes `V2_AI_PROVIDER` and `V2_CLAUDE_CODE_OAUTH_TOKEN` (both empty until this step).
* **Not known yet:** whether the real program answers in the expected shape with a real token (the fields were read from a refused
  made-up token and from the documentation), how long one question takes (the program's own start is part of the time limit), and
  whether the model name in `[ai] model` is available to the subscription. The one-question test answers all three.

Order, each step only after the one before was looked at: 1. one question about an invented trade (`scripts/ai_connection_test.py --send`);
2. real mode with `execute = false` (records only); 3. `scripts/ai_usage_report.py`; 4. only then a decision about acting.

**Switches on a server (30 December 2026).** Three names in the environment win over `[ai]` in the file: `V2_AI_PROVIDER`, `V2_AI_MODE`
and `V2_AI_EXECUTE`. They are separate on purpose: `V2_AI_MODE=real` alone asks Claude and only records; acting (moving the stop-loss,
closing that one trade) needs `V2_AI_EXECUTE=true` as well, spelled exactly. Staying past 24 hours (`[hold] extension_enabled`) has no
name in the environment and stays a setting of the file. The first question to real Claude was asked on the server on 30 December 2026
through the subscription door (3.0 seconds, 3,838 tokens in, 239 out, HOLD, accepted by the checks). Acting on a decision has still
only been tested on the fake exchange: the first real stop move or exit on the demo account is to be looked at afterwards.

## 20. When Claude is asked, and what it is told (30 December 2026)

**When.** Never on a timer. A question is sent only when a trigger of `[manage]` fires for an OPEN trade: a profit milestone (+1%, +2%,
+3%), a sharp pullback from the best price, the price nearing the stop, a sharp adverse 1-hour candle, unusual volatility, momentum
turning against the trade, or (only with `[hold] extension_enabled`) the holding-time review. Triggers of one trade within
`cooldown_minutes` (15) become ONE question. From the 6th question about a trade in a day only the important triggers are asked about;
the 10th is the last. With no open trade nothing is asked. Every question that is not sent is written down with its reason.

**What.** Until this date a question carried the one trade only: position, observed prices, 1-minute extremes, milestones, 1-hour
indicators, the last 24 one-hour candles, costs, rules and the earlier decisions. It did not say which strategy had opened the trade or
why, whether that strategy's signal was still on, that a trade was one side of a pair, what else was open, or how the account stood.
`src/live/context.py` now adds, from what the bot already holds in memory (no new data source, no new request to anyone):

| Part | What it holds |
|---|---|
| `context.strategy` | the strategy's idea, its own entry and exit rule, and its readings now (the dashboard's figures; is its signal still on) |
| `context.pair` | for a hedge: the other side, and the result of both sides together |
| `context.other_trades` | every other open trade with side, profit and confirmed stop |
| `context.account` | today's loss against the daily limit, open exposure against its cap |
| `context.market` | this coin's indicators on 4-hour candles, and BTC's on 1 hour and 4 hours |

It is worked out only at the moment a question is asked, is not kept in the trigger record, and a part that fails is sent as
`{"unknown": ...}` instead of stopping the question. The file only reads. Size: about 1,300 to 1,800 more input tokens per question, and
about 550 for the longer instructions (measured on built examples, not yet on the server).

**Still not told.** News, order-book depth, open interest, and anything Claude could look up by itself: it is given no tools on purpose.

**Open choice for the owner.** An EXIT about one side of a pair closes that side only, as a stop-loss on one side always has. Claude is
now told so and asked to judge the pair as a whole. Whether an EXIT should close BOTH sides is not decided and not built.

## 21. The 24-hour close: two switches for the owner (30 December 2026) - BUILT, both off in the file

The file as shipped still closes every trade 24 hours after its fill. On 30 December 2026 the owner asked for trades to be able to stay
longer, and asked whether the rule is worth keeping at all. Two separate switches now exist; neither changes anything until it is set.

| Switch (server) | Setting in `[hold]` | What it does |
|---|---|---|
| `V2_TIME_LIMIT=false` | `time_limit_enabled = false` | DEMO trades have no 24-hour close. A trade ends by its stop-loss, its strategy's exit signal (after the 4-hour minimum), or a checked EXIT of Claude. No question is asked for staying. |
| `V2_HOLD_EXTENSION=true` | `extension_enabled = true` | The 24-hour close stays. 45 minutes before it Claude is asked; a trade it says to keep stays 4 hours at a time, 72 at most, only with at least 2% profit and a confirmed stop at or beyond breakeven with costs. One question per period. |

The two cannot be set together (the bot refuses to start: without a limit there is nothing to extend). Both need nothing else changed:
stop-loss, emergency stop, daily loss limit, exposure cap and reconciliation are the same. Only the demo trades are
affected; the backtest keeps `max_hold_hours = 24`.

What the holding study (section 16, `results_hold_study/REPORT.md`, six months, no AI, without take-profit) says about them:

| Rule | Net result | Fees | Trades |
|---|---:|---:|---:|
| A: closed at 24 hours (today) | -1,541 | 787 | 1,407 |
| B: no time limit (`V2_TIME_LIMIT=false`) | -853 | 156 | 360 |
| C2: extension with breakeven and 2% (`V2_HOLD_EXTENSION=true` as configured) | -1,578 | 704 | 1,240 |

Most of A's extra loss is fees: a trade closed at 24 hours whose signal is still on is opened again on the next candle. Limits of that
study: one period, every rule lost money in it, the longest trade under B stayed open 150 days, and nothing Claude does is in it.
With no time limit, positions live longer, so the total exposure cap is reached more often and can refuse new entries.

## 22. Dashboard, third look, and the "Confidence" column (30 December 2026)

The owner asked for a different look and found "Confidence" confusing: it was a High/Medium/Low grade that mixed the signal strength
with the backtest of the strategy. The page now has a side rail (sections, connections, AI status), serif headings, midnight navy with
a brass accent, and one sentence under each section title that says what the section shows. The column is now **Signal at entry**: the
strategy's own signal strength (0 to 100) at the moment that trade opened, as a bar and a number, and "n/a" for a strategy that has no
strength (volatility targeting is always in the market). The backtest stays where it belongs, on the Strategies tab. The bot still
sends the old grade in its data; the page no longer shows it. Where the demo book has no time limit the page says "no limit" instead
of a countdown. Looked at in a browser with sample trades (dark, light, narrow); not yet seen with real trades.

## 23. Short selling: an owner switch (30 December 2026) - BUILT, off in the file; tested with a fake exchange only

**Why.** Eight of the nine strategies only ever buy: signal on = long, signal off = no trade. Only Pairs trading sells short (one
coin against the other). In a falling market such a bot can only lose or wait. The owner asked for both directions.

**What the bot trades.** USD-M futures on the Binance DEMO account, nothing else. The order code cannot touch spot; the spot demo
account is only read for its balances. Funding carry, the one strategy that needs a spot purchase, is not executed on demo.

**The switch.** `V2_SHORTS` on a server, or `shorts` in `[strategies]` of `config/v2.toml`. Off in the file.

| Value | Meaning |
|---|---|
| empty or `false` | every strategy exactly as before (the bot builds the untouched strategy classes) |
| `true` | the five strategies below may also sell short |
| numbers, for example `1,6,8` | only those of the five |
| anything else | the bot refuses to start |

| Strategy | Buys when (unchanged) | Sells short when (new, the mirror image) | A short trade ends when |
|---|---|---|---|
| 1 Trend following | price above the 50-day average, and that above the 200-day | price below the 50-day, and that below the 200-day | either stops being true |
| 2 Mean reversion | price below the lower band, RSI under 35 | price above the upper band, RSI over 65 | price back under the 20-day average |
| 6 Dual momentum | the stronger of BTC and ETH, if its 30-day return is above zero | neither coin is above zero: the weaker one | a coin turns positive, or the other becomes the weaker |
| 7 MVRV | MVRV below 1 | MVRV above 2.5 | MVRV below 1 |
| 8 Fear & Greed | index at 25 or lower | index at 75 or higher | index at 45 or lower |

Not in the switch: Volatility targeting (it has no direction, only a size), Pairs trading (already long one coin and short the other),
Funding carry (a hedge), and Top-3 (a short side splits its 200 USDT over six trades of 33 USDT, under the smallest BTC order of 50).

**How it is built.** `src/strategies/variants.py` holds one class per strategy that inherits the strategy and adds the short rule. No
strategy file changed. `variants.active(())` returns the same objects as `strategies.get()`; the tests compare every answer of a
variant without the option with its strategy. The stop-loss, the 4-hour minimum, the exposure caps, the order checks and Claude's
checks are the same for a short trade as for a long one; they were already direction-aware for Pairs trading. The money per strategy
does not change, so the worst-case exposure (1,600 USDT) does not change.

**Two trades, not a pair.** A signal that is long one coin and short another used to mean Pairs trading: both sides open together or
not at all, and Claude is told the trade is one side of a hedge. Trend following with the switch on can be long ETH and short BTC
for unrelated reasons. Such a strategy says so (`independent_sides`), its signal carries `hedge = False`, each side is checked and
opened by itself, and Claude is not told it is a pair. Pairs trading is unchanged.

**What is explained.** The strategy description (dashboard, and the question to Claude) names both sides ("To buy: ... To sell
short: ..."). The readings of a short trade are the short conditions with their own strength; with nothing on, both sets are shown.

**The evidence, and its limit.** `scripts/variants_study.py` (offline, `results_variants_study/REPORT.md`), six months to 20 December
2026, 1,000 USDT per strategy, no time limit:

| | Today | With short selling | On seven coins | Seven coins and short selling |
|---|---:|---:|---:|---:|
| All strategies together (USDT) | -853 | -152 | -1,225 | -754 |

In that period BTC fell 26% and six of the seven coins fell. Any short sale looks good in such a period. 535 of the 700 USDT
improvement come from 13 short trades of Dual momentum, and 120 from ONE trade of Fear & Greed; the short side of Mean reversion lost
106. This is one period and a handful of trades: it shows that the short side would have helped in a fall, not that the rules have an
edge. Trading every strategy on all seven coins made the total worse (Dual momentum went from +378 to -323), and at 200 USDT a strategy
seven coins means 29 USDT a trade, under the smallest BTC order: that part was studied and NOT built.

**Not checked:** a short trade of these strategies on the real demo exchange (only the fake exchange and Pairs trading's own demo
history), and the short rules in a rising market.

**Later the same day: the look of section 22 was taken back.** The owner preferred the look before it (top bar, teal and violet), so the
page has that look again. What section 22 changed in content stays: the **Signal at entry** column instead of "Confidence", and "no
limit" where the demo book has no time limit.

## 24. The account value now counts open trades (31 December 2026) - FIXED; tested with a fake exchange, not yet seen on the server

**What was wrong.** After the first night of demo trading the closed trades stood at -6.11 USDT and the open trades at +9.88 USDT, and
the dashboard said "Total P&L -6.07". The bot took the open profit and loss from Binance's balance answer (`crossUnPnl`). That figure
counts CROSSED positions only, and Version 2 trades ISOLATED. So equity was the wallet alone, in three places: the account value, the
total P&L, and the 2% daily loss limit, which did not see an open loss.

**The fix.** The positions answer (`positionRisk`), which the bot reads anyway, states the open profit and loss of every position.
`parse_exchange_state` adds them up for USDT positions (`unrealized`), and `with_position_pnl` puts that figure in place of
`crossUnPnl` before equity is worked out. Crossed positions are in the positions answer too, so nothing is counted twice. Where Binance
does not state the figure for an open position, nothing changes (the old figure is used). No new request is sent to Binance.

**What changes for the owner.** The dashboard total includes open trades. The daily loss limit is stricter than before: an open loss
now counts toward the 2%, as the design always said ("fraction of futures equity").

## 25. A moved stop-loss closed the trade at once (31 December 2026) - FIXED; tested with a fake exchange, not yet seen on the server

**What was wrong.** On 30 and 31 December the advisor moved the stop-loss of two winning Top-3 trades up (BTC long at 22:28 UTC, ETH long
at 01:38 UTC). Both were closed at market seconds later, recorded as "stop-loss", although the price was far above the new stop (ETH:
new stop 1,589.50, sold at 1,639.72). The book checks the 1h candles since the entry for a low under the stop, so that a stop reached
while the program was off is not missed. After a move it compared those OLD candles with the NEW stop. A trade whose stop is raised past
its own entry has always been lower than that at some hour since it opened, so every such move ended the trade. A stop update worked as
an exit. Both trades closed in profit (+1.22 and +2.48 USDT) and were opened again an hour later, at the cost of two more fees.

**The fix.** The executor writes the time of the move next to the new stop (`sl_since`, in the book position). The candle check counts
only candles that opened at or after it, the same rule as for the entry fill (section on the entry candle). The live price, checked every
cycle, and the stop order on Binance are unchanged, so a moved stop that is really reached closes the trade as before.

**What changes for the owner.** A stop moved by the advisor now only protects the trade; it no longer closes it. Tests:
`tests/test_s14_moved_stop_candles.py` (the executor test fails without the fix, exactly as on the server).

## 26. The activity log on the dashboard (31 December 2026) - BUILT; display only

**Why.** The owner asked where the result comes from, why trades opened and closed, and how much Claude was used, and wanted to read
that on the page. The "Signal at entry" column is gone from both tables (the figure stays in a trade's detail panel).

**What it shows.** A new tab, **Activity log**, with three parts:

1. *Where the result comes from*: per strategy, closed trades and open trades side by side, with one sentence that says how many
   strategies are in profit, what all long and all short trades made, and whether several open trades are the same bet.
2. *How much Claude was used*: per UTC day, questions sent, what it answered (hold, move stop, exit), answers not used, questions
   without an answer, triggers that were not asked (question limit or budget), what was really carried out, and the cost.
3. *The log*: one plain sentence per event, newest first: a trade opened (with the strategy's reason), a trade closed (result and
   reason), every question to Claude (why it was asked, how the trade stood, its answer, its own reason, and whether the stop was
   really moved or the trade really closed), entries that were blocked (the same one every hour is one line with a count), orders
   Binance did not take, and restarts. A line can be selected to open its trade.

The open and closed tables have a **Claude** column in place of "Signal at entry" (for example "2 asked: 1 hold, 1 stop move"), and a
trade's detail panel tells its story in order ("What happened in this trade").

**How.** `src/live/activity.py` builds the log from records the bot keeps anyway: the dashboard's trade rows, `decisions.jsonl`,
`triggers.jsonl`, `actions.jsonl`, the order journal and the book's events. It only reads what it is handed: no file, no network, no
order. The monitor rebuilds it with each snapshot and serves it at `/api/activity` (read-only, like every other address); the page
fetches it only when `desk.activity_version` changes. If it cannot be built, the last one stays and trading is not affected. The newest
400 lines are kept on the page. A close that happened right after a stop move and far from the stop (section 25) is described as what it
was, not as a stop-loss that was reached. Tests: `tests/test_s15_activity_log.py`.

## 27. Waiting after a stop-loss: an offline study (31 December 2026) - STUDY ONLY, no rule changed

**The question.** On the demo account Dual momentum was stopped out of a BTC short twice and sold short again an hour later each time.
Would it be better to wait after a stop-loss before the same trade is opened again?

**What was tried.** `scripts/stop_wait_study.py` (report: `results_stop_wait_study/REPORT.md`) runs the strategies as the demo server
runs them, on the saved six months to 20 December 2026, with eight rules: today's (again from the next hour), a wait of 4, 12, 24, 48,
72 or 168 hours, and "not until the signal has changed". The engine has a research-only switch for it (`stop_wait_hours`), off unless
the study passes it, like `at_limit`.

**What it found (no 24-hour close, 1,000 USDT per strategy).** All strategies together: today -322; wait 4 h +1; 12 h -26; 24 h -179;
48 h -344; 72 h -101; 7 days -20; until the signal changes +177. The figures do not move steadily with the wait. Trades that today's
rule opened again within 24 hours after a stop-loss: 196, of which 60 won, together -502; but Dual momentum's eight such trades made
+760, and Dual momentum earns less with every wait (+902 today, +146 with "until the signal changes").

**Decision.** Nothing is changed. It is one falling period; most of the gain comes from long-only strategies trading less while prices
fell; and the one strategy with a clear profit is hurt by every wait. The question is open until it has been asked of a longer history
with rising and falling markets. Tests: `tests/test_s16_stop_wait_study.py`.

## 28. Stop-loss 1.5 x ATR and take-profit 3 x ATR; Claude gives the signal, the bot calculates (31 December 2026) - BUILT, always on

**The owner's rule.** The distances are fixed: stop-loss 1.5 x ATR, take-profit 3 x ATR. Claude says whether the trade goes on; the bot
works out the new prices. There is no switch for it. It replaces two earlier rules: "Version 2 has no take-profit", and (sections on the
advisor above) that Claude names the new stop price itself.

| When | What happens |
|---|---|
| A trade opens | Stop-loss 1.5 x ATR and take-profit 3 x ATR of the strategy's own candles, both counted from the real fill price |
| A trigger fires | Claude is asked, with the full picture, and answers **HOLD** or **EXIT** |
| HOLD | The bot counts both distances again from the current price, with the newest ATR. Each price moves only if that is better for the trade |
| EXIT | The bot closes the trade, at any age (section 31) |
| Three quarters of the way to the take-profit are covered | New trigger `near_target`: Claude is asked before the take-profit is reached |
| The take-profit is reached | The bot closes the trade at the market, without asking |

**Details.**

* The take-profit is a price the bot watches on the live demo price every cycle. It is not an order on Binance: the stop-loss stays the only
  protective order. If the bot is not running, the stop still protects the trade, but no profit is taken until it is back.
* Better means: the stop only tightens, the take-profit only moves further in the trade's favour. A HOLD after a fall changes nothing. A stop
  move under 0.1% of the price is left out, because every move cancels and places an order.
* A HOLD that moves the stop goes through every check a named stop went through (halt, clean comparison with Binance, clock, armed,
  same quantity, same stop, fresh price) and the same cancel-first replacement. If the stop cannot be moved, the take-profit stays too.
* The new stop need not clear breakeven: 1.5 x ATR behind a small profit is still under the entry, but closer than before.
  `stop_must_clear_breakeven` only concerns the mock advisor, which still names stops for testing and is never carried out. An answer of
  Claude that names a stop is thrown away (`names_a_price`); the answer format has no field for a price.
* Because each HOLD moves the take-profit further away, a trade in a long move ends by the following stop, by EXIT, or at the last
  take-profit when no HOLD came in time (for example when the daily question budget is used up).
* The holding-time extension (off on the demo server, which has no time limit) still needs a stop past breakeven.
* Trades opened before this rule get a take-profit at the next comparison with Binance: twice their own first stop distance.
* One side of a pair (strategy 10) can reach its take-profit alone, as it could already be stopped out alone.

**What the saved backtests say.** On the six months to 20 December 2026 the fixed take-profit did not help: all strategies together -999
with it against -853 without it (no time limit), and -1,602 against -1,541 with the 24-hour close. Claude's HOLD, which moves the
take-profit on, cannot be backtested. So whether this rule earns more is to be read from the demo results.

Tests: `tests/test_s17_take_profit.py`.

## 29. The trade monitor: one Discord report per closed trade (31 December 2026) - BUILT; tested with made-up records and a fake Discord

A separate program in `trade_monitor/`, asked for by the owner. It watches, and it reports a trade once, after that trade has closed.

* **No change to the bot.** Version 2's records already hold the whole life of a trade, so no event logging was added. The monitor reads them
  (`demo_exec/exec_legs.json`, `exec_journal.json`, `triggers.jsonl`, `decisions.jsonl`, `actions.jsonl`, `safety_events.json`) and
  imports nothing from `src/`. If one of these files changes its shape, `tests/test_s18_trade_monitor_real_records.py` fails: it runs the real order code
  on the fake exchange and lets the monitor read the result.
* **No way to interfere.** No exchange client, no Claude client, no keys. In Docker it gets the state folder read-only and has an image of its own.
  `trades.db` is never opened as a database (that would take a lock); its bytes are read when trades were missed.
* **Its own memory** is `monitor.db` in its own folder: what was read, up to where, and one report row per trade (primary key: environment and trade id).
* **Exactly one report.** "Sending" is saved before the message goes out. Certainly not arrived: tried again. Perhaps arrived (no answer came back): not
  sent again by itself, listed as "unconfirmed" for a person. Discord offers no key that would make a repeated message harmless.
* **The figures** are those of section 5 (this trade's own fills, fees and funding), not Binance's position-wide "realized PnL".
* **Demo trades only** (see section 30). LIVE is prepared and tested, but Version 2 has no live mode.

Not tested: a real Discord channel (no webhook was available) and the Docker image on the server.

Tests: `trade_monitor/tests/`, `tests/test_s18_trade_monitor_real_records.py`. Use: `trade_monitor/README.md`.

## 30. Demo trades only: the simulated paper trades are gone (31 December 2026) - BUILT, always on

Until this day the bot kept a second, simulated set of trades beside the demo trades: 1,000 USD per strategy at production prices with estimated costs,
no orders. The owner wants demo trades only. There is no switch for it.

* **Removed:** the simulated book in `monitor.py`, its lines in the strategy table, its account figures on the dashboard, `reference_capital` and
  `enter_existing_signals` in `config/v2.toml`, and the PAPER trades of the trade monitor.
* **Not touched:** the demo executor. It always had a book, prices and records of its own (`demo_exec/`) and took nothing from the simulated one.
  `book.py` stays: it holds the trading rules, and the demo executor and the dry run each work with a book of their own.
* **Without demo execution** (no keys, not armed, or `V2_EXECUTION_MODE=off`) there are no trades at all. The dashboard says so and still shows signals.
* **Old records are kept.** `state_v2/live_state.json` stays on the disk as it was, never read or written again. The rows of old paper trades stay in the trade
  monitor's own database, not shown and not reported. `TRADE_MONITOR_REPORT=PAPER` is refused.
* `V2_EXECUTION_MODE=dryrun` still exists. It is off unless it is set: it writes down the orders that would be sent, and nothing else.

Tests: `tests/test_live_monitor.py`, `tests/test_live_dashboard_separation.py`, `trade_monitor/tests/`.

## 31. Claude can close a trade at any time (1 January 2027) - BUILT, always on; tested with a fake exchange only

**Why.** From 30 December to 1 January Claude answered 51 questions on the demo server and never once said EXIT. Three things stood in the way:

| What | Before | Now |
|---|---|---|
| Age of the trade | An EXIT in the first 4 hours was refused, and the question said so. 25 of the 48 HOLDs were given in that time | EXIT is allowed at any age |
| After an EXIT | The same signal opened the trade again at the next full hour, with new fees | It waits until the strategy has a candle that closed after the exit: up to 4 hours or 1 day, depending on the strategy |
| The instructions | Leaned to HOLD. "The strategy still wants it" and "the stop caps the loss" were given as reasons | HOLD is not the default. Two clear signs of a turn mean EXIT for strategies on 4-hour candles; strategies on daily candles and trades with a stop past breakeven get more room |

The 4-hour minimum for the strategies' own exit signals (`ExecConfig.min_hold_hours`, the manager's rule) is unchanged. So are the stop-loss, the
take-profit, the 24-hour limit and the re-entry after a stop-loss.

**What was measured.** The live rules were run over the saved candles (25 June to 21 December 2026). At moments where the bot would have asked, the real
model got the question with the new instructions. The figure is what closing was worth against holding over the next 72 hours, with costs, in percent
of the position:

| Instructions | Moments | EXIT | Worth where it said EXIT |
|---|---|---|---|
| First draft ("close on two signs", all strategies) | 170 | 56 (33%) | +0.04 (+-0.37). Falling months +0.21, calm months -0.36 |
| As shipped, on 140 moments not used before | 140 | 33 (24%) | +0.09 (+-0.20). Falling months +0.16, calm months -0.07 |

Over all 140 moments: always HOLD -0.354%, following Claude -0.333%. **That difference is far smaller than its uncertainty.** The change lets Claude
close and did no measurable harm; it is not shown to earn more. Closing at every one of the 3,030 moments would have lost 0.05% to 0.10% on average, because a few
large winners pay for the many small losses.

**Limits.** One question per moment was replayed, not a whole trade with all its questions. The model may have seen news of those months in its training. Production
candles stand in for demo prices.

Tests: `tests/test_live_book.py` (the wait), `tests/test_p6_actions.py` (a young trade is closed), `tests/test_p6_real_advisor.py`.
