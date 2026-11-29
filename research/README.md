# Research: is there an edge?

These scripts download Kalshi's real trade history for the 15-minute BTC markets and test
where money is made. Run them from this folder (`python download_kalshi.py 288` etc.).

1. `python download_kalshi.py 288` downloads the last 288 settled windows (3 days) and every trade. About 10 to 20 minutes.
2. `python download_kraken.py <start_unix> <end_unix>` downloads Kraken BTC trades for the same span (for the model test).
3. `python edge_report.py`: who made money (patient bidders vs buyers who cross the spread) by price and minute, plus price calibration.
4. `python model_test.py`: does the bot's Bitcoin model predict outcomes better than Kalshi's own price?
5. `python favorite_test.py`: does buying the favorite pay, tested on older vs newer windows?

Results on Nov 25 to 28, 2026 (288 windows, 15 million trades):
- Kalshi's prices were well calibrated: 70-80¢ contracts won 75% of the time.
- Patient bidders made about +0.3¢ per contract on average, which isn't clearly above zero.
  Buyers who crossed the spread lost about 1.1¢ per contract after fees.
- Kalshi's price predicted outcomes better than the bot's model in every part of the
  window, and the model added no information on top of it.
- No price band or time slot made money consistently on both the older and the newer half of the data.
