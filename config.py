"""Settings for kalbot. Defaults live here; anything changed in the dashboard is saved
to settings.json and loaded on startup. Code reads config.NAME at call time, so changes
from the dashboard apply immediately."""
import json
import os

ROOT = os.path.dirname(os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(ROOT, "settings.json")
KEY_FILE = os.path.join(ROOT, "keys", "kalshi_private_key.pem")
DATA_DIR = os.path.join(ROOT, "data")
LOG_DIR = os.path.join(ROOT, "logs")


def _default_history_dir():
    """Trade history lives OUTSIDE the bot's folder, so updates, re-downloads or deleting the
    folder never touch it. Windows/Mac: Documents/kalbot-history."""
    home = os.path.expanduser("~")
    docs = os.path.join(home, "Documents")
    return os.path.join(docs if os.path.isdir(docs) else home, "kalbot-history")


HISTORY_DIR = os.environ.get("KALBOT_HISTORY_DIR") or _default_history_dir()
TRADE_LOG = os.path.join(HISTORY_DIR, "trades.csv")          # one row per settled window
JOURNAL_FILE = os.path.join(HISTORY_DIR, "journal.csv")      # one row per fill
ACTIVITY_FILE = os.path.join(HISTORY_DIR, "activity.jsonl")  # everything the bot did, in order
STATE_FILE = os.path.join(HISTORY_DIR, "paper_state.json")   # paper balance and open positions
HOURLY_STATE_FILE = os.path.join(HISTORY_DIR, "hourly_paper.json")   # hourly paper balance and open bets
HM_STATE_FILE = os.path.join(HISTORY_DIR, "hourly_multi_paper.json")  # hourly ladder (draft) paper balance and open bets
HP_STATE_FILE = os.path.join(HISTORY_DIR, "hourly_pro_paper.json")    # BTC 1hr Pro paper balance and open bets
VAULT_FILE = os.path.join(HISTORY_DIR, "vault.json")         # locked profits, per mode (never traded)
PRESETS_FILE = os.path.join(HISTORY_DIR, "presets.json")     # your saved settings presets
REPORTS_FILE = os.path.join(HISTORY_DIR, "reports.jsonl")    # group reporting: one text line per settled window
CALIBRATION_FILE = os.path.join(HISTORY_DIR, "calibration.json")   # last measured gap to Kalshi's index


def ensure_history():
    """Create the history folder and bring over files from older versions that kept them in
    the bot's own folder (copied, never moved, so nothing can be lost)."""
    import shutil
    try:
        os.makedirs(HISTORY_DIR, exist_ok=True)
        for name in ("trades.csv", "journal.csv"):
            old, new = os.path.join(ROOT, name), os.path.join(HISTORY_DIR, name)
            if os.path.exists(old) and not os.path.exists(new):
                shutil.copy2(old, new)
        return True
    except OSError:
        return False

# ---------------- Fixed ----------------
API = {"live": "https://api.elections.kalshi.com/trade-api/v2",
       "demo": "https://demo-api.kalshi.co/trade-api/v2",
       "paper": "https://api.elections.kalshi.com/trade-api/v2"}
CRYPTO_SHARD = 2           # Kalshi runs crypto markets on exchange shard 2
QUOTE_TTL_S = 120          # resting bids expire on their own if the bot stops responding
VAULT_SHARE = 0.5          # share of every winning window's profit locked away for good (bot/vault.py)


def api_base(mode):
    """KALBOT_API_BASE overrides every mode (used by the test suite's simulated Kalshi)."""
    return os.environ.get("KALBOT_API_BASE") or API[mode]
SERIES = "KXBTC15M"
HOURLY_SERIES = "KXBTCD"   # hourly BTC "above $X" ladder (bot/hourly.py, paper only)
HOURLY_POLL_S = 2.0
WINDOW_SECONDS = 900
TWAP_SECONDS = 60          # Kalshi averages 60 one-second BRTI prints before the close
PORT = 8765

# ---------------- Editable in the dashboard ----------------
# (name, default, label, help, group)
FIELDS = [
    # ---- Account
    ("MODE", "paper", "Mode", "paper = simulated money on real Kalshi prices. demo = Kalshi's practice exchange. live = real money.", "Account"),
    ("PAPER_START_BALANCE", 100.0, "Paper starting balance ($)", "", "Account"),
    ("PAPER_NONSTOP", True, "Paper: keep trading until I press Stop or the money runs out", "Paper only. Turns off the daily stop, profit lock, weekly stop, drawdown stop, losing-streak pause and daily trade cap so you can watch it trade nonstop. Never applies to Demo or Live.", "Account"),
    ("PAPER_MAX_TRADES_PER_WINDOW", 4, "Paper: max entries per window", "Paper only, when nonstop is on. Lets several trades be open at once.", "Account"),
    ("KALSHI_KEY_ID", "", "Kalshi API key ID", "From kalshi.com > Account > API keys. Only needed for demo or live.", "Account"),
    ("AUTO_UPDATE", True, "Update automatically when started", "Gets the newest version each time you run start.bat. Your key, settings and history are kept.", "Account"),
    ("AUTO_UPDATE_LIVE", False, "Install updates while running", "Off (default): the bot checks for a new version every 15 minutes and shows UPDATE READY, but never installs on its own — you click UPDATE AND RESTART when it suits you. On: when a new version exists it waits until nothing is open or resting, tests the download, installs it, restarts and resumes trading on its own. Anything merged into the update branch would then run unattended, so leave this off unless you want that.", "Account"),
    ("UPDATE_REPO", "", "Update source (GitHub owner/repo)", "Leave blank to use the one that came with the bot.", "Account"),
    ("GITHUB_TOKEN", "", "GitHub token (only for a private update repo)", "A fine-grained token with read-only Contents access to just this repo. Kept in settings.json on this computer only.", "Account"),
    ("API_TIER", "basic", "Kalshi API tier", "basic, advanced or premier. Sets how fast the bot may send requests.", "Account"),
    ("SHARE_RESULTS", False, "Group reporting: share my results", "Off unless you turn it on from the Data tab, which asks you to confirm twice first. When on, after each window this bot sends its version, mode, balance, profit/loss and each trade to the address below, so the group can compare results in one place. Turn it off any time to stop sending.", "Account"),
    ("REPORT_ENDPOINT", "", "Group reporting: address", "Where shared results are sent (an https URL the group's dashboard provides). Blank means nothing is sent even if sharing is on. Only the data listed above is sent, and only from this computer.", "Account"),

    # ---- Schedule: the bot trades every day, all day, except the blackout times (your computer's local time)
    ("USE_BLACKOUTS", True, "Use blackout times", "When off, the bot ignores the blackout times below and may trade at any hour. Turn it off to let the bot trade overnight.", "Schedule"),
    ("BLACKOUTS", "08:28-08:36", "Blackout times", "No new trades in these ranges every day. Default skips 8:30 ET US data releases. Add 13:58-14:10 on Fed days. Ignored while “Use blackout times” is off.", "Schedule"),

    # ---- Entries: the setups
    ("EARLIEST_ENTRY_MIN", 3, "No new buys before this minute of the window", "Applies to every setup. 3 = nothing is bought in the first 3 minutes; exits still run.", "Entries"),
    ("ENABLE_MOMENTUM", True, "Momentum setup", "Buy the side BTC is clearly favoring, mid-window, after the signal holds steady.", "Entries"),
    ("MOM_START_MIN", 3, "Momentum: earliest minute", "", "Entries"),
    ("MOM_END_MIN", 14, "Momentum: latest minute", "", "Entries"),
    ("MOM_Z", 1.0, "Momentum: how clear the lead must be", "In standard deviations of the move still possible. 1.0 = the model gives the side about 84%.", "Entries"),
    ("MOM_MIN_PRICE", 0.50, "Momentum: lowest price to pay ($)", "", "Entries"),
    ("MOM_MAX_PRICE", 0.95, "Momentum: highest price to pay ($)", "", "Entries"),
    ("MOM_CONFIRM_S", 10, "Momentum: signal must hold for (s)", "Waits for confirmation instead of jumping on the first tick.", "Entries"),
    ("ENTRY_STYLE", "auto", "How entries buy: auto, patient or instant", "patient = post a limit order at the bid and wait (no fee, no spread). instant = take the ask right away (pays the spread and the taker fee). auto = patient, but switches a setup to instant for the day if its bids rarely fill or the price keeps moving against them right after.", "Entries"),
    ("AUTO_MIN_TRIES", 12, "Auto: judge after this many bids", "", "Entries"),
    ("AUTO_MIN_FILL_RATE", 0.25, "Auto: switch if fewer bids than this fill", "0.25 = fewer than 1 in 4.", "Entries"),
    ("AUTO_MAX_ADVERSE", 0.025, "Auto: switch if price moves against fills by more than ($)", "Average move 30 seconds after a bid fills. 0.025 = 2.5¢, about what patient entries save.", "Entries"),
    ("ENTRY_WAIT_S", 10, "Patient entry: wait for a fill (s)", "If the order hasn't filled by then it's cancelled.", "Entries"),
    ("ENTRY_MAX_TRIES", 3, "Patient entry: tries per setup per window", "After this many unfilled orders the setup sits out the window.", "Entries"),
    ("ENTRY_FALLBACK_TAKER", False, "Patient entry: buy at the ask if it doesn't fill", "Off = skip the trade instead of paying up.", "Entries"),
    ("MOM_MIN_EDGE", 0.01, "Momentum: required value ($ per contract)", "Model chance minus price minus fee must be at least this, so it never overpays.", "Entries"),
    ("MOM_MAX_AGAINST_Z", 0.5, "Momentum: allow BTC moving against it by up to (std devs)", "Over the trend look-back. 0 = BTC must be moving the trade's way. 0.5 = a small move against is fine.", "Entries"),
    ("TREND_LOOKBACK_S", 60, "Trend check: look back (s)", "Entries need BTC's recent move to agree with the trade.", "Entries"),
    ("MOM_SPIKE_Z", 3.0, "Momentum: skip after a spike bigger than (std devs)", "Doesn't chase sudden jumps; waits for them to settle.", "Entries"),
    ("ENABLE_LATE_FAV", True, "Late Entry setup", "In the final minutes, buy a strong favorite and hold to settlement.", "Entries"),
    ("LATEFAV_START_S", 180, "Late Entry: start at (s left)", "", "Entries"),
    ("LATEFAV_END_S", 20, "Late Entry: stop at (s left)", "", "Entries"),
    ("LATEFAV_MIN_PRICE", 0.80, "Late Entry: lowest price ($)", "", "Entries"),
    ("LATEFAV_MAX_PRICE", 0.94, "Late Entry: highest price ($)", "Above this the payoff is too small for the risk.", "Entries"),
    ("LATEFAV_Z", 1.5, "Late Entry: how clear the lead must be", "1.5 = the model gives the side about 93%.", "Entries"),
    ("LATEFAV_MAX_AGAINST_Z", 1.0, "Late Entry: skip if BTC is moving against it by (std devs)", "Avoids buying a favorite while the lead is shrinking fast.", "Entries"),
    ("ENABLE_MIDFAV", False, "Mid Entry setup", "With under 5 minutes left, buy 1 contract of whichever side is priced 70-80¢, once the price has stayed in that range for 10 seconds. Price and time are its only conditions: no model, trend, TA, volatility, spread or depth checks. Held to settlement. Account-level stops still apply.", "Entries"),
    ("MIDFAV_START_S", 300, "Mid Entry: start at (s left)", "300 = 5 minutes left.", "Entries"),
    ("MIDFAV_END_S", 20, "Mid Entry: stop at (s left)", "Leaves time for a bid to fill before the window closes.", "Entries"),
    ("MIDFAV_MIN_PRICE", 0.70, "Mid Entry: lowest price ($)", "", "Entries"),
    ("MIDFAV_MAX_PRICE", 0.80, "Mid Entry: highest price ($)", "Never pays more than this, even when following a rising bid.", "Entries"),
    ("MIDFAV_CONFIRM_S", 7, "Mid Entry: price must stay in range for (s)", "If the price leaves the range, the count starts over and any waiting bid is canceled.", "Entries"),
    ("MAX_BUY_PRICE", 0.95, "Never buy at or above this price ($, 0 = off)", "Applies to every setup's entries, paper and real. A buy that would fill at this price or higher is refused. Exits, take-profit bids and the ladder lock are not affected. Note the 15-min coins only enter at 95-99¢, so they cannot trade while this is on.", "Entries"),
    ("ONE_CONTRACT_ONLY", True, "Every entry buys 1 contract only", "On: no setup ever buys more than one contract at a time, whatever its size settings say. Off: each setup uses its own sizing.", "Entries"),
    ("MIDFAV_CONTRACTS", 1, "Mid Entry: contracts per trade", "Used only when the percent below is 0.", "Entries"),
    ("MIDFAV_SIZE_PCT", 0.0, "Mid Entry: risk this share of the account per trade", "0 = use the fixed contract count above. 0.15 = spend up to 15% of the account on each mid-favorite trade (still capped by the per-window limit). Bigger size, bigger swings.", "Entries"),
    ("MIDFAV_CONFIDENCE", False, "Mid Entry: confidence checks", "Two extra checks before mid favorite buys, from a study of 1,329 windows (Oct 22 to Dec 3, 2026): its side's price must have risen into the range over the last minute, and BTC must be calm. Trades that passed both lost about 1.5¢ a contract instead of 4.4¢. Still not profitable on that data.", "Entries"),
    ("MIDFAV_RISE_MIN", 0.01, "Mid Entry: price rise over the last minute, at least ($)", "Its side's price now minus a minute ago. 0.01 = up at least 1¢. Sides that fell into the range won less often than their price said.", "Entries"),
    ("MIDFAV_MAX_VOL_BP", 1.0, "Mid Entry: skip if BTC is wilder than (bp/s, 1-minute moves)", "Measured from BTC's 1-minute moves over the last 30 minutes, so it reads lower than the Filters volatility number. Above 1.0, mid favorite lost about 9¢ a contract.", "Entries"),
    ("MIDFAV_TAKE_PROFIT", 0.99, "Mid Entry: take profit when its side reaches ($, 0 = hold to the end)", "Rests a bid on the other side right after buying (no fee): at 0.98 that's a 2¢ bid, so it closes the moment its side is worth 98¢ or more. Works even with Manage exits off. Mid Entry then sits out the rest of the window.", "Entries"),
    ("ENABLE_FORCED", True, "Late Backup", "If no setup bought this window, buy the market favorite once it sits at 85-95¢ in the last 2 minutes and holds there for 2 seconds. Held to the end. Shown as 'forced' in the stats, separate from the real setups. In Live this uses real money.", "Entries"),
    ("MOMENTUM_PAPER", False, "Momentum: paper money", "Off (default): real orders while the bot is Started in live/demo. On: this setup trades pretend money alongside, with its own paper account. In paper mode everything is paper anyway.", "Entries"),
    ("LATEFAV_PAPER", False, "Late Entry: paper money", "Off (default): real orders while Started in live/demo. On: pretend money, in its own paper account.", "Entries"),
    ("MIDFAV_PAPER", False, "Mid Entry: paper money", "Off (default): real orders while Started in live/demo. On: pretend money, in its own paper account.", "Entries"),
    ("FORCED_PAPER", False, "Late Backup: paper money", "Off (default): real orders while Started in live/demo. On: pretend money, in its own paper account.", "Entries"),
    ("ENABLE_SCALPER", False, "Early Scalper setup", "New and untested. Early in the window, when a side has fallen to about 30¢, buy it and sell once it is up 15¢ or more. Held to settlement if the bounce never comes. Starts on paper money and off: pick it on the dashboard.", "Entries"),
    ("SCALPER_PAPER", True, "Early Scalper: paper money", "On (default): pretend money, in its own paper account, even while the bot is Started live. Off: real orders.", "Entries"),
    ("ES_MAX_PRICE", 0.30, "Early Scalper: buy when a side is at or below ($)", "The trigger: a side that has fallen to this price.", "Entries"),
    ("ES_MIN_PRICE", 0.25, "Early Scalper: but not below ($)", "Skips a side that already crashed past the trigger, since cheap longshots lose more often than their price says.", "Entries"),
    ("ES_MIN_LEFT_S", 720, "Early Scalper: only with at least this many seconds left", "720 = 12 minutes left, so the first 3 minutes of the window. It ignores the 'no buys before minute' rule.", "Entries"),
    ("ES_TAKE_PROFIT", 0.18, "Early Scalper: sell once it is up ($)", "0.18 = 18¢ above what it paid, as a resting order (no fee). Also used by the 15-minute coin Early Scalpers. Use 0.15-0.20: a bigger target fills less often.", "Entries"),
    ("FORCE_AT_LEFT_S", 120, "Late Backup: only inside this many seconds left", "120 = the last 2 minutes of the window.", "Entries"),
    ("FORCE_SIZE_PCT", 0.02, "Late Backup: size (fraction of account)", "0.02 = 2%. At least 1 contract.", "Entries"),
    ("FORCE_MIN_PRICE", 0.85, "Late Backup: lowest favorite price ($)", "Only buys a favorite priced at least this. 0.85 = 85¢.", "Entries"),
    ("FORCE_CONFIRM_S", 2, "Late Backup: price must hold for (s)", "Waits this long with the favorite in the 85-95¢ range before buying.", "Entries"),
    ("FORCE_MAX_PRICE", 0.95, "Late Backup: highest favorite price ($)", "Skips if the favorite costs more than this. 0.95 = 95¢.", "Entries"),
    ("ENABLE_MAKER", False, "Market maker setup", "Rest bids on both sides below fair value. No fees, but fills tend to come right before bad moves.", "Entries"),
    ("ENABLE_LAG", False, "Lag setup (taker)", "Buys when the model disagrees with Kalshi. Lost money in testing.", "Entries"),
    ("ENABLE_LATE", False, "Final-minute model setup (taker)", "Lost money in testing.", "Entries"),

    # ---- Filters: conditions every new entry must pass
    ("MAX_SPREAD", 0.03, "Skip if Kalshi's spread is wider than ($)", "", "Filters"),
    ("MIN_DEPTH", 20, "Skip if fewer contracts than this at the best price", "Avoids thin books where you move the price yourself.", "Filters"),
    ("MAX_SLIPPAGE", 0.01, "Max slippage per order ($)", "Pays at most this much above the price it saw.", "Filters"),
    ("VOL_MIN_BP", 0.15, "Skip if BTC is quieter than (bp/s)", "Dead markets: moves too small to matter.", "Filters"),
    ("VOL_MAX_BP", 2.5, "Skip if BTC is wilder than (bp/s)", "Chaotic markets: outcomes close to a coin flip.", "Filters"),
    ("NO_TRADE_FIRST_S", 120, "Market maker / lag: skip first (s)", "", "Filters"),
    ("BUY_MIN_PRICE", 0.15, "Market maker / lag: never buy below ($)", "", "Filters"),
    ("BUY_MAX_PRICE", 0.85, "Market maker / lag: never buy above ($)", "", "Filters"),

    # ---- Other coins: hourly favorite on ETH / SOL / XRP ladders, each toggled on its own (bot/coins.py)
    ("ENABLE_ETH", False, "Ethereum hourly favorite", "Trades Kalshi's hourly ETH 'above $X' ladder the same way as the BTC hourly: late in the hour it rests a bid on the favorite nearest your price dial and holds it to settlement. Off to start; real money once on (see paper money below).", "Coins"),
    ("ETH_PAPER", False, "Ethereum: paper money", "Off (default): real orders on Kalshi while the bot is Started in live/demo (in paper mode it uses pretend money anyway). On: always pretend money. ETH is far thinner than BTC.", "Coins"),
    ("ETH_ENTRY_CENTS", 75, "Ethereum: enter near this price (¢)", "The dial. The favorite price the bot aims for. 75¢ is the mid-favorite standard.", "Coins"),
    ("ENABLE_SOL", False, "Solana hourly favorite", "Same as the ETH setup, on Kalshi's hourly SOL ladder. Off by default.", "Coins"),
    ("SOL_PAPER", False, "Solana: paper money", "Off (default): real orders while Started in live/demo. On: always pretend money. SOL is thin.", "Coins"),
    ("SOL_ENTRY_CENTS", 75, "Solana: enter near this price (¢)", "The dial. 75¢ is the mid-favorite standard.", "Coins"),
    ("ENABLE_XRP", False, "XRP hourly favorite", "Same as the ETH setup, on Kalshi's hourly XRP ladder. Off by default.", "Coins"),
    ("XRP_PAPER", False, "XRP: paper money", "Off (default): real orders while Started in live/demo. On: always pretend money. XRP is thin.", "Coins"),
    ("XRP_ENTRY_CENTS", 75, "XRP: enter near this price (¢)", "The dial. 75¢ is the mid-favorite standard.", "Coins"),
    ("MULTICOIN_TOLERANCE", 0.12, "Coins: how far from the dial a favorite can be ($)", "A favorite counts if its price is within this of the dial. 0.12 = ±12¢.", "Coins"),
    ("MULTICOIN_MAX_SPREAD", 0.03, "Coins: skip strikes with a spread wider than ($)", "These ladders are thinner than BTC, so a little wider than the BTC hourly.", "Coins"),
    ("MULTICOIN_START_MIN", 10, "Coins: start with this many minutes left", "", "Coins"),
    ("MULTICOIN_END_S", 120, "Coins: stop with this many seconds left", "", "Coins"),
    ("MULTICOIN_CONFIRM_S", 7, "Coins: price must stay in range for (s)", "", "Coins"),
    ("MULTICOIN_WAIT_S", 20, "Coins: cancel an unfilled bid after (s)", "", "Coins"),
    ("MULTICOIN_CONTRACTS", 1, "Coins: contracts per trade", "", "Coins"),
    ("MULTICOIN_POLL_S", 6, "Coins: seconds between checks", "A touch slower than BTC to stay under Kalshi's rate limits with several coins at once.", "Coins"),
    ("MULTICOIN_PAPER_BALANCE", 100.0, "Coins: paper starting balance each ($)", "", "Coins"),

    # ---- 15-minute coins: late favorite on ETH / SOL / XRP 15-minute up/down markets (bot/coins15.py)
    ("ENABLE_ETH15", False, "Ethereum 15-min late favorite", "Kalshi's 15-minute ETH up/down market. Near the end of each window, if one side is a heavy favorite (95-99¢) with a tight spread, it rests a bid 1¢ over the best bid (no fee) and holds it to the end. One trade a window. Off to start.", "15-min coins"),
    ("ETH15_PAPER", False, "Ethereum 15-min: paper money", "Off (default): real orders on Kalshi while the bot is Started in live or demo mode (in paper mode it uses pretend money anyway). On: always pretend money.", "15-min coins"),
    ("ENABLE_SOL15", False, "Solana 15-min late favorite", "Same as the ETH setup, on Kalshi's 15-minute SOL market. Off to start.", "15-min coins"),
    ("SOL15_PAPER", False, "Solana 15-min: paper money", "Off (default): real orders while Started in live/demo. On: always pretend money.", "15-min coins"),
    ("ENABLE_XRP15", False, "XRP 15-min late favorite", "Same as the ETH setup, on Kalshi's 15-minute XRP market. Off to start.", "15-min coins"),
    ("XRP15_PAPER", False, "XRP 15-min: paper money", "Off (default): real orders while Started in live/demo. On: always pretend money.", "15-min coins"),
    ("C15_MIN_PRICE", 0.75, "15-min coins: lowest favorite price ($)", "Set to 75-85¢ (was 95-99¢). One month of data (Nov 4 - Dec 6, 2026, 3,000 windows a coin) had favorites near 90¢ losing money on all three coins and 95-99¢ the only positive band, so this range is untested.", "15-min coins"),
    ("C15_MAX_PRICE", 0.85, "15-min coins: highest favorite price ($)", "Never pays more than this.", "15-min coins"),
    ("C15_START_S", 180, "15-min coins: start with this many seconds left", "180 = the last 3 minutes. Earlier starts (4-5 min) were about the same; the final minute was worse.", "15-min coins"),
    ("C15_END_S", 120, "15-min coins: stop with this many seconds left", "No new bids in the final 2 minutes, and a waiting bid is canceled then.", "15-min coins"),
    ("C15_MAX_SPREAD", 0.03, "15-min coins: skip if the spread is wider than ($)", "", "15-min coins"),
    ("C15_CONFIRM_S", 3, "15-min coins: price must stay in range for (s)", "", "15-min coins"),
    ("C15_WAIT_S", 20, "15-min coins: cancel an unfilled bid after (s)", "It may bid again while the setup still holds.", "15-min coins"),
    ("C15_POLL_S", 3, "15-min coins: seconds between checks", "", "15-min coins"),
    ("C15_STOP_LOSS", 0.10, "15-min coins: stop loss (¢ below your entry, 0 = off)", "If the favorite falls this far under what you paid, the bot sells out at the next price available, even if the price jumped past the stop. Use 0.18 for 18¢.", "15-min coins"),
    ("ETH15_STOP_LOSS", 0.10, "Ethereum 15-min: stop loss (¢ below your entry, 0 = use the shared one above)", "ETH's own stop. Overrides the shared 15-min stop for ETH only. 0.10 = 10¢.", "15-min coins"),
    ("ENABLE_ETH15S", False, "Ethereum 15-min Early Scalper", "New and untested. Early in the 15-minute window, when a side has fallen to 25-30¢, buys it and sells once it is up 18¢ (Early Scalper numbers above). No stop loss: held to the end if the bounce never comes. Off to start; paper money.", "15-min coins"),
    ("ETH15S_PAPER", True, "Ethereum 15-min Early Scalper: paper money", "On (default): pretend money. Off: real orders while the bot is Started in live/demo.", "15-min coins"),
    ("ENABLE_SOL15S", False, "Solana 15-min Early Scalper", "New and untested. Early in the 15-minute window, when a side has fallen to 25-30¢, buys it and sells once it is up 18¢ (Early Scalper numbers above). No stop loss: held to the end if the bounce never comes. Off to start; paper money.", "15-min coins"),
    ("SOL15S_PAPER", True, "Solana 15-min Early Scalper: paper money", "On (default): pretend money. Off: real orders while the bot is Started in live/demo.", "15-min coins"),
    ("ENABLE_XRP15S", False, "XRP 15-min Early Scalper", "New and untested. Early in the 15-minute window, when a side has fallen to 25-30¢, buys it and sells once it is up 18¢ (Early Scalper numbers above). No stop loss: held to the end if the bounce never comes. Off to start; paper money.", "15-min coins"),
    ("XRP15S_PAPER", True, "XRP 15-min Early Scalper: paper money", "On (default): pretend money. Off: real orders while the bot is Started in live/demo.", "15-min coins"),
    ("C15_PAPER_BALANCE", 100.0, "15-min coins: paper starting balance each ($)", "Used only in paper.", "15-min coins"),

    # ---- BTC 1hr Pro: model-checked late favorite on Kalshi's hourly BTC ladder, paper money only (bot/hourly_pro.py)
    ("ENABLE_HOURLY_PRO", False, "BTC 1hr Pro", "One trade an hour on Kalshi's hourly BTC ladder: in the last 5 to 2.5 minutes it looks at every strike, keeps the 88-94c favorites whose price is not above what the bot's own BTC model says they are worth, and buys the one the model likes best. Held to settlement. Paper money only, off until you pick it.", "BTC 1hr Pro"),
    ("HP_PAPER_BALANCE", 100.0, "BTC 1hr Pro: paper starting balance ($)", "", "BTC 1hr Pro"),
    ("HP_START_S", 300, "BTC 1hr Pro: start looking with this many seconds left", "Tested 3 to 5 minutes. 6 minutes and earlier lost money in the data.", "BTC 1hr Pro"),
    ("HP_END_S", 150, "BTC 1hr Pro: stop with this many seconds left", "Under about 2 minutes the data turned negative on the newest third.", "BTC 1hr Pro"),
    ("HP_MIN_PRICE", 0.88, "BTC 1hr Pro: lowest price to pay ($)", "", "BTC 1hr Pro"),
    ("HP_MAX_PRICE", 0.94, "BTC 1hr Pro: highest price to pay ($)", "Also never at or above the global buy cap.", "BTC 1hr Pro"),
    ("HP_MAX_SPREAD", 0.03, "BTC 1hr Pro: skip strikes with a spread wider than ($)", "", "BTC 1hr Pro"),
    ("HP_USE_MODEL", True, "BTC 1hr Pro: require the BTC model to agree", "The model is BTC's price and its last 30 minutes of 1-minute moves, treated as a bell curve, with the last-minute average Kalshi settles on. Off = buy any favorite in the band. In testing the model filter turned a +2c average into +3 to +8c.", "BTC 1hr Pro"),
    ("HP_MIN_EDGE", 0.0, "BTC 1hr Pro: model value minus price paid, at least ($)", "0 = the model must say the favorite is worth at least what you pay (before the fee). Higher = pickier, fewer trades.", "BTC 1hr Pro"),
    ("HP_VOL_MULT", 1.0, "BTC 1hr Pro: volatility multiplier", "1.0 = measured volatility as is. Higher = assumes bigger swings, so it asks for a bigger cushion.", "BTC 1hr Pro"),
    ("HP_CONFIRM_S", 3, "BTC 1hr Pro: pick must hold for (s)", "", "BTC 1hr Pro"),
    ("HP_CONTRACTS", 1, "BTC 1hr Pro: contracts per trade", "Capped at 1 while 'Every entry buys 1 contract only' is on.", "BTC 1hr Pro"),
    # ---- Hourly ladder (DRAFT): several small buys an hour across strikes, paper money only (bot/hourly_multi.py)
    ("ENABLE_HOURLY_MULTI", True, "Hourly ladder (draft, paper only)", "Draft. Several buys each hour on Kalshi's hourly BTC ladder, one per minute, each on a different strike: 80-90c favorites in the last 10 minutes, after the price holds for 5 seconds, 10% of the balance each, held to the end. Its own paper money; it never places a real order.", "Hourly ladder"),
    ("HM_PAPER_BALANCE", 100.0, "Ladder: paper starting balance ($)", "", "Hourly ladder"),
    ("HM_HIGH_ON", True, "Ladder: high leg (80-90c favorites, last 10 min)", "In the Nov 21 - Dec 5 test this band lost money buying the ask (10% a buy: $100 -> $81). Watch it in paper.", "Hourly ladder"),
    ("HM_HIGH_START_MIN", 10, "High leg: start with this many minutes left", "", "Hourly ladder"),
    ("HM_HIGH_MIN", 0.80, "High leg: lowest favorite price ($)", "", "Hourly ladder"),
    ("HM_HIGH_MAX", 0.90, "High leg: highest favorite price ($)", "Never pays more than this.", "Hourly ladder"),
    ("HM_HIGH_TARGET", 0.85, "High leg: pick the strike closest to ($)", "", "Hourly ladder"),
    ("HM_TOP_ON", False, "Ladder: top leg (95-99c favorites, last 5 min)", "Off: the 80-90c leg is used instead. This band was the one that held up in testing.", "Hourly ladder"),
    ("HM_TOP_START_MIN", 5, "Top leg: start with this many minutes left", "", "Hourly ladder"),
    ("HM_TOP_MIN", 0.95, "Top leg: lowest favorite price ($)", "", "Hourly ladder"),
    ("HM_TOP_MAX", 0.99, "Top leg: highest favorite price ($)", "", "Hourly ladder"),
    ("HM_TOP_TARGET", 0.97, "Top leg: pick the strike closest to ($)", "", "Hourly ladder"),
    ("HM_MID_ON", False, "Ladder: mid leg (70-90c favorites)", "Off: positive on average in the data, but it swung between the older and newer halves.", "Hourly ladder"),
    ("HM_MID_START_MIN", 20, "Mid leg: start with this many minutes left", "", "Hourly ladder"),
    ("HM_MID_END_MIN", 5, "Mid leg: stop with this many minutes left", "", "Hourly ladder"),
    ("HM_MID_MIN", 0.70, "Mid leg: lowest favorite price ($)", "", "Hourly ladder"),
    ("HM_MID_MAX", 0.90, "Mid leg: highest favorite price ($)", "", "Hourly ladder"),
    ("HM_MID_TARGET", 0.80, "Mid leg: pick the strike closest to ($)", "", "Hourly ladder"),
    ("HM_END_S", 60, "Ladder: no new bids with this many seconds left", "", "Hourly ladder"),
    ("HM_GAP_S", 60, "Ladder: at least this many seconds between buys of a leg", "Spreads buys over minutes instead of stacking them at once.", "Hourly ladder"),
    ("HM_CONFIRM_S", 5, "Ladder: price must stay in range for (s)", "Waits this long with the strike in the band before buying.", "Hourly ladder"),
    ("HM_WAIT_S", 30, "Ladder: cancel an unfilled bid after (s)", "", "Hourly ladder"),
    ("HM_MAX_SPREAD", 0.03, "Ladder: skip strikes with a spread wider than ($)", "", "Hourly ladder"),
    ("HM_MAX_DROP", 0.03, "Ladder: skip a favorite that fell more than ($) recently (0 = off)", "A safety check. In the data it made no measurable difference either way.", "Hourly ladder"),
    ("HM_DROP_LOOKBACK_S", 60, "Ladder: falling check looks back (s)", "", "Hourly ladder"),
    ("HM_MAX_BUYS", 8, "Ladder: most buys per hour", "Each on a different strike. Strikes in one hour win or lose together.", "Hourly ladder"),
    ("HM_HOUR_BUDGET_PCT", 0.50, "Ladder: most of the account committed per hour (share)", "Filled cost plus resting bids. A sharp late BTC move can take out every rung at once; this caps that loss.", "Hourly ladder"),
    ("HM_ENTRY", "ask", "Ladder: how it buys: ask, bid or bid_then_ask", "ask = buy at the asking price and pay the fee (held up best once bids had to earn their fills). bid = rest a bid 1c over the best bid. bid_then_ask = try the bid, buy the ask if it doesn't fill.", "Hourly ladder"),
    ("HM_SIZE_PCT", 0.10, "Ladder: spend this share of the balance per buy", "0.10 = 10%. Grows with wins, shrinks after losses; the vault is never counted. In testing, 10% made the most while staying positive if the edge is smaller than measured; 20% made a bit more but dropped 38% at its worst. 0 = use the fixed contracts below.", "Hourly ladder"),
    ("HM_CONTRACTS", 1, "Ladder: contracts per buy (when the share above is 0)", "", "Hourly ladder"),
    ("HM_MIN_ONE", True, "Ladder: always allow the first buy of an hour", "On a small account the budget can be less than one contract.", "Hourly ladder"),
    ("HM_LOCK_SCAN", False, "Ladder: look for cross-strike locks", "Yes on a lower strike + No on a higher strike pays at least $1. Takes both if they cost under $1 after fees. Never happened in the data.", "Hourly ladder"),
    ("HM_LOCK_MIN_EDGE", 0.01, "Ladder: lock must clear $1 by at least ($)", "", "Hourly ladder"),

    # ---- Technical analysis: computed from the bot's own BTC prices
    ("TA_ENABLE", True, "Skip buys when BTC looks overextended", "After a big run or an extreme RSI, expect some pullback and don't buy in the direction of the run.", "Technical"),
    ("TA_LOOKBACK_MIN", 5, "Run: look back (minutes)", "", "Technical"),
    ("TA_MAX_RUN_Z", 2.5, "Run: skip after a move bigger than (std devs, 0 = off)", "2.5 = a move over the look-back that big happens roughly 1 time in 80.", "Technical"),
    ("TA_RSI_LIMIT", 75, "RSI: skip Up above / Down below 100 minus (0 = off)", "14-period RSI on 1-minute closes. 75 = skip Up when RSI is over 75, Down when under 25.", "Technical"),
    ("TA_APPLY_LATEFAV", False, "Also apply to late-favorite trades", "Off = only momentum is filtered. A late favorite usually got there by running, so this filter would block most of them.", "Technical"),

    # ---- Exits
    ("ENABLE_EXITS", True, "Manage exits", "Close positions early on take-profit, stop-loss or trailing stop by buying the other side, which locks the result.", "Exits"),
    ("TP_PRICE", 0.99, "Take profit: close any position when its side reaches ($)", "Every setup, paper or real: right after a buy it rests a bid on the other side at 1 minus this (a 1¢ bid at 0.99), so the position closes the moment its side is worth this. That pairs the position, locking the profit, with no fee. 0 = off.", "Exits"),
    ("TAKE_PROFIT", 0.10, "Take profit at (+$ per contract)", "The 15-minute setups also lock in at least this much profit per contract when the math beats the 99¢ close above.", "Exits"),
    ("EXIT_MAKER_TP", True, "Take profit with a resting bid (no fee)", "Right after a buy, rests a bid on the other side at the price that locks in the take-profit, instead of paying the ask once it's reached. Makers pay no fee and no spread, about 2¢ a contract saved. Stop-loss, trailing and time stops still buy at the ask.", "Exits"),
    ("STOP_LOSS", 0.10, "Stop loss at (-$ per contract)", "", "Exits"),
    ("TRAIL_STOP", 0.06, "Trailing stop ($, 0 = off)", "After a gain of at least this much, exit if it gives back this much from its best.", "Exits"),
    ("TIME_STOP_S", 240, "Time stop (s, 0 = off)", "Close a momentum trade that still isn't in profit after this long.", "Exits"),
    ("HARD_STOP_PRICE", 0.05, "Hard stop: sell if a position falls below ($, 0 = off)", "Works even with Manage exits off, for every setup, up to the final seconds. 0.05 = the moment a side you hold is worth under 5¢, buy the other side at the ask to close it.", "Exits"),
    ("EXITS_STOP_S", 45, "Stop managing exits at (s left)", "In the settlement minute, holding is usually better than paying to exit.", "Exits"),
    ("EXIT_LATE_FAV", False, "Apply exits to late-favorite trades", "Off = late favorites are held to settlement.", "Exits"),

    # ---- Discipline & risk
    ("SIZING_MODE", "fixed", "Position sizing", "fixed = same % every trade. vol = smaller when BTC is wild. kelly = bigger when the edge looks bigger.", "Discipline"),
    ("RISK_PER_TRADE_PCT", 0.05, "Max per trade (share of account)", "0.05 = no single order uses more than 5% of the account.", "Discipline"),
    ("MIN_ONE_CONTRACT", True, "Always allow at least 1 contract", "On a small account the per-trade share can be less than one contract costs (5% of $10 is 50¢). On: buy 1 contract anyway, as long as it fits the per-window cap and your cash.", "Discipline"),
    ("MAX_WINDOW_PCT", 0.15, "Max per 15-min window (share of account)", "", "Discipline"),
    ("MAX_TRADES_PER_WINDOW", 2, "Max new entries per window", "", "Discipline"),
    ("MAX_ENTRIES_PER_SETUP", 1, "Max entries per setup per window", "1 = each setup fires once per window, no adding to the same bet", "Discipline"),
    ("MAX_TRADES_PER_DAY", 30, "Max new entries per day", "", "Discipline"),
    ("MAX_LOSS_STREAK", 3, "Pause after this many losing windows in a row", "", "Discipline"),
    ("COOLDOWN_MIN", 30, "Pause length (minutes)", "", "Discipline"),
    ("DAILY_PROFIT_LOCK_PCT", 0.10, "Stop for the day after gaining (share)", "0.10 = lock in the day once up 10%. 0 = off.", "Discipline"),
    ("DAILY_LOSS_PCT", 0.20, "Stop for the day after losing (share)", "", "Discipline"),
    ("WEEKLY_LOSS_PCT", 0.30, "Stop for the week after losing (share)", "", "Discipline"),
    ("MAX_DRAWDOWN_PCT", 0.25, "Stop after falling this far from the peak", "", "Discipline"),
    ("KELLY_FRACTION", 0.15, "Kelly fraction (kelly sizing)", "", "Discipline"),
    ("VOL_TARGET_BP", 0.6, "Target volatility (vol sizing, bp/s)", "At or below this BTC volatility, trades use full size.", "Discipline"),
    ("PACE_BUDGET", True, "Spread the window budget over the window", "", "Discipline"),
    ("LIVE_BANKROLL_USD", 50.0, "Live: most money the bot may use ($)", "", "Discipline"),
    ("KILL_CONTRACTS_15S", 60, "Live: max contracts filled in 15 seconds", "Kalshi itself cancels every bot order if more fill this fast.", "Discipline"),

    # ---- Market maker details
    ("MAKER_EDGE", 0.02, "Maker: bid below fair by ($)", "", "Maker"),
    ("MAKER_SIZE", 10, "Maker: most contracts per bid", "", "Maker"),
    ("MAKER_MAX_INV", 20, "Maker: max one-sided contracts", "", "Maker"),
    ("MAKER_SKEW", 0.04, "Maker: inventory skew ($)", "", "Maker"),
    ("MAKER_START", 120, "Maker: start after (s)", "", "Maker"),
    ("MAKER_STOP", 90, "Maker: stop before close (s)", "", "Maker"),
    ("MAKER_MIN_REQUOTE_S", 2.0, "Maker: min seconds between requotes", "", "Maker"),
    ("LAG_MIN_EDGE", 0.04, "Lag: min edge after fees ($)", "", "Maker"),
    ("LAG_ENTRY_START", 120, "Lag: skip first (s)", "", "Maker"),
    ("LAG_ENTRY_END", 840, "Lag: stop at (s into window)", "", "Maker"),
    ("LATE_WINDOW", 60, "Final-minute model: last N seconds", "", "Maker"),
    ("LATE_MIN_EDGE", 0.02, "Final-minute model: min edge ($)", "", "Maker"),
    ("LATE_MAX_PRICE", 0.97, "Final-minute model: max price ($)", "", "Maker"),

    # ---- Model
    ("MODEL_WEIGHT", 0.2, "Trust in the bot's model vs Kalshi's price", "0 = copy Kalshi's price, 1 = trust the model fully.", "Model"),
    ("VOL_MULT", 1.15, "Volatility cushion", "Above 1 assumes bigger swings than measured.", "Model"),
    ("VOL_HALFLIFE_S", 900, "Volatility memory (s)", "", "Model"),
    ("PAPER_QUEUE_FACTOR", 0.3, "Paper: share of at-price trades you'd get", "", "Model"),
    ("RECORD", True, "Record data for backtests", "", "Model"),
]
DEFAULTS = {f[0]: f[1] for f in FIELDS}

# Retired (Dec 5, 2026): the BTC hourly favorite (bot/hourly.py). The bot no longer runs it and it is
# gone from the dashboard and settings. These stay as fixed values only because bot/hourly.py and its
# tests still read them; settings.json can no longer change them.
ENABLE_HOURLY = False
HOURLY_PAPER = True
HOURLY_PAPER_BALANCE = 100.0
HOURLY_START_MIN = 10
HOURLY_END_S = 120
HOURLY_MIN_PRICE = 0.85
HOURLY_MAX_PRICE = 0.98
HOURLY_TARGET_PRICE = 0.9
HOURLY_MAX_SPREAD = 0.02
HOURLY_USE_MODEL = True
HOURLY_MIN_EDGE = 0.0
HOURLY_CONFIRM_S = 10
HOURLY_WAIT_S = 20
HOURLY_CONTRACTS = 1
STALE_FEED_S = 5
LOOP_SECONDS = 0.5


def _coerce(name, value):
    default = DEFAULTS[name]
    if isinstance(default, bool):
        return value if isinstance(value, bool) else str(value).lower() in ("1", "true", "yes", "on")
    if isinstance(default, int) and not isinstance(default, bool):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    return str(value)


def apply(values):
    g = globals()
    for k, v in values.items():
        if k in DEFAULTS:
            g[k] = _coerce(k, v)
    if g["MODE"] not in ("paper", "demo", "live"):
        g["MODE"] = "paper"
    if g["SIZING_MODE"] not in ("fixed", "vol", "kelly"):
        g["SIZING_MODE"] = "fixed"
    if g["HM_ENTRY"] not in ("ask", "bid", "bid_then_ask"):
        g["HM_ENTRY"] = "ask"
    if g["ENTRY_STYLE"] not in ("auto", "patient", "instant"):
        g["ENTRY_STYLE"] = "auto"


def current():
    g = globals()
    return {k: g[k] for k in DEFAULTS}


def save():
    with open(SETTINGS_FILE, "w") as f:
        json.dump(current(), f, indent=2)


MIGRATION_FILE = os.path.join(HISTORY_DIR, ".coins_real_v61")   # kept outside the bot folder, so updates don't repeat it


def _migrate_coins_real():
    """Once (v61): the ETH / SOL / XRP hourly favorites switch to real money by default, so any saved
    'paper money' choice is replaced, and each one is turned off so nothing starts trading real money
    on its own. Turn them back on from the dashboard."""
    if os.path.exists(MIGRATION_FILE):
        return
    g = globals()
    for c in ("ETH", "SOL", "XRP"):
        g[f"ENABLE_{c}"] = False
        g[f"{c}_PAPER"] = False
    try:
        if os.path.exists(SETTINGS_FILE):
            save()
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(MIGRATION_FILE, "w") as f:
            f.write("ETH/SOL/XRP hourly favorites set to real money and turned off once (v61).\n")
    except OSError:
        pass


C15_V79 = {"C15_MIN_PRICE": 0.75, "C15_MAX_PRICE": 0.85, "C15_STOP_LOSS": 0.25}


def _migrate_c15_band():
    """Once (v79): saving any setting writes every value to settings.json, which froze the old 15-minute coin
    band (95-99c) and 18c stop over the new defaults. Replace those three saved values once, with the new
    ones: bid at 75-85c and a 25c stop. Change them in Settings afterwards and they stay changed."""
    marker = os.path.join(HISTORY_DIR, ".c15_band_v79")
    if os.path.exists(marker):
        return
    g = globals()
    g.update(C15_V79)
    try:
        if os.path.exists(SETTINGS_FILE):
            save()
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(marker, "w") as f:
            f.write("15-minute coins set to 75-85c with a 25c stop once (v79).\n")
    except OSError:
        pass


def _migrate_stops_10():
    """Once (v85): every stop loss (BTC, 15-minute coins, ETH 15-minute) goes to 10c. Saving any setting froze
    the old values in settings.json, so replace them once. Change them in Settings afterwards and they stay."""
    marker = os.path.join(HISTORY_DIR, ".stops_v85")
    if os.path.exists(marker):
        return
    globals().update({"STOP_LOSS": 0.10, "C15_STOP_LOSS": 0.10, "ETH15_STOP_LOSS": 0.10})
    try:
        if os.path.exists(SETTINGS_FILE):
            save()
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(marker, "w") as f:
            f.write("All stop losses set to 10c once (v85).\n")
    except OSError:
        pass


def _migrate_es_tp18():
    """Once (v86): the Early Scalper take-profit (BTC and the 15-minute coins) moves to 18c. Replaces the saved
    22c once; change it in Settings afterwards and it stays changed."""
    marker = os.path.join(HISTORY_DIR, ".es_tp_v86")
    if os.path.exists(marker):
        return
    globals()["ES_TAKE_PROFIT"] = 0.18
    try:
        if os.path.exists(SETTINGS_FILE):
            save()
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(marker, "w") as f:
            f.write("Early Scalper take-profit set to 18c once (v86).\n")
    except OSError:
        pass


def _migrate_es_tp():
    """Once (v84): the Early Scalper take-profit moves from 15c to 22c. Saving any setting froze the old
    value in settings.json, so replace it once. Change it in Settings afterwards and it stays changed."""
    marker = os.path.join(HISTORY_DIR, ".es_tp_v84")
    if os.path.exists(marker):
        return
    globals()["ES_TAKE_PROFIT"] = 0.22
    try:
        if os.path.exists(SETTINGS_FILE):
            save()
        os.makedirs(HISTORY_DIR, exist_ok=True)
        with open(marker, "w") as f:
            f.write("Early Scalper take-profit set to 22c once (v84).\n")
    except OSError:
        pass


def load():
    apply(DEFAULTS)
    if os.path.exists(SETTINGS_FILE):
        try:
            apply(json.load(open(SETTINGS_FILE)))
        except Exception as e:
            print(f"[config] settings.json unreadable, using defaults: {e}")
    _migrate_coins_real()
    _migrate_c15_band()
    _migrate_es_tp()
    _migrate_stops_10()
    _migrate_es_tp18()


def schema():
    return [{"name": n, "default": d, "label": l, "help": h, "group": g,
             "type": "bool" if isinstance(d, bool) else "number" if isinstance(d, (int, float))
            else "secret" if n.endswith("TOKEN") else "text"}
            for n, d, l, h, g in FIELDS]


load()
