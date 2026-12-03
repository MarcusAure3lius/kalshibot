"""Technical analysis on BTC, computed from the bot's own 1-second price samples.

Nothing is downloaded: the bot already streams Coinbase, Kraken and Bitstamp, and every
TA site or indicator feed is calculated from those same prices, only later.

Two readings, used as an "overextended" filter (skip buying right after a big run, expecting
some of it to come back):
  run_z  how far BTC moved over the last TA_LOOKBACK_MIN minutes, in standard deviations of a
         normal move over that time. +3 = an unusually big pump, -3 = an unusually big drop.
  rsi    14-period RSI on 1-minute closes. Above 70 is the classic "overbought" reading,
         below 30 "oversold".
"""
import math

import config


def minute_closes(sampler, now, n=15):
    """The last n+1 one-minute closes (oldest first), or None if there isn't enough history."""
    by_sec = dict(sampler.samples)
    if not by_sec:
        return None
    end = int(now)
    out = []
    for k in range(n, -1, -1):
        t = end - 60 * k
        p = by_sec.get(t)
        if p is None:                          # a gap: take the nearest sample within 30s
            near = [by_sec[s] for s in range(t - 30, t + 31) if s in by_sec]
            if not near:
                return None
            p = near[len(near) // 2]
        out.append(p)
    return out


def rsi(closes):
    """Cutler's RSI (simple averages) over the given closes."""
    if not closes or len(closes) < 3:
        return None
    gains = losses = 0.0
    for a, b in zip(closes, closes[1:]):
        d = b - a
        if d > 0:
            gains += d
        else:
            losses -= d
    if gains + losses == 0:
        return 50.0
    return 100.0 * gains / (gains + losses)


def snapshot(sampler, now, raw, sigma):
    """{'run_z': ..., 'rsi': ...}; either can be None while history builds up."""
    snap = {"run_z": None, "rsi": None}
    look = int(config.TA_LOOKBACK_MIN * 60)
    past = sampler.price_at(now - look, tolerance=5) if look > 0 else None
    if past and raw and sigma:
        snap["run_z"] = math.log(raw / past) / (sigma * math.sqrt(look))
    snap["rsi"] = rsi(minute_closes(sampler, now, 14))
    return snap


def overextended(side, snap):
    """Reason to skip buying `side`, or None. A big run toward that side means it's stretched."""
    if not config.TA_ENABLE or not snap:
        return None
    z, r = snap.get("run_z"), snap.get("rsi")
    if z is not None and config.TA_MAX_RUN_Z > 0:
        toward = z if side == "up" else -z
        if toward > config.TA_MAX_RUN_Z:
            return f"BTC already ran {toward:.1f}σ {'up' if side == 'up' else 'down'} in {config.TA_LOOKBACK_MIN} min"
    if r is not None and config.TA_RSI_LIMIT > 50:
        if side == "up" and r > config.TA_RSI_LIMIT:
            return f"RSI {r:.0f}, overbought"
        if side == "down" and r < 100 - config.TA_RSI_LIMIT:
            return f"RSI {r:.0f}, oversold"
    return None


def label(snap):
    if not snap:
        return "–"
    parts = []
    if snap.get("rsi") is not None:
        parts.append(f"RSI {snap['rsi']:.0f}")
    if snap.get("run_z") is not None:
        parts.append(f"run {snap['run_z']:+.1f}σ")
    return ", ".join(parts) or "building history"
