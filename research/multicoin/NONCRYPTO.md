# Non-crypto markets — where an edge could live (data 2026-12-05)

Kalshi series by category: Sports 4374, Elections 2711, Politics 2686, Entertainment 2666,
Financials 1860, Economics 934, Climate/Weather 605, Crypto 308, ...

## Frequent, repeating, short-horizon series (the bot's structure)
- Financials: KXINXI (S&P 500 HOURLY), NASDAQ100I (Nasdaq HOURLY), INXAB (S&P daily above/below),
  INX/NASDAQ100 (daily range), KXRUTD (Russell daily). Weekdays/market-hours only.
- Weather: KXTEMPMIAH (Miami HOURLY directional temp), KXHIGH{CITY} daily highs (LAX, Trenton=KXHIGHTTTN,
  PHX, SAN, Tokyo, Beijing...), KXRAIND{CITY} daily rain. Run every day.

## Favorite edge + liquidity (settled strikes, 80-98c favorites — SAME inflated metric as crypto)
market           band  favWin%  avgPx  edge   medSpr  medVol
BTC hourly        226   100.0   96.6   +3.4    ~1c    1187
Miami temp hourly 405    97.8   94.8   +3.0    10c    2861
LA high daily       3   100.0   96.7   +3.3     –    113045
Trenton high       19   100.0   96.8   +3.2     –     311
S&P/Nasdaq hourly   — 0 settled returned (weekend/closed); measure on a weekday

## Reading
- The favorite-longshot "edge" is ~+3c EVERYWHERE — it's the same behavioral bias, and the same
  last-price look-ahead inflation. So it's market-wide, not crypto-special, and the real capturable
  number is smaller everywhere. What differs is the GATE:
  * Crypto hourly: tight 1c spreads -> best place to maker-capture the favorite edge.
  * Hourly temp: 10c spreads -> the +3c is eaten by spread; would need to take, not make.
  * Daily temp: outcomes resolve early -> almost no late in-band favorites (only 3 for LA).
- Two kinds of edge:
  1. Structural favorite-longshot (what the bot does): small, ~equal across markets, capped by spread.
     Best non-crypto fit = S&P/Nasdaq HOURLY (tight, liquid) but weekday-only and quant-competitive.
  2. Informational (better model than the market): WEATHER temperature is the classic big one — NWS/NOAA
     forecasts are very accurate and the markets are hobbyist-traded, so mispricings vs forecast can be
     large. Needs a forecast feed + model, not just resting on favorites. Different bot.
- Sports: favorite-longshot is documented, but each market is one-off and you face sharp bettors.

## Verdict
Same strategy, untapped: S&P/Nasdaq hourly. Biggest edge overall: weather via a forecast model.
Crypto stays the cleanest for pure favorite-maker (24/7, tight, liquid).
