# Backtest: rules, data and open questions

How the offline backtest works (`scripts/run_backtest.py`). How the bot trades on the demo account is in the [README](../README.md); where the two differ, it is said here.
All stop-loss, take-profit, holding-time and cost settings of the backtest are in `ExecConfig` in `src/config.py`.

## The stop-loss, take-profit and 4 to 24 hour holding rule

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

## Open questions for the manager

1. **The rule is expensive for strategies that stay in the market.** Closing and reopening every 24h costs fees
   and slippage. Ask whether 24h should really force a re-entry when the signal is still on.
   (The demo bot can already run without the 24-hour close: `V2_TIME_LIMIT=false`. The backtest and the paper record keep it.)
   `python scripts/hold_rule_study.py` puts numbers on that question, offline: today's rule against no 24-hour close and against two kinds of
   extension (breakeven only; breakeven and 2% profit), each with and without take-profit. It writes `results_hold_study/REPORT.md` and changes
   nothing: the rule in `src/config.py` is still 4 to 24 hours, and changing it is the manager's decision. The extension rows use a fixed
   stand-in rule, not the AI (see `src/hold_study.py`). `tests/test_s4_hold_study.py` proves the engine is unchanged for everything else.
2. **Funding carry is bound by the rule too** and would probably show a loss (see above). In the saved six months it opened no trade at all, because
   funding never paid enough. Confirm that this is intended.
3. **The table gives results, not rules.** The exact entry and exit rules are my standard versions
   (see the docstring at the top of each strategy file). Ask whether the manager has specific ones.
4. **News trading (5) is archived** (see Data). To bring it back, a data source and a validation have to be approved first. Then: provide a
   daily score (-1 to +1) in `data/news_sentiment.csv` (columns `time,value`) and follow the steps in `src/strategies/archive/__init__.py`.
5. **Pairs trading (10)** is ETH vs BTC. **Top-3 (9)** ranks 10 large coins, long only. Change in the files if the manager meant otherwise.

## Data

| Data | Source | Notes |
|---|---|---|
| Perp 1d / 4h / 1h candles, 10 coins | Binance USD-M futures (ccxt, public) | 1000 candles per call, UTC-aligned |
| Spot 1h candles, BTC and ETH | Binance spot | for the Funding Carry spot leg |
| Funding rates, 10 coins | Binance USD-M, from `since` forward, 1000 per call | for BTC and ETH normally every 8h at 00:00, 08:00, 16:00 UTC |
| Fear & Greed | alternative.me | full daily history |
| MVRV | CoinMetrics community API | delayed one day in the strategy (no look-ahead) |
| News sentiment | none | not needed: strategy 5 is archived |

Default download sizes: 400 days of 1d/4h (warm-up for the 200-day average), 200 days of 1h and of funding
(180-day test window plus margin). Run `python scripts/validate_data.py` after downloading and before any backtest.

Binance is the only exchange used. The backtest and the strategy signals use its production market data; demo trades fill at the prices of the Binance Demo
market, which can differ a little.

Things to keep in mind:
* Costs in `ExecConfig` (per side): Binance perpetual taker fee 0.05%, Binance spot taker fee 0.10% (Funding Carry spot leg only), slippage 0.02% (a simulation assumption, not measured). Funding Carry pays the perp fee + spot fee + slippage on both legs at entry and at exit. Funding history is downloaded for all 10 coins because the engine charges it on every perpetual trade.
* **Strategy 5 (News Trading) is archived.** The candidate repository `arturoolivera/CryptoNewsImpactAnalysis` was inspected and
  rejected: about 3 weeks of data from early 2024, no license, and a strength score trained on market returns. The strategy
  code is kept in `src/strategies/archive/s05_news.py`. It is not in the active set, so the backtest runner, `validate_data.py`, the dashboard and
  the reports do not list it. The saved backtest table `results/summary.csv` was made before this and still has its old empty row for number 5.
* Binance settles funding every 8h for BTC and ETH, but some other contracts use 4h. The Funding Carry strategy uses BTC and ETH only.

## The saved results and the studies

| Folder | What it is |
|---|---|
| `results/` | the saved six-month backtest: `detailed_report.csv`, `audit_report.txt` and one trade list per strategy, which the dashboard reads. `summary.csv` is written by a run and is not in the repository |
| `results_hold_study/` | what the 24-hour close costs, against no limit and two kinds of extension |
| `results_variants_study/` | the same strategies with short selling, and on seven coins |
| `results_stop_wait_study/` | waiting after a stop-loss before the same trade is opened again |
| `research/tf_experiment_1h/` | an earlier experiment: the strategies on 1-hour signal candles |

`download_data.py` prints a `!!` line when the history it gets is shorter than requested. The saved results were made from data downloaded on 21 December 2026
(`data/SOURCE.txt`); the candle files themselves are not in the repository, so a new run covers other days and gives other figures.
