# Strategy Lab, Version 2

A Python bot that trades nine rule-based crypto strategies on a **Binance Demo** futures account (virtual funds). The strategies decide what to buy or sell short.
Claude is asked about open trades at important moments and answers HOLD or EXIT. Python checks every answer, calculates every price and sends every order.

**No real money.** Orders can only go to `demo-fapi.binance.com`. Any other trading host is refused, and there is no setting that changes this.

## Status on 31 December 2026

| Part | State |
|---|---|
| Backtest of the nine strategies (six months) | done; it does **not** show a profit overall ([see below](#what-the-backtests-say)) |
| Trading on Binance Demo | running on a server since 30 December 2026, on seven coins |
| Buying and selling short | both: Pairs trading always, five more strategies when switched on |
| Stop-loss 1.5 x ATR and take-profit 3 x ATR on every trade | running |
| Claude as adviser on open trades | running, and the bot acts on its checked answers |
| Dashboard with activity log | running |
| Discord report after each closed trade | running ([trade_monitor](trade_monitor/README.md)) |
| Trading with real money | not built |

As downloaded, everything that can trade or cost money is **off**. You switch it on with [settings](#settings).

## How it works

1. **Market data.** Binance's public candles and prices, the Fear & Greed index and the on-chain value MVRV. Prices are read every 20 seconds.
2. **Signals.** Each strategy looks at closed candles only and says long, short or nothing.
3. **Checks.** Before an order: is the coin allowed, is there room under the limits, do the demo and the real price agree within 1%, are the account settings right.
4. **Entry.** A market order, then a stop-loss order on Binance, counted from the real fill price.
5. **Watching.** The bot checks stop-loss and take-profit on the demo price and compares its records with Binance.
6. **Claude.** Only when something important happens to an open trade ([when exactly](#claude)).
7. **Exit.** Stop-loss, take-profit, the strategy's own exit signal, a checked EXIT from Claude, or the 24-hour limit if it is on.
8. **Records.** Every trade, order and answer is saved. The dashboard shows them, and the trade monitor sends one Discord report per closed trade.

## The strategies

| No. | Strategy | Coins | Candles | Buys when | Can sell short |
|---|---|---|---|---|---|
| 1 | Trend following | BTC, ETH | 1 day | the price is above its 50-day average, and that is above the 200-day average | with `V2_SHORTS` |
| 2 | Mean reversion | BTC | 1 day | the price fell sharply: under the lower Bollinger band, with RSI under 35 | with `V2_SHORTS` |
| 3 | Volatility targeting | BTC | 1 day | always; the position is smaller when the market is wilder | no |
| 4 | Funding carry | BTC, ETH | 1 day | funding pays enough (buys spot, sells the future) | simulated only, never sent to Binance |
| 6 | Dual momentum | BTC, ETH | 4 hours | it is the stronger of the two, and is up over 30 days | with `V2_SHORTS` |
| 7 | On-chain value (MVRV) | BTC | 1 day | MVRV is under 1 | with `V2_SHORTS` |
| 8 | Fear & Greed | BTC | 1 day | the index is at 25 or lower (extreme fear) | with `V2_SHORTS` |
| 9 | Top-3 coins | ranks 10 coins | 4 hours | it is one of the three best coins of the last 7 days | no |
| 10 | Pairs trading | ETH and BTC | 1 day | the two have moved unusually far apart: buys the cheap one, sells the other short | always |

Number 5, News trading, is archived: it never had usable news data. Its code is kept in `src/strategies/archive/` and is not part of anything that runs.

**Coins.** Ten coins are prepared: BTC, ETH, BNB, XRP, SOL, ADA, DOGE, LINK, LTC and AVAX. Seven may be traded on the demo account. BNB, LTC and AVAX are left out because
their margin type there is Crossed, and the bot was tested with Isolated only. If Top-3 picks one of those three, that trade is blocked.

## The rules of a trade

| Rule | Value |
|---|---|
| Size | equal money per strategy, no leverage (1x), isolated margin. Demo server: 200 USDT per strategy, 1,600 USDT in total |
| Stop-loss | 1.5 x ATR from the entry price. An order on Binance, so it also works while the bot is off |
| Take-profit | 3 x ATR from the entry price. The bot watches it and closes at the market; it is not an order on Binance |
| After a HOLD from Claude | the bot calculates both again from the current price. Each moves only if that is better for the trade; the stop is never loosened |
| Strategy exit signal | counts from 4 hours after the entry |
| EXIT from Claude | at any time |
| Time limit | 24 hours by default; the demo server runs without it (`V2_TIME_LIMIT=false`) |
| New trade after an exit | possible from the next hour, if the signal is still there. After an EXIT from Claude: from the strategy's next candle |
| Daily loss limit | 2% of the account: no new trades until a person resumes. Open trades stay protected |

ATR is the average size of a candle, measured on the strategy's own candles (1 day or 4 hours).

## Claude

* **When it is asked:** an open trade reaches +1%, +2% or +3%, falls back sharply from its best price, moves sharply against us, comes close to its stop-loss or
  take-profit, turns unusually wild, or loses momentum. Never on a timer, and never when no trade is open.
  (Only with `V2_HOLD_EXTENSION` it is also asked shortly before the time limit.)
* **What it sees:** the trade, the strategy and its reasons, indicators on 1-hour and 4-hour candles, BTC, the other open trades, the account and its own earlier answers.
* **What it may say:** HOLD or EXIT, with a reason. An answer that names a price is thrown away.
* **What it cannot do:** open a trade, choose a price or size, or reach Binance. It never gets a Binance key.
* **Limits:** 15 minutes between questions about one trade, 10 questions per trade per day, 15 USD per day (`[ai]` in [config/v2.toml](config/v2.toml)).
* **If it does not answer:** nothing changes. Stop-loss, take-profit and strategy exits go on as usual.

It can be reached with an API credential, or with a Claude subscription through the Claude Code program (`V2_AI_PROVIDER=claude_code`).

`python scripts/ai_connection_test.py` shows one example question; with `--send` it asks it, about an invented trade. `python scripts/ai_usage_report.py` shows what
Claude has used.

## Start it on your computer

You need Python 3.11 or newer.

```bash
pip install -r requirements.txt
python scripts/run_live.py             # dashboard at http://127.0.0.1:8766
python scripts/run_live.py --once      # one round as text, without the dashboard
```

Without keys the bot makes no trades. It follows the real market and shows what each strategy signals. Nothing is simulated: the only trades are
those on Binance Demo.

### Trade on Binance Demo

Use a demo account of its own, never the one Version 1 uses. Only one bot may run per account.

1. Copy `.env.v2.example` to `.env.v2` and fill in the two demo keys. Leave `V2_EXECUTION_MODE=off`. This file is never committed.
2. `python scripts/apply_demo_settings.py --yes` sets hedge mode and 1x leverage on the demo account.
3. Start `python scripts/run_live.py` once and stop it with Ctrl+C. The first start checks that the account is empty and remembers it.
4. `python scripts/coin_readiness.py` says which coins are ready. It changes nothing. A coin must have the margin type Isolated; the bot cannot change that, you set it on Binance.
5. Allow the coins, with your own amounts per strategy and in total:
   ```bash
   python scripts/arm_execution.py arm --symbols BTCUSDT,ETHUSDT --capital-per-strategy 200 --max-total-notional 1600 --yes
   ```
6. Set `V2_EXECUTION_MODE=demo` and start the bot again.

## Run it on a server

**Coolify:** build pack "Docker Compose", file `/docker-compose.coolify.yml`. Type the values into Coolify's "Environment Variables" page. Do the first deploy with
`V2_EXECUTION_MODE=off`, allow the coins in the container's terminal, then switch to `demo`. Steps: [design notes, section 18](docs/V2_DESIGN.md).

**A server with Docker:** put `.env.v2` next to `docker-compose.yml` and run `docker compose up -d --build`. The dashboard is then open on the server itself only.

* **Set `V2_DASHBOARD_PASSWORD`** and use an `https://` address. Without a password, anyone who has the address can read the balance and the trades. Nobody can trade or change
  a setting through the dashboard.
* The trade records are in the volume or folder `state_v2`. Deleting it deletes them.
* Both files also start the trade monitor. It needs `DISCORD_WEBHOOK_URL`.

## Settings

Keys and switches are environment variables (`.env.v2`, or the server's settings page). All other numbers are in [config/v2.toml](config/v2.toml). If a switch is in both, the
environment variable wins.

| Variable | If empty | Demo server | Meaning |
|---|---|---|---|
| `V2_BINANCE_DEMO_API_KEY`, `V2_BINANCE_DEMO_API_SECRET` | no account | set | the demo account's keys |
| `V2_BINANCE_TRADING_MODE` | no account access | `demo` | must be exactly `demo` |
| `V2_EXECUTION_MODE` | `off` | `demo` | `off`, `dryrun` (only writes down what it would send) or `demo` (sends demo orders) |
| `V2_AI_MODE` | `off` | `real` | `off`, `mock` (fixed test rules) or `real` (Claude) |
| `V2_AI_EXECUTE` | `false` | `true` | `false` = answers are only recorded; `true` = the bot acts on checked answers |
| `V2_AI_PROVIDER` | `anthropic` | `claude_code` | API credential, or Claude subscription |
| `V2_TIME_LIMIT` | `true` | `false` | the 24-hour close of demo trades |
| `V2_HOLD_EXTENSION` | `false` | not used | keeps the 24-hour close, but Claude may extend a trade in profit |
| `V2_SHORTS` | `false` | `1,6` | short selling: `true`, or some of the numbers 1, 2, 6, 7, 8 |
| `DISCORD_WEBHOOK_URL` | reports wait | set | for the trade monitor |

The Claude credential has its own names, explained in [.env.v2.example](.env.v2.example). Never put a key, token or webhook into a file that is committed.

## The dashboard

| Tab | What it shows |
|---|---|
| Open trades | every open trade with profit, stop-loss, take-profit and what Claude said about it |
| Trade history | closed trades: result, reason, time held |
| Activity log | in plain sentences: what opened and closed and why, every question to Claude, blocked trades, restarts |
| Strategies | result per strategy next to its backtest. A verdict appears only after 10 closed trades |
| Orders & system | connections, safety checks and the orders sent |

## Safety

* **Emergency commands.** They also work when the dashboard hangs:
  ```bash
  python scripts/emergency_stop.py status
  python scripts/emergency_stop.py halt            # no new trades; open trades stay protected
  python scripts/emergency_stop.py close-all       # closes every trade of this bot, after you type CLOSE ALL
  python scripts/emergency_stop.py resume --yes
  ```
* **The bot stops opening trades by itself** at the daily loss limit, when too little margin is free, when it cannot read the account, after repeated order errors, or when Binance
  shows something its records cannot explain.
* **A trade without a stop-loss** raises an alert after 10 seconds, and the bot keeps trying to put the stop back.
* **An unclear answer from Binance** is looked up by the order's own id. The order is never simply sent again.
* **After a restart** the bot compares its records with Binance before it opens anything new.

All details: [docs/SAFETY.md](docs/SAFETY.md).

## What the backtests say

The saved test covers 23 June to 20 December 2026, with 1,000 USDT per strategy and fees included. BTC fell 26% in that time.

| How the strategies ran | All together |
|---|---:|
| The basic rule: 24-hour limit, with take-profit | -1,602 USDT |
| No time limit, without take-profit | -853 USDT |
| No time limit, with take-profit | -999 USDT |
| No time limit, without take-profit, five strategies also short | -152 USDT |

* **No version made a profit overall.** With the basic rule, only Dual momentum (+97) and MVRV (+28) ended in profit.
* It is one falling period of six months. That is too little to call any strategy good or bad.
* Claude's part cannot be backtested. Only the demo results can show whether it helps.

Rules, data and open questions: [docs/BACKTEST.md](docs/BACKTEST.md). Full studies: [24-hour rule](results_hold_study/REPORT.md),
[short selling](results_variants_study/REPORT.md), [waiting after a stop-loss](results_stop_wait_study/REPORT.md).

```bash
python scripts/download_data.py        # step 1: Binance candles and funding, Fear & Greed, MVRV -> data/
python scripts/validate_data.py        # step 2: is the data complete?
python scripts/run_backtest.py         # step 3: the test -> results/
```

## Tests

About 2,400 tests, with made-up data and a fake exchange. They use no internet and no keys, and send no orders.

```bash
export STRAT_DATA_DIR=/tmp/synth                     # PowerShell: $env:STRAT_DATA_DIR = "$env:TEMP\synth"
python scripts/make_synthetic.py
python -m pytest -q
```

GitHub runs them on every push and builds both Docker images.

## Version 1 and Version 2

This repository is Version 2. Version 1 is a separate bot with its own folder, account and records, and the two must never share any of them.

| | Version 1 | Version 2 |
|---|---|---|
| Keys file | `.env` | `.env.v2` (names start with `V2_`) |
| Records | `state/` | `state_v2/`; a folder without Version 2's mark is refused |
| Dashboard port | 8765 | 8766 |
| Binance Demo account | its own | a second, separate one |
| Order ids | `S-1-BTC-L-26122210` | the same, ending in `-V2` |

## Where things are

| Folder or file | What is in it |
|---|---|
| `src/strategies/` | the strategies, one file each |
| `src/live/` | the bot: signals, orders, safety, Claude, dashboard |
| `src/engine.py`, `src/config.py` | the backtest and its settings |
| `scripts/` | every command; each file explains itself at the top |
| `config/v2.toml` | settings that are not secret |
| `trade_monitor/` | the Discord reports, a separate program that only reads the records |
| `tests/` | the tests |
| [docs/SAFETY.md](docs/SAFETY.md) | orders and safety in detail |
| [docs/BACKTEST.md](docs/BACKTEST.md) | backtest rules, data and open questions |
| [docs/V2_DESIGN.md](docs/V2_DESIGN.md) | design notes in the order they were written. An early section can describe a state that a later one has changed |
