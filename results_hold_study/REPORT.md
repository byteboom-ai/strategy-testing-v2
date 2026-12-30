# Holding-rule study (offline)

Period: 2026-06-23 to 2026-12-20. 8 strategies, each starting with 1,000 USDT (8,000 USDT together). Costs as in the backtest: fee 0.05% and slip 0.02% per side. Stop-loss 1.5 x ATR and the 4-hour minimum are the same in every row.

**Nothing was changed by this study.** The 24-hour rule is still in force in the backtest and in the bot. The rule belongs to the manager: these numbers are for that decision, they are not the decision.

## 1. Check first: does the study reproduce the saved backtest?

Rule A with take-profit is the saved backtest. Here it gives -1,602 USDT, 807 USDT fees and 1,473 trades.
That is **the same** as the saved results (`results/summary.csv`), strategy by strategy.

## 2. The four rules

| | Rule |
|---|---|
| **A** | Today's rule: closed at 24 hours |
| **B** | No 24-hour close: the strategy's exit signal or the stop-loss ends the trade |
| **C1** | 24 hours, then 4 hours at a time (72 at most) while protected at breakeven |
| **C2** | As C1, and at least 2% in profit, kept |

C1 and C2 stand in for an extension managed by the AI. No AI ran here. A fixed rule plays its part: the trade is kept only while the strategy's own signal still points the same way, 4 hours at a time, 72 hours at most. In C1 the stop-loss is moved to breakeven with costs when the extension starts. In C2 the trade must also be at least 2% in profit, and it is closed as soon as it falls below 2%.

## 3. Results without take-profit (how the bot trades)

| Rule | Net result (USDT) | Fees (USDT) | Result before fees | Trades | Average hold | Longest hold | Biggest fall, all together | Biggest fall, worst strategy | Winning trades | Held past 24h |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **A** | -1,541 | 787 | -754 | 1,407 | 20.3 h | 24 h | 28.9% | 65% | 44% | 0 |
| **B** | -853 | 156 | -697 | 360 | 74.2 h | 3,588 h | 28.5% | 60% | 32% | 147 |
| **C1** | -1,394 | 553 | -841 | 996 | 28.5 h | 72 h | 29.2% | 62% | 27% | 332 |
| **C2** | -1,578 | 704 | -874 | 1,240 | 23.1 h | 72 h | 30.3% | 64% | 44% | 170 |

## 4. Results with the take-profit of the saved backtest (3 x ATR)

| Rule | Net result (USDT) | Fees (USDT) | Result before fees | Trades | Average hold | Longest hold | Biggest fall, all together | Biggest fall, worst strategy | Winning trades | Held past 24h |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| **A** | -1,602 | 807 | -795 | 1,473 | 19.4 h | 24 h | 28.9% | 64% | 44% | 0 |
| **B** | -999 | 283 | -716 | 599 | 45.1 h | 646 h | 28.4% | 59% | 39% | 233 |
| **C1** | -1,528 | 620 | -908 | 1,165 | 24.3 h | 72 h | 28.8% | 64% | 30% | 328 |
| **C2** | -1,671 | 763 | -908 | 1,391 | 20.5 h | 72 h | 29.8% | 63% | 45% | 137 |

"Biggest fall" is the largest drop from a high point to a later low point, in percent. "All together" adds the strategies up; "worst strategy" is the single strategy that fell the most.

## 5. Net result by strategy, without take-profit (USDT)

| Strategy | A: net | B: net | C1: net | C2: net | A: trades | B: trades | C1: trades | C2: trades |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. Trend following | -49 | +7 | -38 | -36 | 84 | 3 | 58 | 72 |
| 2. Mean reversion | -348 | -350 | -376 | -382 | 53 | 9 | 36 | 48 |
| 3. Volatility targeting | -402 | -295 | -361 | -430 | 184 | 5 | 123 | 168 |
| 6. Dual momentum | +152 | +378 | +173 | +151 | 133 | 12 | 84 | 118 |
| 7. On-chain value (MVRV) | +28 | +49 | +35 | +42 | 15 | 0 | 7 | 12 |
| 8. Fear & Greed | -411 | -341 | -391 | -438 | 105 | 10 | 71 | 95 |
| 9. Top-3 coins (cross-sectional momentum) | -464 | -331 | -411 | -444 | 720 | 306 | 544 | 628 |
| 10. Pairs trading | -47 | +30 | -25 | -42 | 113 | 15 | 73 | 99 |

Trades still open when the data ends are counted in the net result, not in the number of trades.

## 6. What the numbers say (without take-profit)

- **B** against A: net result +688 USDT (better), fees -631 USDT, -1,047 trades, average hold 74.2 h instead of 20.3 h, biggest fall 28.5% instead of 28.9%.
- **C1** against A: net result +147 USDT (better), fees -233 USDT, -411 trades, average hold 28.5 h instead of 20.3 h, biggest fall 29.2% instead of 28.9%.
- **C2** against A: net result -37 USDT (worse), fees -83 USDT, -167 trades, average hold 23.1 h instead of 20.3 h, biggest fall 30.3% instead of 28.9%.
- Every rule loses money in this period. The best one, by net result, is B.
- Most of the gap between A and B is fees: B pays 631 USDT less in fees, and its net result is +688 USDT better. Before fees the two are -754 and -697 USDT.
- Why A has so many trades: at 24 hours the trade is closed and, when the signal is still on, opened again on the next candle. Every such round costs two fees and two slips for a position the strategy wanted to keep anyway.
- The price of B: no time limit at all. Its longest trade stayed open 150 days, and its result rests on 360 trades instead of 1,407, so luck weighs more.
- C1 and C2 differ from A by 1.8% and 0.5% of the 8,000 USDT. That is small; in another period it could point the other way.
- Before fees, C1 (-841) and C2 (-874) are not better than A (-754). Where they end up ahead of A, it comes from paying fewer fees, not from better exits.
- Trades that stayed past 24 hours: 332 in C1 and 170 in C2. In C1 a trade that falls back to its breakeven stop ends at about zero and is not counted as a winning trade; that is why C1 shows 27% winning trades against 44% in A. It gives back profit that A would have taken at 24 hours, in exchange for letting other trades run.

## 7. Breakeven or 2%: two different rules, not yet decided

The original requirement was: a trade may stay past 24 hours only when it is protected at **breakeven** (its stop-loss sits where the trade ends at about zero). That is C1. The bot's settings today also ask for at least **2% profit** (`config/v2.toml`, `[hold] min_profit = 0.02`), which is C2. These are not the same rule: C2 lets far fewer trades stay. Which one applies is the manager's choice, and this study does not make it.

- C1 (breakeven only): 332 trades stayed past 24 hours; net result -1,394 USDT.
- C2 (breakeven and 2%): 170 trades stayed past 24 hours; net result -1,578 USDT.

## 8. What this study cannot tell

- It is one period of six months. A different market gives different numbers; a rule that looks better here is not proven better.
- C1 and C2 use a fixed stand-in rule, not Claude. They show what the limits around the AI allow, not the quality of its decisions.
- Nothing the AI might do before 24 hours (move a stop, close early) is in here.
- Prices are 1-hour candles. Inside one candle the stop-loss is assumed to come first; real fills can differ.
- Funding carry (strategy 4) is left out: it has its own rule and made no trade in this period. News trading (5) is archived.
- Each strategy is counted alone with its own 1,000 USDT. Limits that the bot applies across strategies are not simulated.

## 9. Whose decision

The 24-hour close is a manager-owned rule (`src/config.py`, `max_hold_hours = 24`). Changing it, or allowing extensions in live trading, needs the manager's approval. Until then nothing changes: this study writes only into its own folder.
