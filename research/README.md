# Research: is there an edge?

These scripts download Kalshi's real trade history for the 15-minute BTC markets and test
where money is made. Run them from this folder (`python download_kalshi.py 288` etc.).

1. `python download_kalshi.py 288` downloads the last 288 settled windows (3 days) and every trade. About 10 to 20 minutes.
2. `python download_kraken.py <start_unix> <end_unix>` downloads Kraken BTC trades for the same span (for the model test).
3. `python edge_report.py`: who made money (patient bidders vs buyers who cross the spread) by price and minute, plus price calibration.
4. `python model_test.py`: does the bot's Bitcoin model predict outcomes better than Kalshi's own price?
5. `python favorite_test.py`: does buying the favorite pay, tested on older vs newer windows?

6. `python hourly_download.py 168 trades`, then `python hourly_edge.py`: the hourly ladder (KXBTCD),
   price accuracy by time left and price, and who makes money on the trade tape.

Hourly results, Nov 27 to Dec 3, 2026 (128 hours; 119M contracts of trades over 100 hours):
- Favorites at 80-99¢ in the last 20 minutes: +2.6¢ a contract for a resting bid (±0.6¢), +1.2¢
  buying the ask after the fee. Positive in both the older and the newer half.
- 30-50 minutes before the close: no clear edge. Prices near 50¢: none at any time.
- Trade size: trades of 1,000+ contracts lost like small ones. Takers lost about the fee
  (-0.8¢), makers about broke even (-0.2¢ ±0.2): no visible "smart money" to copy.
- On the tape, people who took longshots in the last 20 minutes lost 2-3¢ a contract.
- Caveat: 5 days of a falling market. The hourly bot trades it in paper until there's more.

## Hourly ladder: does buying more than once an hour help? (Dec 5, 2026)

8. `python hourly_download.py 336`, then `python hourly_multibuy.py`. Kalshi's 1-minute candles for 262
   hours (Nov 24 to Dec 5, 2026), the 24 busiest strikes each hour. Per contract, each hour counted once.
   "Maker" = a resting bid filled at the best bid, no fee (an upper bound); "taker" = buying the ask plus the fee.

| Setup | buys/hr | maker | taker | older / newer half |
|---|---|---|---|---|
| One late favorite 75-94c (the hourly favorite bot) | 1.0 | +3.6¢ ±2.0 | +1.6¢ | +7.3 / -0.1 |
| Same strike again at 20/15/10/5/3 min | 3.3 | -0.9¢ ±1.9 | -2.6¢ | +2.5 / -4.3 |
| Same strike, add only when it rose (pyramid) | 2.6 | -1.6¢ ±1.9 | -3.2¢ | +1.9 / -5.1 |
| Same strike every minute 20..2 | 12.9 | -1.1¢ ±1.9 | -2.8¢ | +2.6 / -4.9 |
| New strike each minute, 90-98c near 95c, 10..2 min | 4.8 | +2.8¢ ±0.6 | +1.4¢ | +3.7 / +1.9 |
| New strike each minute, 94-99c near 97c, 5..2 min | 2.7 | +2.5¢ ±0.4 | +1.3¢ | +2.5 / +2.6 |
| **Both of the above (the hourly ladder draft)** | 7.5 | **+2.6¢ ±0.4** | **+1.2¢** | +3.2 / +2.1 |
| New strike each minute, 70-90c near 80c, 20..5 min | 5.9 | +3.7¢ ±1.1 | +1.4¢ | +5.5 / +1.8 (last third -0.6) |
| Favorites at 30-50 min left | 1.0 | -3.5¢ ±2.4 | -5.4¢ | +1.2 / -8.2 |
| Longshots 3-15¢, last 20 min | | -1.2¢ ±0.5 | -2.8¢ | |

- Adding to the same strike hurt: a favorite still in the 75-94¢ band minutes later is one that stalled.
- Spreading over different strikes kept the edge per contract and gave about 7 times the contracts an hour.
  The ladder lost money in 47 of 262 hours; worst hour -$3.34 at 1 contract a buy (all rungs lose together).
- Skipping favorites whose price fell over the last minute made no measurable difference.
- No riskless cross-strike lock (Yes on a lower strike + No on a higher one under $1 after fees) in 1.4M
  strike-pair minutes.
- The maker column assumes bids fill; real bids on favorites fill more often when the price dips, so live
  will be worse. The taker column has no fill assumption.
- This is in the bot as the **Hourly ladder** draft (`bot/hourly_multi.py`, paper only, runs next to the 15-minute bot).
- Dec 5: the draft's high leg now uses 70-90¢ near 80¢ (from 10 min left) instead of 90-98¢. Same data, both legs:
  +2.1¢ ±0.8 as a bid, +0.3¢ buying the ask, older / newer half +3.3 / +0.9, 107 of 262 hours lost, worst hour -$3.78.

## Hourly ladder: entry and contract size for the most profit (Dec 5, 2026)

9. `python hourly_download.py 336`, then `python hourly_sizing.py`. 322 hours (Nov 21 to Dec 5, 2026). Settings were
   tuned on the older 2/3 and checked on the newest 1/3. A resting bid only counts as filled if a trade printed at
   or through it in the next minute, so bids fill when the price dips, like they do live.

- With fills that have to be earned, the 70-90¢ leg and the resting-bid "edge" mostly went away. The draft as it
  was lost on the newest third: $100 -> $78 at 2% a buy, $100 -> $45 at 10%.
- What held up in both parts: 95-99¢ favorites in the last 5 minutes, one new strike a minute, buying the ask:
  +0.8¢ a contract on the tuning hours, +0.7¢ on the newest third, worst hour -$0.94 at 1 contract a buy.
- Size, compounding, half of each winning hour to the vault, starting at $100:

| Per buy | Per hour cap | All 322 hours | Worst drop | Newest third only | If the edge is 0.5¢ smaller |
|---|---|---|---|---|---|
| 2% | 25% | $104.53 | 4% | $99.83 | $100.19 |
| 5% | 50% | $124.79 | 11% | $108.07 | $106.06 |
| **10%** | **50%** | **$143.53** | **20%** | **$116.29** | **$107.59** |
| 20% | 100% | $152.71 | 38% | $119.81 | $95.37 |
| 30% | 100% | $123.67 | 54% | $117.91 | $74.85 |

- 10% a buy is the default: close to the most money, and still ahead if the real edge is smaller than measured.
  Past that, more size makes the bad hours cost more than the extra wins add.

Results on Nov 25 to 28, 2026 (288 windows, 15 million trades):
- Kalshi's prices were well calibrated: 70-80¢ contracts won 75% of the time.
- Patient bidders made about +0.3¢ per contract on average, which isn't clearly above zero.
  Buyers who crossed the spread lost about 1.1¢ per contract after fees.
- Kalshi's price predicted outcomes better than the bot's model in every part of the
  window, and the model added no information on top of it.
- No price band or time slot made money consistently on both the older and the newer half of the data.

## Mid favorite: does a "bot confidence" check help? (Dec 3, 2026)

7. `python midfav_download.py 4000`, `python midfav_build.py`, then `python midfav_confidence.py`.
   Kalshi's 1-minute candles for 4,000 windows (Oct 22 to Dec 3, 2026) plus Coinbase 1-minute BTC.

Mid favorite as it is (first time a side is 65-75¢ with 5 to 1 minutes left, buying the ask):
- 1,329 trades, won 67.8% at an average 70.2¢ plus a 2¢ fee: **-4.4¢ a contract (±1.3)**.
  Negative in both halves (-2.1¢ older, -6.7¢ newer). The 98¢ take-profit made no difference.
- The bot's own model is the wrong confidence check here. Kalshi's price already holds what the
  model knows, the model was miscalibrated in this band (said 61% when 66% won), and requiring
  the model to beat the price made results worse (-6.9¢).
- What did separate winners from losers:
  - Price rose into the range over the last minute: -2.5¢ vs -7.5¢ when it fell into the range.
  - BTC calm (under 1.0 bp/s on 1-minute moves): -0.7¢ quiet, -5.0¢ normal, -8.7¢ wild.
  - Both together: -1.5¢ (±1.8), 646 of the 1,329 trades. Better in both halves, still not positive.
- A combined score fitted on the older half looked great there (+6.7¢) and lost on the newer half
  (-7.6¢): overfit, not used.
- Bidding at the bid with no fee instead of buying the ask is worth about 3¢ a contract on these
  numbers (an upper bound, since bids don't always fill).
- These checks are in the bot as `MIDFAV_CONFIDENCE` (off by default).

## Hourly deep optimize (Dec 5, 2026) — 188 hours (Nov 28 to Dec 5)

Pulled the full KXBTCD ladder (188 hours) and tested what pros do (maker vs taker, favorite band,
timing, calibration). Scripts: hourly_download.py, hourly_optimize.py.

What the literature/pros do (sources: Bürgi–Deng / Whelan Kalshi papers on 300k contracts; NBER
maker/taker study; botforkalshi; a Polymarket-vs-Binance-options fair-value arb paper):
- Favorites are underpriced (favorite–longshot bias); longshots lose ~-22% after fees. Buy favorites.
- Be a MAKER (rest bids): takers pay the fee and lose the magnitude game. Maker frequency edge
  (~+5.3c) beats the magnitude deficit (~-3.4c) for a net maker favorite edge of ~+1.9c.
- Pros run a fair-value model (BTC spot+vol or Binance options) and trade mispriced strikes, plus
  cross-strike monotonicity arbitrage on the ladder. Direct 1-hour direction prediction is ~noise.

What our 188 hours show (maker = rest the favorite's bid, no fee):
- CALIBRATION confirms the bias here: 70c favorites win 72%, 75c→77%, 80c→81%, 90c→94% — all win
  MORE than their price. Buying favorites as a maker is +EV; buying longshots is not.
- BAND: targeting ~90-92c favorites is the sweet spot (85-99c band = +2.7c/contract, both halves
  positive). The very heavy 95-99c is flat; 80-90c is negative; taker is ~1.3c worse everywhere.
- TIMING is the biggest lever: entering at 15-20 min left is ~flat; 10 min = +2.3c (both halves);
  3 min = +3.2c (both halves). The current bot entering at 20 min sits in the dead zone.
- SPREAD: tight (<=2c) is a touch steadier.
- Slicing further (one minute + tight band + tight spread) overfits — halves diverge; don't trust it.

Optimized hourly params (vs current 75-94c / start 20m): MIN 0.85, MAX 0.98, TARGET 0.90,
START_MIN 10, END_S ~120, MAX_SPREAD 0.02, maker (already).

Dollar reality: the robust maker edge is ~+2c/contract/hour = ~$0.02/contract/hour, ~$0.48/
contract/day, and resting bids don't always fill so realized is lower. Real but tiny, from 7.8
days of one (falling) regime. Keep it on PAPER with the optimized params until it proves out
over more hours and regimes before any real money.

## 15-minute ETH / SOL / XRP: favorites in the last few minutes (Dec 5, 2026)

10. `python coin15_download.py 3000`, then `python coin15_edge.py`. Kalshi's 1-minute candles for the last 3,000
    windows of KXETH15M, KXSOL15M and KXXRP15M (Nov 4 to Dec 6, 2026). One entry per window, held to the end,
    per contract. "Maker" = a bid 1¢ over the best bid, no fee, filled only if the ask trades down to it in the
    next minute. "Taker" = buy the ask plus the fee. Ranked on the older 2/3, checked on the newest 1/3.

- **~90¢ favorites in the last 2-5 minutes lost money on all three coins**, both ways: about -0.5¢ to -4¢ a
  contract (85-95¢ band, all windows: ETH -0.7, SOL -1.8, XRP -1.5 taker; 0.0 / -1.4 / -1.3 maker). The later
  the entry, the worse (from 2 min left: -2.5¢ to -4.3¢). Kalshi prices these about right, a touch high.
- **Best on all three coins: 95-99¢ favorites, 3 to 2 minutes left, resting bid.** Older 2/3 vs newest 1/3:
  ETH -0.1 / +1.2¢, SOL +0.3 / +1.3¢, XRP +0.3 / +1.0¢ (±0.6). Starting at 4-5 min left was about the same.
- Buying the ask lost on every band, so the setup only bids. A 99¢ take-profit would give back the 1¢ edge, so
  it's off for these.
- Whether the price rose or fell into the band over the last minute made no reliable difference.
- Small edge, one month of one market regime. In the bot as the **15-min coins** setups (`bot/coins15.py`):
  off to start, real money (not paper) when turned on and the bot is Started in live.

## BTC 1hr Pro (Dec 6, 2026) — research/hourly_pro_bt.py
215 hours of KXBTCD minute candles (Nov 24 - Dec 6) + Coinbase BTC 1-minute closes; tuned on the older 2/3, checked on the
newest 1/3, buying the ask and paying the fee. A first run showed +18c a trade: that was a one-minute look-ahead (Coinbase
candle keys are start times). Fixed (prices shifted one minute). After the fix:
  * Model-only trading (buy the strike with the biggest model-vs-price gap): 9 of 231 settings positive in both parts. Not usable.
  * Favorites at 88-94c, 3-5 minutes left, only if the model says the side is worth at least the ask: +3 to +8c a contract after
    fees, positive in both parts at L3/L4/L5; 6 minutes and 2 minutes were negative in places. 30-60 trades per setting: small.
  * Setup: bot/hourly_pro.py (paper only, off by default).
