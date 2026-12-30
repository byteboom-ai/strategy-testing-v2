# Short selling and seven coins: an offline study

Period: 2026-06-23 to 2026-12-20. 9 strategies, each starting with 1,000 USDT. No take-profit (the bot has none). Stop-loss, fees, slip and the 4-hour minimum as in the backtest.

**Nothing was changed by this study.** The bot still runs every strategy as before.

## 1. The market in this period

| Coin | Start | End | Change |
|---|---:|---:|---:|
| BTC | 6.27e+04 | 4.642e+04 | -26.0% |
| ETH | 1,666 | 1,541 | -7.5% |
| XRP | 1.109 | 0.7779 | -29.9% |
| SOL | 69.65 | 59.46 | -14.6% |
| ADA | 0.1514 | 0.1325 | -12.5% |
| DOGE | 0.07882 | 0.04883 | -38.0% |
| LINK | 7.629 | 7.858 | +3.0% |

Almost every coin fell. In a falling market any short sale looks good and any purchase looks bad, whatever the rule behind it. Read every figure below with that in mind.

## 2. The variants

| | Variant |
|---|---|
| **T** | Today |
| **S** | Long and short |
| **C** | Seven coins |
| **CS** | Seven coins, long and short |

Seven coins: BTC, ETH, XRP, SOL, ADA, DOGE, LINK. The short rule of each strategy is the mirror image of its buy rule (src/strategies/variants.py).

## 3. Results with no 24-hour close (what the owner chose for the demo account)

| Strategy | T: net | S: net | C: net | CS: net | Short trades (S) | Earned by shorts (S) | Trades T / S / C / CS |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1. Trend following | +7 | +14 | -31 | +23 | 5 | +7 | 3 / 8 / 12 / 35 |
| 2. Mean reversion | -350 | -416 | -202 | -224 | 7 | -106 | 9 / 16 / 49 / 96 |
| 3. Volatility targeting | -295 | n/a | -190 | n/a | n/a | n/a | 5 / - / 26 / - |
| 6. Dual momentum | +378 | +902 | -323 | -95 | 13 | +535 | 12 / 25 / 91 / 125 |
| 7. On-chain value (MVRV) | +49 | +49 | n/a | n/a | 0 | 0 | 0 / 0 / - / - |
| 8. Fear & Greed | -341 | -271 | -213 | -76 | 1 | +120 | 10 / 11 / 52 / 62 |
| 9. Top-3 coins | -331 | -165 | -345 | -166 | 280 | -35 | 306 / 587 / 265 / 514 |
| 10. Pairs trading | +30 | n/a | n/a | n/a | n/a | n/a | 15 / - / - / - |
| **All together** | **-853** | **-152** | **-1,225** | **-754** | 314 | +544 | 360 / 667 / 510 / 852 |

"All together" counts a strategy that has no such variant as it is today.

## 4. Results with closed at 24 hours (the file's default)

| Strategy | T: net | S: net | C: net | CS: net | Short trades (S) | Earned by shorts (S) | Trades T / S / C / CS |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1. Trend following | -49 | -125 | -64 | -107 | 81 | -80 | 84 / 165 / 210 / 632 |
| 2. Mean reversion | -348 | -439 | -248 | -309 | 41 | -144 | 53 / 94 / 389 / 689 |
| 3. Volatility targeting | -402 | n/a | -309 | n/a | n/a | n/a | 184 / - / 1290 / - |
| 6. Dual momentum | +152 | +518 | -434 | -316 | 93 | +377 | 133 / 226 / 178 / 268 |
| 7. On-chain value (MVRV) | +28 | +28 | n/a | n/a | 0 | 0 | 15 / 15 / - / - |
| 8. Fear & Greed | -411 | -380 | -317 | -224 | 38 | +54 | 105 / 143 / 725 / 993 |
| 9. Top-3 coins | -464 | -320 | -473 | -331 | 711 | -132 | 720 / 1430 / 711 / 1422 |
| 10. Pairs trading | -47 | n/a | n/a | n/a | n/a | n/a | 113 / - / - / - |
| **All together** | **-1,541** | **-1,167** | **-1,865** | **-1,709** | 1021 | +64 | 1407 / 2370 / 3631 / 4316 |

"All together" counts a strategy that has no such variant as it is today.

## What this study cannot tell

- It is one period of six months in a falling market. In a rising market the short side would lose and the long side would gain.
- Several figures rest on very few trades (the Fear & Greed short side is one trade). One trade proves nothing.
- The mirror rules are the simplest possible ones. Nobody tuned them, and nobody checked them in another period.
- Each strategy is counted alone with its own money. The bot's shared exposure cap and Binance's smallest order are not simulated.
- Smallest order: with 200 USDT per strategy, seven coins means about 29 USDT a trade. BTC's smallest order on the demo account was 50 USDT, so BTC would be left out unless the money per strategy is raised.
- Nothing Claude does is in here.
