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
