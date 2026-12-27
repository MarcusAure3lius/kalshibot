"""Public market data, fetched by the AI bot itself. No keys needed."""
import asyncio
import os
import time
from datetime import datetime

import aiohttp

KALSHI = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = "KXBTCD"


async def get(session, url, params=None, retries=3):
    for attempt in range(retries):
        try:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=15),
                                   headers={"User-Agent": "mind-bot"}) as r:
                if r.status == 200:
                    return await r.json(content_type=None)
                if r.status not in (429, 500, 502, 503):
                    return None
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            pass
        await asyncio.sleep(1.5 * (attempt + 1))
    return None


def ts(iso):
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def money(m, key):
    try:
        return float(m.get(key + "_dollars") or 0)
    except (TypeError, ValueError):
        return 0.0


def kalshi_base():
    return os.environ.get("MIND_KALSHI_BASE") or KALSHI


async def events(session):
    """Open BTC ladder events: {"1h": [...], "1d": [...]}, soonest first."""
    data = await get(session, kalshi_base() + "/markets",
                     {"series_ticker": SERIES, "status": "open", "limit": "1000"})
    out = {"1h": [], "1d": []}
    if not data:
        return out
    by = {}
    for m in data.get("markets", []):
        by.setdefault(m["event_ticker"], []).append(m)
    for ev, markets in by.items():
        close, opened = ts(markets[0]["close_time"]), ts(markets[0]["open_time"])
        hours = (close - opened) / 3600
        kind = "1h" if hours <= 1.5 else "1d" if 20 <= hours <= 30 else None
        if kind and close > time.time():
            strikes = [{"ticker": m["ticker"], "strike": float(m["floor_strike"]),
                        "yes_bid": money(m, "yes_bid"), "yes_ask": money(m, "yes_ask"),
                        "no_bid": money(m, "no_bid"), "no_ask": money(m, "no_ask")}
                       for m in markets if m.get("floor_strike") is not None]
            out[kind].append({"event": ev, "kind": kind, "close": close,
                              "strikes": sorted(strikes, key=lambda s: s["strike"])})
    for k in out:
        out[k].sort(key=lambda e: e["close"])
    return out


async def market(session, ticker):
    data = await get(session, f"{kalshi_base()}/markets/{ticker}")
    return (data or {}).get("market")


async def candles(session, seconds, count):
    """Oldest first: [time, low, high, open, close, volume] from Coinbase."""
    rows = await get(session, "https://api.exchange.coinbase.com/products/BTC-USD/candles",
                     {"granularity": str(seconds)})
    return sorted(rows)[-count:] if isinstance(rows, list) else []


async def price(session):
    d = await get(session, "https://api.exchange.coinbase.com/products/BTC-USD/ticker")
    try:
        return float(d["price"])
    except (TypeError, KeyError, ValueError):
        return None


async def snapshot(session, kind):
    """The numbers the model is shown, as plain text, plus the current price."""
    spot, short, long, funding, vol, fear = await asyncio.gather(
        price(session),
        candles(session, 300 if kind == "1h" else 3600, 36 if kind == "1h" else 48),
        candles(session, 3600 if kind == "1h" else 86400, 48 if kind == "1h" else 45),
        get(session, "https://www.okx.com/api/v5/public/funding-rate", {"instId": "BTC-USDT-SWAP"}),
        get(session, "https://www.deribit.com/api/v2/public/get_volatility_index_data",
            {"currency": "BTC", "resolution": "3600", "start_timestamp": str(int((time.time() - 86400) * 1000)),
             "end_timestamp": str(int(time.time() * 1000))}),
        get(session, "https://api.alternative.me/fng/", {"limit": "3"}))
    if not spot or len(short) < 10 or len(long) < 10:
        return None, None

    def table(rows):
        return "\n".join(f"{time.strftime('%m-%d %H:%M', time.gmtime(r[0]))} o={r[3]:.0f} h={r[2]:.0f} "
                         f"l={r[1]:.0f} c={r[4]:.0f} v={r[5]:.0f}" for r in rows)

    lines = [f"BTC-USD now: {spot:.2f}", f"Time now (UTC): {time.strftime('%Y-%m-%d %H:%M', time.gmtime())}",
             "", "Recent short candles (UTC):", table(short), "", "Longer candles (UTC):", table(long), ""]
    try:
        lines.append(f"Perpetual funding rate (OKX): {float(funding['data'][0]['fundingRate']) * 100:.4f}%")
    except (TypeError, KeyError, IndexError, ValueError):
        pass
    try:
        lines.append(f"Deribit implied volatility index, annualised: {vol['result']['data'][-1][4]:.1f}%")
    except (TypeError, KeyError, IndexError):
        pass
    try:
        lines.append("Fear & Greed, newest first: " + ", ".join(
            f"{d['value']} ({d['value_classification']})" for d in fear["data"]))
    except (TypeError, KeyError):
        pass
    return spot, "\n".join(lines)
