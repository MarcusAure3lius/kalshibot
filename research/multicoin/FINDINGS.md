# Multi-coin concurrent late-favorite — data gathered 2026-12-05

Source: Kalshi public API (api.elections.kalshi.com), read-only.

## What exists
15-min up/down (KX{COIN}15M): BTC, ETH, SOL, XRP, DOGE, ADA, BNB, BCH, HYPE, NEAR, TON, ZEC (+ composite).
Hourly above/below ladder (KX{COIN}D): BTC, ETH, SOL, XRP, DOGE, AVAX, DOT, LINK, LTC, BNB, BCH, HYPE, NEAR, TON, XLM, ZEC, RIPPLE, SHIBA.
ETH & DOGE have both; AVAX is hourly-only (and sparse). Ladders open the next hour's event only ~1h ahead.

## Live favorite snapshot (fresh hourly event, ~57 min to close)
coin  favBid  favSpr  favVol  ladderVol  ladderOI
BTC    90c     1c     5389    118,191    103,884   excellent
XRP    86c     1c      480      1,528      1,526   tight, modest volume
SOL    91c     1c      131      3,314      3,159   tight, thin
ETH    89c     3c       84      2,855      2,510   ok spread, thin
DOGE   95c     3c        0          0          0   no activity this hour
AVAX   — no open event in the next hour —

## Raw favorite edge from recent settled strikes (NOT trustworthy — see caveat)
coin favWin% avgPx edge  medSpr(settled)
BTC  100.0   96.7  +3.3   –
ETH   97.0   95.5  +1.5   –
SOL  100.0   93.5  +6.5   –
XRP  100.0   96.3  +3.7   7c
DOGE 100.0   96.2  +3.8   57c   <-- untradeable spread

Caveat: uses last traded price (look-ahead: last trade is near settlement when outcome is ~known),
and 10-65 events of one recent regime. These are optimistic; not comparable to the rigorous BTC
time-sliced + realistic-fill +~2c figure. DOGE/AVAX fail the liquidity gate regardless.

## Verdict
Liquidity, not availability, is the gate. BTC excellent; XRP/SOL/ETH tradable but 20-60x thinner;
DOGE wide/empty; AVAX sparse. Coins are highly BTC-correlated, so concurrency is NOT diversification.
