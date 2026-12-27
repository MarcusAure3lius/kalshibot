"""Public market data, fetched by the AI bot itself. No keys needed."""
import asyncio
import math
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
                              "shard": markets[0].get("exchange_index"),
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
    lines += ["", "Order flow and calendar:", await flow(session)]
    return spot, "\n".join(lines)


def parse_options(rows, spot, close, now):
    """The strikes and implied volatilities of the expiry nearest `close`, or None.

    Deribit options expire at 08:00 UTC. Ones with under two hours left are too noisy to use.
    """
    by = {}
    for r in rows:
        try:
            _, day, strike, _side = r["instrument_name"].split("-")
            expiry = datetime.strptime(day + " 08:00 +0000", "%d%b%y %H:%M %z").timestamp()
            strike, iv = float(strike), float(r["mark_iv"]) / 100
        except (KeyError, ValueError, TypeError):
            continue
        if expiry - now >= 7200 and iv > 0 and abs(strike / spot - 1) <= 0.15:
            by.setdefault(expiry, {})[strike] = iv
    usable = {e: s for e, s in by.items() if len(s) >= 3}
    if not usable:
        return None
    expiry = min(usable, key=lambda e: abs(e - close))
    return {"expiry": expiry, "smile": sorted([k, v] for k, v in usable[expiry].items())}


async def options(session, spot, close):
    data = await get(session, "https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
                     {"currency": "BTC", "kind": "option"}, retries=2)
    rows = (data or {}).get("result")
    return parse_options(rows, spot, close, time.time()) if rows else None


async def regime_candles(session, kind):
    """(candles, how many of them count as "now") for judging the market type."""
    if kind == "1h":
        return await candles(session, 300, 288), 36          # last 3 hours against the last day
    return await candles(session, 3600, 300), 48             # last 2 days against the last 12


async def book(session, ticker):
    """What can be bought right now: {"yes": [(price, size)], "no": [...]} or None."""
    data = await get(session, f"{kalshi_base()}/markets/{ticker}/orderbook", {"depth": "50"}, retries=2)
    ob = (data or {}).get("orderbook_fp")
    if ob is None:
        return None
    bids = {side: [(float(p), float(s)) for p, s in ob.get(side + "_dollars") or []] for side in ("yes", "no")}
    other = {"yes": "no", "no": "yes"}
    return {"bids": bids, "asks": {s: sorted((round(1 - p, 4), n) for p, n in bids[other[s]]) for s in other}}


async def minute_vol(session):
    """Typical one-minute move over the last half hour, as a fraction of price."""
    rows = await candles(session, 60, 31)
    if len(rows) < 20:
        return None
    moves = [math.log(rows[i][4] / rows[i - 1][4]) for i in range(1, len(rows))]
    return math.sqrt(sum(m * m for m in moves) / len(moves))


_cache = {}


async def calendar(session):
    """This week's scheduled US releases that tend to move markets (cached for an hour)."""
    if time.time() - _cache.get("t", 0) > 3600:
        data = await get(session, "https://nfs.faireconomy.media/ff_calendar_thisweek.json", retries=1)
        if isinstance(data, list):
            _cache.update(t=time.time(), rows=data)
    out = []
    for e in _cache.get("rows", []):
        try:
            hours = (ts(e["date"]) - time.time()) / 3600
        except (KeyError, ValueError):
            continue
        if e.get("country") == "USD" and e.get("impact") in ("High", "Medium") and -6 < hours < 30:
            when = f"in {hours:.1f}h" if hours >= 0 else f"{-hours:.1f}h ago"
            out.append(f"{e['title']} ({e['impact']}, {when}; forecast {e.get('forecast') or '-'}, "
                       f"previous {e.get('previous') or '-'})")
    return out


async def flow(session):
    """Order flow right now: resting size, who is hitting whom, forced liquidations, open interest."""
    depth, trades, liq, oi, events_ = await asyncio.gather(
        get(session, "https://api.exchange.coinbase.com/products/BTC-USD/book", {"level": "2"}),
        get(session, "https://api.exchange.coinbase.com/products/BTC-USD/trades", {"limit": "1000"}),
        get(session, "https://www.okx.com/api/v5/public/liquidation-orders",
            {"instType": "SWAP", "uly": "BTC-USDT", "state": "filled"}),
        get(session, "https://www.okx.com/api/v5/public/open-interest",
            {"instType": "SWAP", "instId": "BTC-USDT-SWAP"}),
        calendar(session))
    lines = []
    try:
        mid = (float(depth["bids"][0][0]) + float(depth["asks"][0][0])) / 2
        near = {s: sum(float(r[1]) for r in depth[s] if abs(float(r[0]) / mid - 1) <= 0.001) for s in ("bids", "asks")}
        lines.append(f"Coinbase order book within 0.1% of price: {near['bids']:.1f} BTC bid, {near['asks']:.1f} BTC offered")
    except (TypeError, KeyError, IndexError, ValueError, ZeroDivisionError):
        pass
    try:                                        # Coinbase labels the resting side: "sell" = a buyer hit it
        bought = sum(float(t["size"]) for t in trades if t["side"] == "sell")
        total = sum(float(t["size"]) for t in trades)
        minutes = (ts(trades[0]["time"]) - ts(trades[-1]["time"])) / 60
        lines.append(f"Last {minutes:.0f} min of Coinbase trades: {bought / total:.0%} of volume was aggressive buying")
    except (TypeError, KeyError, IndexError, ValueError, ZeroDivisionError):
        pass
    try:
        since = (time.time() - 3600) * 1000
        sums = {"long": 0.0, "short": 0.0}
        for group in liq["data"]:
            for d in group["details"]:
                if float(d["ts"]) >= since and d.get("posSide") in sums:
                    sums[d["posSide"]] += float(d["sz"]) * 0.01          # one contract is 0.01 BTC
        lines.append(f"OKX liquidations, last hour (recent sample): longs {sums['long']:.1f} BTC, shorts {sums['short']:.1f} BTC")
    except (TypeError, KeyError, ValueError):
        pass
    try:
        now = float(oi["data"][0]["oiCcy"])
        before = _cache.get("oi")
        change = f", {now / before[1] - 1:+.2%} in {(time.time() - before[0]) / 60:.0f} min" if before else ""
        _cache["oi"] = (time.time(), now)
        lines.append(f"OKX open interest: {now:,.0f} BTC{change}")
    except (TypeError, KeyError, IndexError, ValueError):
        pass
    lines.append("Scheduled US releases: " + ("; ".join(events_) if events_ else "none listed in the next 30 hours"))
    return "\n".join(lines)
