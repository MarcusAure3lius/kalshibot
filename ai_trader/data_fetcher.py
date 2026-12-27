"""Market data and indicators. Everything the AI and the risk engine look at is built here."""
import functools
import logging
import time

import ccxt
import numpy as np
import pandas as pd
from ta.momentum import RSIIndicator
from ta.trend import ADXIndicator, EMAIndicator
from ta.volatility import AverageTrueRange, BollingerBands

import config

log = logging.getLogger("trader")


class DataError(Exception):
    pass


def retry(fn=None, *, attempts=config.RETRIES, base=1.0):
    """Exponential backoff (1s, 2s, ...) on network trouble. Only for calls that are safe to repeat."""
    if fn is None:
        return functools.partial(retry, attempts=attempts, base=base)

    @functools.wraps(fn)
    def wrapped(*a, **k):
        for i in range(attempts):
            try:
                return fn(*a, **k)
            except (ccxt.NetworkError, DataError) as e:
                if i == attempts - 1:
                    raise
                log.warning("%s failed (%s), retrying", fn.__name__, str(e)[:150])
                time.sleep(base * 2 ** i)
    return wrapped


def make_exchange(name, key="", secret="", market_type="spot"):
    ex = getattr(ccxt, name)({"apiKey": key, "secret": secret, "enableRateLimit": True, "timeout": 15000,
                              "options": {"defaultType": market_type}})
    ex.requests_trust_env = True                 # respect the computer's proxy settings
    ex.session.trust_env = True
    return ex


def frame(rows):
    df = pd.DataFrame(rows, columns=["time", "open", "high", "low", "close", "volume"]).astype(float)
    return df.drop_duplicates("time").sort_values("time").reset_index(drop=True)


def add_indicators(df):
    """ATR, ADX, EMAs, RSI, Bollinger width, volume ratio and swing structure. Closed candles only."""
    h, l, c, v = df["high"], df["low"], df["close"], df["volume"]
    df = df.copy()
    df["atr"] = AverageTrueRange(h, l, c, 14).average_true_range()
    df["atr_ratio"] = df["atr"] / df["atr"].rolling(20).mean()
    df["adx"] = ADXIndicator(h, l, c, 14).adx()
    for n in (20, 50):
        df[f"ema{n}"] = EMAIndicator(c, n).ema_indicator()
    df["rsi"] = RSIIndicator(c, 14).rsi()
    df["bb_width"] = BollingerBands(c, 20, 2).bollinger_wband() / 100
    df["bb_rank"] = df["bb_width"].rolling(100).rank(pct=True)
    df["vol_ratio"] = v / v.shift(1).rolling(20).mean()
    recent_h, recent_l = h.rolling(10).max(), l.rolling(10).min()
    df["higher_highs"] = (recent_h > recent_h.shift(10)) & (recent_l > recent_l.shift(10))
    df["lower_lows"] = (recent_h < recent_h.shift(10)) & (recent_l < recent_l.shift(10))
    return df


def classify(price, day_ema50, row):
    """The four market types, by the same rules the AI is given. The most dangerous one wins."""
    if row["atr_ratio"] > 2.0:
        return "HIGH_VOLATILITY_EVENT"
    if row["adx"] > 25 and price > day_ema50 and row["higher_highs"]:
        return "TRENDING_UP"
    if row["adx"] > 25 and price < day_ema50 and row["lower_lows"]:
        return "TRENDING_DOWN"
    return "RANGING"


def lean(close, ema20, can_short):
    """The simple rule behind TRADE_STYLE=often. Price is above its 20-hour average about half the time."""
    return "BUY" if close > ema20 else "SELL" if can_short else "WAIT"


class DataFetcher:
    def __init__(self, cfg, exchange=None, derivatives=None):
        self.cfg = cfg
        self.ex = exchange or make_exchange(cfg.data_exchange, market_type=cfg.market_type)
        # Spot exchanges have no funding rate, so it is read from OKX's public perpetual market.
        self.deriv = derivatives if derivatives is not None else make_exchange("okx", market_type="swap")

    @retry
    def candles(self, timeframe, limit, since=None):
        rows = self.ex.fetch_ohlcv(self.cfg.symbol, timeframe, since=since, limit=limit)
        if not rows:
            raise DataError(f"no {timeframe} candles")
        return frame(rows)

    @retry
    def ticker(self):
        """(bid, ask) from the top of the book."""
        t = self.ex.fetch_ticker(self.cfg.symbol)
        if not t.get("bid") or not t.get("ask"):
            raise DataError("no bid or ask")
        return float(t["bid"]), float(t["ask"])

    @retry
    def book(self):
        # Kraken and Coinbase only accept certain sizes; 50 suits all three, and only 10 are used.
        b = self.ex.fetch_order_book(self.cfg.symbol, 50)
        bids, asks = b["bids"][:10], b["asks"][:10]
        if not bids or not asks:
            raise DataError("empty order book")
        bid, ask = float(bids[0][0]), float(asks[0][0])
        nb, na = sum(float(r[1]) for r in bids), sum(float(r[1]) for r in asks)
        return {"bid": bid, "ask": ask, "spread": (ask - bid) / ((ask + bid) / 2),
                "imbalance": (nb - na) / (nb + na), "ask_to_bid": na / nb if nb else None}

    def derivatives(self):
        """Funding per 8 hours and open interest. Missing data is reported as None, never guessed."""
        out = {"funding_8h": None, "open_interest_btc": None, "open_interest_change_24h": None}
        try:
            f = retry(self.deriv.fetch_funding_rate)("BTC/USDT:USDT")
            hours = 8.0
            if f.get("interval"):
                hours = float(str(f["interval"]).rstrip("h"))
            out["funding_8h"] = float(f["fundingRate"]) * 8 / hours
        except Exception as e:
            log.warning("funding rate unavailable: %s", str(e)[:150])
        try:
            oi = retry(self.deriv.fetch_open_interest)("BTC/USDT:USDT")
            out["open_interest_btc"] = float(oi["baseVolume"] or oi["openInterestAmount"])
            rows = retry(self.deriv.fetch_open_interest_history)("BTC/USDT:USDT", "1h", None, 25)
            old = rows[0].get("openInterestValue") or rows[0].get("openInterestAmount")
            new = rows[-1].get("openInterestValue") or rows[-1].get("openInterestAmount")
            out["open_interest_change_24h"] = float(new) / float(old) - 1
        except Exception as e:
            log.warning("open interest unavailable: %s", str(e)[:150])
        return out

    @retry(attempts=4, base=2.0)
    def closed_hours(self, now):
        """Closed 1H candles, insisting the newest one is really there."""
        df = self.candles(config.TIMEFRAME, 300)
        this_hour = int(now // config.CANDLE_SECONDS) * config.CANDLE_SECONDS * 1000
        df = df[df["time"] < this_hour].reset_index(drop=True)
        if len(df) < 150 or df["time"].iloc[-1] != this_hour - config.CANDLE_SECONDS * 1000:
            raise DataError("the newest closed candle isn't available yet")
        return df

    def snapshot(self, now=None):
        now = now or time.time()
        hours = add_indicators(self.closed_hours(now))
        days = self.candles(config.TREND_TIMEFRAME, 250)
        days = days[days["time"] < int(now // 86400) * 86400 * 1000].reset_index(drop=True)
        if len(days) < 60:
            raise DataError("not enough daily candles")
        for n in (50, 200):
            days[f"ema{n}"] = EMAIndicator(days["close"], n).ema_indicator()
        book, h, d = self.book(), hours.iloc[-1], days.iloc[-1]
        price = (book["bid"] + book["ask"]) / 2
        needed = ("atr", "adx", "atr_ratio", "bb_rank", "vol_ratio", "rsi", "ema50")
        if not np.isfinite([float(h[k]) for k in needed]).all() or not np.isfinite(d["ema50"]):
            raise DataError("indicators could not be calculated")

        def r(x, n=2):
            return round(float(x), n) if x is not None and np.isfinite(x) else None

        return {
            "symbol": self.cfg.symbol, "time_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime(now)), "price": r(price),
            "trend_1d": {"last_close": r(d["close"]), "ema50": r(d["ema50"]), "ema200": r(d["ema200"]),
                         "price_vs_ema50": r(price / d["ema50"] - 1, 4),
                         "last_7_closes": [r(x, 0) for x in days["close"].tail(7)]},
            "structure_1h": {"atr": r(h["atr"]), "atr_pct": r(h["atr"] / price, 5),
                             "atr_vs_20_period_average": r(h["atr_ratio"]), "adx": r(h["adx"], 1), "rsi": r(h["rsi"], 1),
                             "ema20": r(h["ema20"]), "ema50": r(h["ema50"]), "higher_highs": bool(h["higher_highs"]),
                             "lower_lows": bool(h["lower_lows"]), "bollinger_width": r(h["bb_width"], 4),
                             "bollinger_width_percentile": r(h["bb_rank"]), "volume_vs_20_period_average": r(h["vol_ratio"])},
            "regime_by_rules": classify(price, d["ema50"], h),
            "lean_by_rules": lean(h["close"], h["ema20"], self.cfg.can_short),
            "order_book": {k: r(v, 6) for k, v in book.items()},
            "derivatives": {k: r(v, 6) for k, v in self.derivatives().items()},
            "last_24_candles_1h": [[time.strftime("%d %H:%M", time.gmtime(x.time / 1000)), r(x.open, 0), r(x.high, 0),
                                    r(x.low, 0), r(x.close, 0), r(x.volume, 1)] for x in hours.tail(24).itertuples()],
        }
