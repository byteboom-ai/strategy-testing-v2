# Waiting after a stop-loss: an offline study

Period: 2026-06-23 to 2026-12-20. 8 strategies, each starting with 1,000 USDT, as the demo server runs them (short selling on for strategies 1 and 6). No take-profit. Stop-loss, fees, slip and the 4-hour minimum as in the backtest.

**Nothing was changed by this study.** The bot still opens a trade again from the next hour after its stop-loss, while the signal is on.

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

Almost every coin fell. A rule that makes a long-only strategy trade less looks good in such a period for that reason alone.

## 2. The variants

| | After a stop-loss |
|---|---|
| **0** | Today: again from the next hour |
| **4** | Wait 4 hours |
| **12** | Wait 12 hours |
| **24** | Wait 24 hours |
| **48** | Wait 2 days |
| **72** | Wait 3 days |
| **168** | Wait 7 days |
| **signal** | Not until the signal has changed |

## 3. Results with no 24-hour close (the demo server's setting)

Net result in USDT.

| Strategy | 0 | 4 | 12 | 24 | 48 | 72 | 168 | signal |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. Trend following | +14 | +16 | +13 | +16 | +10 | -18 | -64 | -18 |
| 2. Mean reversion | -350 | -244 | -219 | -198 | -106 | -169 | -161 | +29 |
| 3. Volatility targeting | -295 | -229 | -236 | -216 | -179 | -178 | -205 | -49 |
| 6. Dual momentum | +902 | +912 | +772 | +410 | +62 | +315 | +379 | +146 |
| 7. On-chain value (MVRV) | +49 | +49 | +49 | +49 | +49 | +49 | +49 | +49 |
| 8. Fear & Greed | -341 | -238 | -278 | -139 | -112 | -37 | -110 | -96 |
| 9. Top-3 coins | -331 | -289 | -200 | -181 | -177 | -163 | -46 | -67 |
| 10. Pairs trading | +30 | +25 | +73 | +80 | +111 | +100 | +139 | +183 |
| **All together** | **-322** | **+1** | **-26** | **-179** | **-344** | **-101** | **-20** | **+177** |
| Profit or loss | loss | profit | loss | loss | loss | loss | loss | profit |
| Trades | 378 | 348 | 310 | 274 | 262 | 239 | 190 | 187 |
| Stop-losses | 199 | 176 | 159 | 148 | 138 | 129 | 108 | 98 |
| Fees | 175 | 164 | 154 | 144 | 136 | 124 | 102 | 92 |

Trades that today's rule opened again within 24 hours after a stop-loss (same coin, same direction):

| Strategy | Such trades | Won | Their net result |
|---|---:|---:|---:|
| 1. Trend following | 1 | 1 | +30 |
| 2. Mean reversion | 7 | 0 | -379 |
| 3. Volatility targeting | 5 | 0 | -246 |
| 6. Dual momentum | 8 | 4 | +760 |
| 7. On-chain value (MVRV) | 0 | 0 | 0 |
| 8. Fear & Greed | 9 | 1 | -236 |
| 9. Top-3 coins | 157 | 51 | -285 |
| 10. Pairs trading | 9 | 3 | -145 |
| **All together** | 196 | 60 | **-502** |

## 4. Results with closed at 24 hours (the file's default)

Net result in USDT.

| Strategy | 0 | 4 | 12 | 24 | 48 | 72 | 168 | signal |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1. Trend following | -125 | -121 | -130 | -128 | -114 | -140 | -160 | -119 |
| 2. Mean reversion | -348 | -348 | -310 | -289 | -190 | -198 | -188 | +14 |
| 3. Volatility targeting | -402 | -399 | -407 | -352 | -279 | -286 | -220 | -72 |
| 6. Dual momentum | +518 | +484 | +252 | +80 | -374 | +87 | +567 | -130 |
| 7. On-chain value (MVRV) | +28 | +28 | +28 | +28 | +28 | +28 | +28 | +28 |
| 8. Fear & Greed | -411 | -416 | -390 | -350 | -268 | -283 | -259 | -177 |
| 9. Top-3 coins | -464 | -422 | -353 | -257 | -222 | -256 | -140 | -207 |
| 10. Pairs trading | -47 | -23 | -27 | -7 | +3 | +2 | +81 | +81 |
| **All together** | **-1,251** | **-1,217** | **-1,337** | **-1,276** | **-1,417** | **-1,047** | **-292** | **-582** |
| Profit or loss | loss | loss | loss | loss | loss | loss | loss | loss |
| Trades | 1581 | 1512 | 1398 | 1287 | 1163 | 1077 | 877 | 596 |
| Stop-losses | 327 | 299 | 259 | 233 | 199 | 177 | 132 | 119 |
| Fees | 927 | 899 | 832 | 792 | 693 | 660 | 574 | 287 |

Trades that today's rule opened again within 24 hours after a stop-loss (same coin, same direction):

| Strategy | Such trades | Won | Their net result |
|---|---:|---:|---:|
| 1. Trend following | 3 | 1 | +3 |
| 2. Mean reversion | 6 | 3 | -3 |
| 3. Volatility targeting | 11 | 6 | -24 |
| 6. Dual momentum | 66 | 35 | +372 |
| 7. On-chain value (MVRV) | 0 | 0 | 0 |
| 8. Fear & Greed | 7 | 3 | -12 |
| 9. Top-3 coins | 222 | 89 | -221 |
| 10. Pairs trading | 8 | 3 | -60 |
| **All together** | 323 | 140 | **+55** |

## What this study cannot tell

- It is one period of six months in a falling market. The figures do not move steadily with the length of the wait, which is what chance looks like.
- Most of what a wait gains comes from the long-only strategies trading less while prices fell. That is not proof that waiting is a good rule.
- Dual momentum, the one strategy with a clear profit, earns less with every wait that was tried: its trades right after a stop-loss were good ones here.
- Choosing a different wait for each strategy from this table would fit the rule to this one period.
- Each strategy is counted alone with its own money. Nothing Claude does is in here.
