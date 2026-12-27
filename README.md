# kalbot

A trading bot for Kalshi's 15-minute "BTC price up in next 15 mins?" markets, with a
dashboard you run on your own computer.

## Start it

1. Install Python from python.org (on Windows, tick **Add python.exe to PATH**).
2. Double-click **start.bat** (Windows) or **start.command** (Mac).
   The first run takes about a minute to set up. After that it opens the dashboard
   in your browser at http://localhost:8765.
3. Press **Start**.

It starts in **Paper** mode: fake money, real Kalshi prices. Start it at least a minute
before a window opens (on the hour, :15, :30 or :45). It needs to watch one window open
to calibrate its price feeds against Kalshi's index, so it trades from the next window on.

Closing the black start window shuts the bot down.

## The dashboard

Top row, the four things to glance at:
- **Account**: total value (cash plus what's in open bets), and the per-trade and per-window caps.
- **Profit**: today, this week, this month or all time, with windows won and a running chart.
- **Current bet**: what's open right now (side, contracts, price), what it cost, what it's worth
  now, and what you get if Up or Down wins.
- **Buy signal**: WAIT, GET READY (a signal is holding, with a progress bar), or a flashing
  BUY UP / BUY DOWN when a setup's checklist is all green. It shows even while the bot is
  stopped, so you can see the moments it would trade. With sounds on in Settings, it chimes.

When the bot buys or closes a position, a banner pops up in the middle of the screen and a
ring pulses on the radar.

Below that:
- **Window radar**: the 15-minute window as a circle. Angle is time, the amber ring is the
  target, distance from it is how far BTC is above or below. Under it, the bot's chance of
  Up next to Kalshi's price.
- **BTC**: this window against the target, or the last 1 or 4 hours.
- **ETH, SOL, XRP**: three smaller charts, each coin's price this 15-minute window against its Kalshi
  target, with the distance from it and the Up price. Display only (Coinbase prices).
- **What the bot is checking**: each setup's checklist, live, with a tick for every condition met.
- **Who's buying**: a bar showing how much money real traders have spent buying Up vs Down
  this window, and a minute-by-minute chart (green above the line = Up, red below = Down).
- **Live Kalshi trades**: real trades by other people in this window: which side they
  bought, how many, at what price. (Kalshi has no public feed for its comments, so the
  dashboard shows what traders are actually doing instead.)
- **Bot activity**: the bot's own buys, exits and results.
- **How each setup is doing**: win rate, profit factor, and profit by setup.
- **Rules, price feeds and settled windows**: click to open.

## Your trade history is permanent

Everything is saved in **Documents\kalbot-history** (on Mac, Documents/kalbot-history),
outside the bot's own folder, so updates, re-downloads or deleting the bot never erase it:

```
trades.csv         one row per settled window (result, cost, fees, profit, balance, mode)
journal.csv        one row per trade (setup, side, price, fee, why, price move after, profit)
activity.jsonl     everything the bot did, in order
paper_state.json   the paper balance and any open paper bets
```

After a restart or update, the paper balance, open bets, settled windows, stats and recent
activity all come back. Open bets from before the restart still settle normally. RESET PAPER
starts a fresh paper balance but keeps the history. Settings > Account > Trade history has a
button that opens the folder. Older versions kept trades.csv in the bot's folder; the first
start copies it over.

## Profit vault: half of every win is locked away

Every time a window settles with a profit, the bot locks **50% of that profit** for good.
Locked money is never traded: every limit and every trade size is worked out from what's left.

- **Paper:** the locked money is set aside inside the paper account.
- **Demo and Live:** the locked money is moved out of Kalshi's crypto balance (the only money
  the bot can trade) into your main Kalshi balance, which API orders can't use. If a move
  fails, the amount stays locked and the bot tries again after the next window.
- Losses never take anything out of the vault.
- The record is kept in `vault.json` in your history folder, so it survives restarts and
  updates. There's no unlock button. RESET PAPER clears only the paper vault.
- The share is `VAULT_SHARE` in `config.py` (0.5).

The Account panel shows how much is saved, and `trades.csv` has a `locked` and `vault` column
for every window.

## 15-minute ETH / SOL / XRP late favorite (off to start, real money)

The ETH / SOL / XRP hourly favorites (Coins tab) work the same way: off to start, real money once turned on.
Updating to v62 switches any saved "paper money" choice on those three to real money and turns them off once;
turn them back on from the setup row.

Three setups, one per coin, on Kalshi's 15-minute ETH, SOL and XRP up/down markets (KXETH15M, KXSOL15M,
KXXRP15M), in `bot/coins15.py`. Near the end of each window, if one side is a heavy favorite at 95-99¢
with a tight spread, it rests a bid 1¢ over the best bid (no fee) between 3 and 2 minutes left and holds
it to the end. One contract, one trade per coin per window.

- Every coin starts **off**. Pick "ETH 15m", "SOL 15m" or "XRP 15m" above the setup cards to turn one on.
- Each coin's paper-money switch starts **off**: once turned on, it places real orders whenever the bot is
  Started in live or demo mode. In paper mode it uses pretend money. The card's PAPER / REAL buttons switch it.
- Settings are in the "15-min coins" tab.

Why 95-99¢ and not ~90¢: in one month of Kalshi data (3,000 windows a coin, `research/coin15_edge.py`),
~90¢ favorites in the last few minutes lost money on all three coins. 95-99¢ with a resting bid was the only
setup positive on all three in the newest third (about +1¢ a contract). Small edge, one month of data.

The BTC hourly favorite was retired on Dec 5, 2026: the bot no longer runs it and its panel and settings are gone.

## Hourly ladder (draft, paper money only)

A strategy on the hourly BTC ladder, running next to the 15-minute bot, with **its own $100 of paper money**. It can't place a real order. Settings are in the
"Hourly ladder" tab of `settings.json`; results go to the activity feed and `trades.csv` as
`hourly-multi-paper`.

With 10 minutes or less left in the hour it looks for the strike whose favorite costs closest to
85¢ (80-90¢, spread 3¢ or less). Once that price has held for 5 seconds it buys at the ask, spending
10% of its balance, never paying over 90¢. Then it waits a minute and does the same on a different
strike, up to 8 buys and 50% of its balance an hour, all held to settlement. Half of each winning
hour's profit goes to its own vault.

In a test on 322 hours of Kalshi data (Nov 21 - Dec 5 2026, `research/hourly_sizing.py`) this 80-90¢
band lost money buying the ask: $100 became $81. The 95-99¢ band in the last 5 minutes was the one
that held up ($100 to $144); it's still in the settings as the top leg (`HM_TOP_ON`, off).

## Updates while it runs

- **Settings apply on their own.** Edit `settings.json` (or have someone edit it for you) and the
  running bot loads the change within a few seconds. No restart.
- **New versions install on their own** ("Install updates while running", Settings > Account, on
  by default). Every 15 minutes the bot checks the update source. When a newer version exists it
  waits until nothing is open or resting and a window has just started, downloads it, **runs the
  new version's own tests on the download**, and only if they pass installs it, restarts itself
  and resumes trading in the same mode. A version that fails its tests is never installed or
  retried. The activity feed shows each step.
- **Private repo:** add a GitHub token in Settings > Account. Make a fine-grained token at
  github.com > Settings > Developer settings > Fine-grained tokens, with access to only this repo
  and **Contents: Read-only**. It's stored in `settings.json` on your computer only.
- **Undo the last update:** close the bot, then in its folder run `python updater.py --rollback`
  (with the `.venv` active), and start it again.
- Anything merged into the update branch ends up running with your money, so protect it on
  GitHub (Settings > Branches > require a pull request before merging).

## Money safety

kalbot **cannot deposit from or withdraw to your bank or card**. It has no code for it, and every
request it sends to Kalshi is checked against a short allowed list in `bot/kalshi.py` first.
Anything with "deposit", "withdraw", "bank", "card", "ach", "wire", "payment", "payout",
"funding" or "linked" in it, or anything not on the list, is refused before it leaves your
computer. The only money it moves is between your two Kalshi balances, and only when you press
MOVE FUNDS.

Click **SAFETY** at the top of the dashboard to see this page live: a check that runs the
forbidden requests against the guard, the full allowed list, the limits in force, and every
request the bot has made to your account.

## Modes

| Mode | Money | Needs |
|---|---|---|
| Paper | Simulated, on live Kalshi prices and trades | Nothing |
| Demo | Kalshi's practice exchange (fake money, real order handling) | A key from demo.kalshi.co |
| Live | Real money | A key from kalshi.com: Account, then API keys |

Add your key ID and paste the private key in **Settings**. It's saved only in the
`keys` folder on your computer.

## Does it make money?

Not reliably, as far as the data shows. I tested 672 real Kalshi windows and four weeks of
hourly markets; the scripts are in `research/`. Kalshi's prices were well calibrated and
no setup beat them consistently. This bot is built around discipline instead: it only
trades its setups at set times, sizes every trade the same way, cuts losers and banks
winners by rule, and stops when its limits say stop. Run it in Paper first and judge it
by the Performance panel, not by a few windows.

## Going live: checklist

1. **Make an API key** on kalshi.com: Account, then API keys. Save the private key file
   somewhere safe. Kalshi shows it only once.
2. In kalbot, open **Settings > Account**, paste the key ID and the private key, and press
   **Save key**.
3. Pick **Demo** first (demo.kalshi.co has its own keys and fake money). Press **Check
   connection**, then **Place a test order**, then **Start**. Let it trade a few windows.
4. Switch to **Live**. Press **Check connection**. Bots can only spend Kalshi's **crypto
   balance**, which is separate from your main balance. Use **Move funds** to put in only
   what you're willing to lose.
5. Set **Risk > Live: most money the bot may use** to that amount or less.
6. Press **Place a test order** (one contract bid at 1¢, canceled right away), then **Start**.

Watch the first few windows. The strip under the header shows Kalshi's real cash, open
bids, time since the last sync, and API errors. **Cancel all bot orders** stops trading and
pulls every bot order off Kalshi.

## Live safety features

- **Kalshi's records are the source of truth.** Every fill is read back from your Kalshi fill
  history and counted once, at its real price and fee.
- **Bids expire on their own** after 2 minutes, and before the window closes, so a frozen,
  crashed or closed bot can't leave orders sitting on Kalshi.
- **Kalshi-side kill switch.** All bot orders join a Kalshi order group. If more than
  "max contracts filled in 15 seconds" fill that fast, Kalshi cancels them all and the bot stops.
- **Leftover orders are cleaned up.** Every bot order is tagged `kalbot-`. On start and stop the
  bot cancels any it finds, including ones left by a crash. Orders you place by hand are untouched.
- **No duplicate orders.** If Kalshi times out on a new order, the bot looks it up instead of
  resending.
- **Rate limits.** Requests are paced to your API tier, and the bot backs off if Kalshi says slow down.
- **Hard stops.** A rejected key, a blocked account or a tripped kill switch stops trading and
  cancels everything. Running short on cash pauses new orders for a minute.
- **Bankroll cap.** The bot never sizes off more than your "most money the bot may use", even
  if your account holds more.
- **Audit log.** Everything the bot does is written to `logs/kalbot-DATE.log`.

Don't trade the same 15-minute market by hand while the bot is running: Kalshi nets positions
per market, so the bot's numbers would be off.

## How it trades

Kalshi settles each window on the **average of 60 one-second CF Benchmarks BRTI prices**
before the close, compared to the same average before the open (the "target").

Every half second the bot runs the same checklist, in this order:

1. **Exits first.** Open positions are checked even when new entries are paused.
   Closing early on Kalshi means buying the other side (1 Up + 1 Down always pays $1), so
   the result is locked in whatever BTC does next.
   - Take profit at +10¢ per contract, stop loss at −12¢, trailing stop 6¢ from the best.
   - The take-profit is a resting bid on the other side, placed right after the buy at the
     price that locks in +10¢. It fills as a maker: no fee, no spread. The stops still buy at
     the ask, and pull the take-profit bid first.
   - Time stop: a momentum trade still not in profit after 4 minutes is closed.
   - No exits in the last 45 seconds; the bot lets those settle.
   - Late-favorite positions are held to settlement unless you turn their exits on.
   - **Hard stop** (on by default, Settings > Exits): if a side you hold falls below 5¢, the
     bot sells right away by buying the other side at the ask. It works for every setup, even
     with "Manage exits" off, up to the final seconds, and pulls any take-profit bid first.
2. **Setups.** Two are on by default, each with its own time slot and price band:
   - **Nothing is bought before minute 3** of a window, by any setup ("No new buys before
     this minute" in Settings > Entries). Exits still run the whole time.
   - **Momentum** (minutes 3 to 14): BTC is clearly on one side of the target (about one
     standard deviation of the remaining move) and that side costs 50-95¢. The signal
     has to hold for 10 seconds before it buys, so one tick doesn't trigger it.
   - **Technical analysis** (Settings > Technical): momentum skips buying when BTC looks
     overextended in that direction: a run of more than 2.5 standard deviations over the
     last 5 minutes, or a 1-minute RSI above 75 (for Up) or below 25 (for Down). It's
     computed from the bot's own live prices, nothing extra is downloaded.
   - **Late favorite** (last 3 minutes, not the final 20 seconds): a side priced 80-94¢
     that the model agrees with strongly.
   - **Mid favorite** (off by default, Settings > Entries): with under 5 minutes left, buy
     1 contract of whichever side is priced 65-75¢, once the price has stayed in that range
     for 7 seconds. If it leaves the range, the count starts over and any waiting bid is
     canceled. Price and time are its only conditions (no model, trend, TA, volatility,
     spread or depth checks) and it never pays over 75¢. It takes profit once its side is worth
     98¢ (a resting 2¢ bid on the other side, no fee), then sits out the rest of the window.
   - Momentum and late favorite also check BTC's last 60 seconds: momentum needs the move to agree with it and
     skips sudden spikes; late favorite stands aside if the lead is shrinking fast.
     Momentum also needs the price to be worth it after the fee.
   - Off by default: maker quoting, lag and final-minute lock-in.
   - **1 BET / 15 MIN** (button at the top, off by default): forces the bot's best guess every
     window, with 5 minutes left, sized at 2% and held to the end, even when no setup fires
     and outside trading hours. It's for seeing the bot's win rate quickly. These show up as
     "forced" in the stats, separate from the real setups. In Live it uses real money.
3. **Rules gate.** Any "no" means no trade, and the reason goes in the blotter as SKIP:
   - Blackout times (default 8:28-8:36 for US data releases). Otherwise it trades every day, all day.
   - Each setup buys once per window (no adding to the same bet), at most 2 entries per
     window and 30 per day.
   - After 3 losing windows in a row, a 30-minute pause.
   - Daily stop at −20%, daily profit lock at +10%, weekly stop at −30%, drawdown stop at −25%.
   - Volatility must be in a normal range; the spread at most 3¢; enough contracts at the ask.
   - **Paper nonstop** (on by default, Paper only): the daily, weekly and drawdown stops, the
     profit lock, the losing-streak pause and the daily trade cap are off, and up to 4 trades
     can be open per window. It keeps going until you press STOP or the paper money runs out.
     Demo and Live always use every rule.
   - **Patient entries** (default): instead of paying the asking price, the bot posts a
     limit order one cent above the best bid (never at the ask) and waits up to 10 seconds.
     If the bid rises it follows it up, but never past the setup's price limit. If nobody
     sells to it, it cancels and skips the trade (up to 3 tries per setup per window).
     Makers pay no fee on these markets and don't pay the spread, which saves about
     2-3¢ per contract. Set Entry style to "instant" in Settings > Entries to take the
     ask instead, or turn on the fallback to buy at the ask when a bid doesn't fill.
     Exits always take the ask, because getting out fast matters more there.
   - **Auto** (the default entry style) keeps score for each setup: how many bids fill, and
     how far the price moves in the 30 seconds after a fill. If fewer than 1 in 4 bids
     fill, or the price moves against fills by more than the 2.5¢ bidding saves, that setup
     switches to buying at the ask for the rest of the day and tries bidding again tomorrow.
     The "How each setup is doing" panel shows the score and any switch.
4. **Size.** Fixed (5% of the account), volatility-scaled (smaller when BTC is wild) or
   fractional Kelly, never above 5% per trade or 15% per window. On a small account where 5%
   is less than one contract, it buys 1 contract if that fits the window cap and your cash
   ("Always allow at least 1 contract" in Settings > Discipline). Every order has a price
   limit 1¢ above the ask, so it never chases.
5. **Journal.** Every fill is written to `journal.csv` with its reason, markouts and result.

Safety features:
- Price is the median of Coinbase, Kraken and Bitstamp. Every window it measures the gap
  to Kalshi's real index using the published target and corrects for it.
- All limits are percentages of the account, re-measured at each window, so they shrink
  after losses.
- Presets in Settings: Careful, Balanced (default) and Bold. Every rule is also adjustable
  in the Schedule, Entries, Filters, Exits and Discipline tabs.

## Files

```
start.bat / start.command   one-click launch
app.py                      dashboard server
web/index.html              the dashboard
bot/engine.py               the checklist: exits, setups, rules gate, sizing, orders
bot/discipline.py           schedule, blackouts, trade caps, loss-streak pause, weekly stop, filters
bot/exits.py                take profit, stop loss, trailing stop
bot/journal.py              per-fill journal, markouts, performance stats
bot/model.py                probability model for 60-second-average settlement
bot/strategies.py           momentum, late favorite, maker, lag, sizing modes
bot/ta.py                   technical analysis: recent run size and RSI (overextended filter)
bot/kalshi.py               Kalshi API v2 (markets, book, V2 orders, signing, rate limits)
bot/feeds.py                Coinbase/Kraken/Bitstamp median + BRTI calibration
bot/exchange.py             paper fills and real Kalshi orders
bot/risk.py                 daily stop, profit lock, drawdown stop, per-trade and window caps
backtest.py                 replay recorded data with different settings
tests/                      python -m pytest -q  (includes live trading against a simulated Kalshi)
trades.csv                  one row per settled window
journal.csv                 one row per fill, with its reason, markouts and result
data/                       recorded market data for backtests
```

## Testing settings

The bot records everything it sees into `data/`. To see how different settings would
have done on that data:

```
.venv\Scripts\activate        (Mac: source .venv/bin/activate)
python backtest.py
```

## Things to know

- Paper fills for taker orders use the real Kalshi book at that moment, so they're close to
  live, but a live order can still miss if the book moves first.
- Paper bids fill in whole contracts, like live orders. Paper maker fills are an estimate: a bid fills when Kalshi prints a trade below it,
  plus a share of trades printed exactly at it ("Paper: share of at-price trades").
  Real queue position can be worse, so expect live results to trail paper.
- The book is checked every half second over Kalshi's public API. Professional market
  makers react in milliseconds, so you'll get picked off sometimes. Keep the maker edge
  wide and watch "If Up wins / If Down wins" for one-sided buildup.
- Run Demo before Live to confirm orders, cancels and fills work with your key.

## AI bot (Bitcoin, 1 hour chart)

A separate program in `ai_trader/` that trades Bitcoin itself on Kraken, Coinbase or Bybit, not Kalshi. Open it with
the AI BOT button (`/trader`). Settings, keys and history live in `trader_data/`, which updates never touch.

- Paper by default. Real money needs `PAPER_TRADING=False` and exchange keys in `trader_data/.env`.
- One AI decision an hour, five seconds after the candle closes. `risk_engine.py` can veto it; nothing vetoes the risk engine.
- Backtest the rules: `cd ai_trader`, then `python backtester.py --days 730`.
