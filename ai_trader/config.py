"""Every setting, read from trader_data/.env and checked before anything runs."""
import os
from dataclasses import dataclass, field, replace

from dotenv import dotenv_values

import kalshi_client

HERE = os.path.dirname(os.path.abspath(__file__))
# Kept outside this folder, so updating the bot never touches your keys or trade history.
DATA_DIR = os.environ.get("TRADER_DATA_DIR") or os.path.join(os.path.dirname(HERE), "trader_data")
ENV_FILE = os.path.join(DATA_DIR, ".env")

TIMEFRAME, TREND_TIMEFRAME = "1h", "1d"
CANDLE_SECONDS = 3600
WAKE_DELAY = 5                      # seconds after the candle closes
POLL_SECONDS = 10                   # how often an open position is looked after
RETRIES = 3
PARTIAL_AT_R = 1.5                  # take half off here, then move the stop to breakeven
PARTIAL_SHARE = 0.5
STOP_RANGE = (0.5, 5.0)             # ATR multipliers the AI may ask for
TARGET_RANGE = (1.0, 10.0)          # reward-to-risk ratios the AI may ask for
PAPER_SLIPPAGE = 0.0002
OFTEN = {"min_confidence": 0.40, "min_reward_to_fees": 1.0, "min_edge": 0.02, "max_kalshi_spread": 0.12,
         "stop": 1.0, "rr": 2.5}   # used when TRADE_STYLE=often
DEFAULT_FEES = {"kraken": (0.0040, 0.0080), "coinbase": (0.0060, 0.0120), "bybit": (0.0002, 0.00055), "kalshi": (0.0, 0.0)}
KALSHI_SERIES = "KXBTCD"            # the main bot's hourly "BTC above $X" ladder
KALSHI_FEE_RATE = 0.07              # Kalshi's standard quadratic taker fee: 0.07 * contracts * p * (1-p)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    paper: bool
    paper_start: float
    exchange: str
    symbol: str
    style: str
    market_type: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)
    maker_fee: float
    taker_fee: float
    fees_from_env: bool
    risk_per_trade: float
    max_drawdown: float
    halt_hours: float
    max_spread: float
    min_reward_to_fees: float
    min_kalshi_edge: float
    max_kalshi_spread: float
    max_notional: float
    max_dollars: float
    min_confidence: float
    entry_timeout: float
    entry_attempts: int
    entry_fallback: str
    max_slippage: float
    ai_provider: str
    ai_key: str = field(repr=False)
    ai_model: str
    ai_temperature: float
    telegram_token: str = field(repr=False)
    telegram_chat: str = field(repr=False)
    discord_url: str = field(repr=False)
    db_path: str

    @property
    def mode(self):
        return "paper" if self.paper else "live"

    @property
    def is_kalshi(self):
        return self.exchange == "kalshi"

    @property
    def can_short(self):
        # On Kalshi, "short" is just buying the NO side of the same contract: always available.
        return self.is_kalshi or self.market_type == "swap"

    @property
    def data_exchange(self):
        """Spot BTC price/indicators always come from a real exchange's public data, even when
        trading happens on Kalshi, since Kalshi has no 1h/1d candle history of its own to study."""
        return "kraken" if self.is_kalshi else self.exchange


def load(values=None):
    """Build the Config. Raises ConfigError naming every problem at once."""
    if values is None:
        values = {k: v for k, v in dotenv_values(ENV_FILE).items() if v is not None}
        values.update({k: v for k, v in os.environ.items() if k in KNOWN})
    problems = []

    def text(name, default=""):
        return str(values.get(name) or default).strip()

    def number(name, default, lo, hi, kind=float):
        raw = text(name, default)
        try:
            v = kind(raw)
        except ValueError:
            v = None
        if v is None or not lo <= v <= hi:
            problems.append(f"{name} must be a number from {lo} to {hi} (it is {raw!r})")
            return kind(default)
        return v

    def choice(name, default, options):
        v = text(name, default).lower()
        if v not in options:
            problems.append(f"{name} must be one of: {', '.join(options)}")
            return default
        return v

    paper = choice("PAPER_TRADING", "true", ("true", "false")) != "false"
    exchange = choice("EXCHANGE", "kalshi", tuple(DEFAULT_FEES))
    market_type = choice("MARKET_TYPE", "spot", ("spot", "swap"))
    if market_type == "swap" and exchange != "bybit":
        problems.append("MARKET_TYPE=swap only works with EXCHANGE=bybit")
    symbol = text("SYMBOL", "BTC/USDT").upper()
    if not symbol.startswith("BTC/"):
        problems.append("SYMBOL must be a BTC pair such as BTC/USDT or BTC/USD")
    if market_type == "swap" and ":" not in symbol:
        symbol += ":" + symbol.split("/")[1]
    maker, taker = DEFAULT_FEES[exchange]
    style = choice("TRADE_STYLE", "often", ("often", "careful"))
    provider = choice("AI_PROVIDER", "anthropic", ("anthropic", "openai"))
    ai_key = text("ANTHROPIC_API_KEY" if provider == "anthropic" else "OPENAI_API_KEY")
    model = text("AI_MODEL", "claude-sonnet-5-6" if provider == "anthropic" else "")
    if not model:
        problems.append("AI_MODEL is needed when AI_PROVIDER=openai")
    key, secret = text("EXCHANGE_API_KEY"), text("EXCHANGE_API_SECRET").replace("\\n", "\n")
    if not paper and exchange == "kalshi" and not kalshi_client.has_saved_key():
        problems.append("Real money needs a Kalshi API key saved on the main bot's Settings page first")
    elif not paper and exchange != "kalshi" and not (key and secret):
        problems.append("Real money needs EXCHANGE_API_KEY and EXCHANGE_API_SECRET")
    cfg = Config(
        paper=paper, paper_start=number("PAPER_START_BALANCE", "1000", 10, 1e9), exchange=exchange, symbol=symbol, style=style,
        market_type=market_type, api_key=key, api_secret=secret,
        maker_fee=number("MAKER_FEE", str(maker), 0, 0.02), taker_fee=number("TAKER_FEE", str(taker), 0, 0.02),
        fees_from_env=bool(text("MAKER_FEE") and text("TAKER_FEE")),
        risk_per_trade=number("MAX_RISK_PER_TRADE", "0.01", 0.0001, 0.05),
        max_drawdown=number("DAILY_MAX_DRAWDOWN", "0.05", 0.005, 0.5),
        halt_hours=number("HALT_HOURS", "24", 1, 720), max_spread=number("MAX_SPREAD", "0.0005", 0.00001, 0.01),
        min_reward_to_fees=number("MIN_REWARD_TO_FEES", "3", 1, 20),
        min_kalshi_edge=number("MIN_KALSHI_EDGE", "0.05", 0, 0.5),
        max_kalshi_spread=number("MAX_KALSHI_SPREAD", "0.08", 0.01, 0.5),
        max_dollars=number("LIVE_MAX_DOLLARS", "50", 5, 1e6) if not paper else float("inf"),
        max_notional=number("MAX_NOTIONAL", "0.95", 0.01, 1.0),
        min_confidence=number("MIN_CONFIDENCE", "0.60", 0, 1),
        entry_timeout=number("ENTRY_TIMEOUT", "45", 5, 600), entry_attempts=number("ENTRY_ATTEMPTS", "3", 1, 10, int),
        entry_fallback=choice("ENTRY_FALLBACK", "taker", ("taker", "skip")),
        max_slippage=number("MAX_SLIPPAGE", "0.0005", 0, 0.01), ai_provider=provider, ai_key=ai_key, ai_model=model,
        ai_temperature=number("AI_TEMPERATURE", "0.1", 0, 1), telegram_token=text("TELEGRAM_BOT_TOKEN"),
        telegram_chat=text("TELEGRAM_CHAT_ID"), discord_url=text("DISCORD_WEBHOOK_URL"),
        db_path=os.path.join(DATA_DIR, "bot_state.db"))
    if problems:
        raise ConfigError("; ".join(problems))
    if style == "often":
        cfg = replace(cfg, min_confidence=OFTEN["min_confidence"], min_reward_to_fees=OFTEN["min_reward_to_fees"],
                     min_kalshi_edge=OFTEN["min_edge"], max_kalshi_spread=OFTEN["max_kalshi_spread"])
    return cfg


KNOWN = {line.split("=")[0] for line in open(os.path.join(HERE, ".env.example"), encoding="utf-8")
         if "=" in line and not line.startswith("#")}
