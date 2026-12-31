# Trade monitor

Watches Version 2 and sends **one Discord message per trade, after that trade has completely closed**. Nothing is sent when a trade opens, when
Claude is called or when a stop-loss moves: all of that is collected silently and is in the one message at the end.

It is a program of its own. It **only reads** the files Version 2 writes. It has no Binance keys, no Claude access and no code of the bot, so it cannot
place, change or cancel anything. If it stops, crashes or cannot reach Discord, the bot does not notice.

## The message

| Part | What is in it |
|---|---|
| Heading | PROFIT (green) or LOSS (red), net PnL, symbol, LONG or SHORT, PAPER / BINANCE DEMO / LIVE, strategy, why it closed |
| Opening | entry price, quantity, position size, leverage, date and time |
| Closing | exit price, date and time, holding time |
| Stop-loss and take-profit | the first and the last value of both |
| Result | gross PnL, trading fees, funding, net realized PnL, PnL % of the position size |
| Claude AI activity | how often Claude was really called, HOLD / CLOSE / MOVE SL, accepted, rejected, no answer, changes planned, **changes really executed**, failed actions |
| Trade timeline | every event in order, with old and new prices and Claude's own reason. Times are UTC |
| Footer | the trade ID and where the figures come from |

One Discord embed holds 6,000 characters. When a very long trade does not fit, the timeline is shortened and the complete story goes along as a text file
**in the same message**.

## Where the information comes from

No code of the bot was changed: Version 2 already writes everything down. All files are in its state folder (`state_v2/`).

| Information | File |
|---|---|
| Open and closed trades, fills, fees, funding, PnL | `demo_exec/exec_legs.json` |
| First stop-loss, every moved stop-loss | `demo_exec/exec_journal.json` |
| Questions sent to Claude and the answers | `decisions.jsonl` |
| What the bot did with an answer, or why not | `actions.jsonl` |
| Why Claude was asked, profit milestones | `triggers.jsonl` |
| Alerts about a trade | `safety_events.json` |
| Paper trades | `live_state.json` |
| Closed trades from a very long downtime | `demo_exec/trades.db` (its bytes are read into memory; the file is never opened as a database, so it is never locked) |

* **A Claude call** is counted when the bot wrote "ask", which it does just before it sends the question. A trigger that was not asked about (daily limit,
  budget) is not a call. The bot's test advisor ("mock") is not Claude.
* **An executed change** is counted only when the stop order was really replaced, or the bot recorded the new take-profit. What Claude suggested is counted
  apart. After a HOLD the *bot* calculates the prices (1.5 x and 3 x ATR); Claude names none.
* **PnL** is Version 2's own figure for this trade: Binance's fills, commissions and funding of exactly this trade's orders. Binance's field "realized PnL"
  is not used on purpose: several strategies share one Binance position, and that field is worked out from the average entry price of all of them, so it
  would be wrong for a single trade.
* **Leverage** is always 1x: Version 2 refuses an entry unless Binance shows exactly 1x for that coin.
* **Trade ID**: the ID of the entry order, for example `E-9-ETH-L-26123102-V2`. Paper trades get one of the same form with `P-`.

## When the message is sent

About one minute after the closing. It waits a little longer when a piece is still missing: an answer of Claude that is not recorded yet (at most 5
minutes), or the last funding payment when the trade was open at a full hour (normally until about 10 minutes after that hour, at most 30 minutes; then
the message says that funding may be missing).

## No duplicates, nothing lost

* Everything is kept in the monitor's own database (`trade_monitor/data/monitor.db`). There can be only one report row per trade.
* The place up to which a log was read is saved together with what was read. After a restart it goes on from there, and it finds what happened meanwhile.
* "Being sent" is saved **before** the message goes out. Discord away, or "too many requests": the report waits and is tried again after 5, 15, 30, 60, 120
  and then every 300 seconds, or as long as Discord says.
* If the message went out but no answer came back, nobody can know whether it arrived. It is then **not** sent again by itself, because that could be a
  duplicate. It is listed by `status` as `unconfirmed`, and you can send it again by hand.
* Only one monitor can work with a data folder at a time.
* Trades that had already closed **before the very first start** are not sent. Trades that are open at the first start are reported when they close, with
  their whole history.

## Settings

Environment variables, or lines in `trade_monitor/.env` (copy `.env.example`; the file is git-ignored).

| Name | Meaning | Default |
|---|---|---|
| `DISCORD_WEBHOOK_URL` | the webhook, a secret. Without it everything is collected and the reports wait | none |
| `TRADE_MONITOR_REPORT` | whose trades are reported: `PAPER`, `DEMO`, `LIVE` | `DEMO,LIVE` |
| `TRADE_MONITOR_STATE_DIR` | Version 2's state folder | `state_v2` |
| `TRADE_MONITOR_DATA_DIR` | the monitor's own folder | `trade_monitor/data` |
| `TRADE_MONITOR_POLL_SECONDS` | seconds between two looks | `10` |

Paper trades are collected but not reported unless you add `PAPER`: the paper book follows the same signals as the demo account, so every signal would give
two messages. Version 2 has no live mode today; `LIVE` is prepared (`state_v2/live_exec/`, same file shapes) and tested with made-up records.

**The webhook:** in Discord, open the channel's settings > Integrations > Webhooks > New Webhook > Copy Webhook URL. Anyone who has this address can write
into the channel, so it belongs only into the settings.

## Start it

It must run **where the bot runs**, because it reads the bot's files. It needs Python 3.11 or newer and no extra packages.

### Coolify (where Version 2 runs now)

1. Open the Version 2 resource > Environment Variables, add `DISCORD_WEBHOOK_URL` and paste the webhook. Save.
2. Click Redeploy. The second service, `trade-monitor`, starts next to the bot. It needs no domain.
3. Look at the logs of `trade-monitor`: "trade monitor started ... Discord: webhook set".

### Linux VPS with Docker

```bash
cd ~/bot-v2 && git pull
nano .env                                   # add the line DISCORD_WEBHOOK_URL=... (this file is git-ignored)
chmod 600 .env
docker compose up -d --build trade-monitor
docker compose logs -f trade-monitor
docker compose exec trade-monitor python -m trade_monitor status
```

### Linux VPS without Docker (systemd)

```bash
cd ~/bot-v2
cp trade_monitor/.env.example trade_monitor/.env && chmod 600 trade_monitor/.env && nano trade_monitor/.env
sudo tee /etc/systemd/system/trade-monitor.service > /dev/null <<EOF
[Unit]
Description=Version 2 trade monitor (reads only)
After=network-online.target
Wants=network-online.target
[Service]
User=$USER
WorkingDirectory=$PWD
ExecStart=/usr/bin/python3 -m trade_monitor
Restart=always
RestartSec=10
[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload && sudo systemctl enable --now trade-monitor
journalctl -u trade-monitor -f
```

### Windows PowerShell

```powershell
cd E:\strategy_plan_v2\strategy_plan_v2
Copy-Item trade_monitor\.env.example trade_monitor\.env
notepad trade_monitor\.env                  # paste the webhook after DISCORD_WEBHOOK_URL=
python -m trade_monitor check               # asks Discord whether the webhook exists; sends no message
python -m trade_monitor                     # runs until Ctrl+C
```

In a second window: `python -m trade_monitor status`

## Commands

| Command | What it does |
|---|---|
| `python -m trade_monitor` | run |
| `python -m trade_monitor status` | open and closed trades, reports sent, waiting or needing a look |
| `python -m trade_monitor check` | asks Discord whether the webhook exists; sends no message |
| `python -m trade_monitor preview <trade id>` | prints a closed trade's complete report; sends nothing |
| `python -m trade_monitor resend <trade id>` | puts the report into the queue again (also for a trade from before the first start) |

## Tests

Made-up records and a Discord that only exists inside the tests. No order, no Claude call, no message.

```
python -m pytest -q trade_monitor/tests tests/test_s18_trade_monitor_real_records.py
```

The second file lets Version 2's real order code run on the fake exchange and checks that the monitor reads what it writes.
