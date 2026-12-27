"""The arithmetic: forecasts into strike probabilities, scoring, calibration, sizing."""
import math
from statistics import NormalDist, median

N = NormalDist()
LEVELS = [0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95]
KEYS = ["p05", "p10", "p25", "p50", "p75", "p90", "p95"]


def clamp(x, lo, hi):
    return max(lo, min(hi, x))


def combine(forecasts):
    """Median of each percentile across independent forecasts, forced into increasing order."""
    q = [median(sorted(float(f[k]) for k in KEYS)[i] for f in forecasts) for i in range(len(KEYS))]
    for i in range(1, len(q)):
        q[i] = max(q[i], q[i - 1] + 0.01)
    return q


def prob_above(quantiles, strike):
    """P(settlement price > strike): straight lines in z-score between percentiles, tails extended."""
    z = [N.inv_cdf(p) for p in LEVELS]
    i = 0
    while i < len(quantiles) - 2 and strike > quantiles[i + 1]:
        i += 1
    x0, x1 = quantiles[i], quantiles[i + 1]
    if strike < quantiles[0] or strike > quantiles[-1]:       # tail: use the whole spread's slope
        x0, x1, z0, z1 = quantiles[0], quantiles[-1], z[0], z[-1]
        edge, ze = (quantiles[0], z[0]) if strike < quantiles[0] else (quantiles[-1], z[-1])
        zk = ze + (strike - edge) * (z1 - z0) / (x1 - x0)
    else:
        zk = z[i] + (strike - x0) * (z[i + 1] - z[i]) / (x1 - x0)
    return clamp(1 - N.cdf(zk), 0.02, 0.98)


def fee(price, count=1):
    return math.ceil(7 * count * price * (1 - price) - 1e-9) / 100.0


def logit(p):
    p = clamp(p, 0.01, 0.99)
    return math.log(p / (1 - p))


def sigmoid(x):
    return 1 / (1 + math.exp(-clamp(x, -30, 30)))


def fit_platt(pairs, steps=2000, rate=0.05, pull=0.05):
    """(a, b) so that sigmoid(a*logit(p)+b) matches outcomes; pulled toward (1, 0)."""
    a, b = 1.0, 0.0
    for _ in range(steps):
        ga = pull * (a - 1)
        gb = pull * b
        for p, y in pairs:
            err = sigmoid(a * logit(p) + b) - y
            ga += err * logit(p) / len(pairs)
            gb += err / len(pairs)
        a, b = a - rate * ga, b - rate * gb
    return max(a, 0.2), b          # may soften the model's view, never turn it upside down


def brier(pairs):
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs) if pairs else None


def learn(history, need=30, start_trust=0.5):
    """From settled forecasts, decide how to correct the model and how much to believe it.

    history: [{"event", "model", "market", "y"}]. Until `need` different events have settled,
    nothing is corrected and the model and the market count equally.
    """
    events = len({h["event"] for h in history})
    out = {"events": events, "a": 1.0, "b": 0.0, "trust": start_trust, "need": need,
           "brier_model": brier([(h["model"], h["y"]) for h in history]),
           "brier_market": brier([(h["market"], h["y"]) for h in history])}
    if events < need:
        return out
    a, b = fit_platt([(h["model"], h["y"]) for h in history[-600:]])
    best = min((w / 20 for w in range(21)),
               key=lambda w: brier([(w * sigmoid(a * logit(h["model"]) + b) + (1 - w) * h["market"], h["y"])
                                    for h in history[-600:]]))
    weight = min(1.0, (events - need) / (3 * need) + 0.3)          # move gradually
    out.update(a=a, b=b, trust=clamp(start_trust + weight * (best - start_trust), 0.0, 0.8))
    return out


_learned = {}


def learn_cached(history):
    """learn() is slow enough to matter every few seconds; redo it only when history changes."""
    key = (len(history), str(history[-1]) if history else "")
    if _learned.get("key") != key:
        _learned.update(key=key, value=learn(history))
    return _learned["value"]


def calibrate(p, learned):
    return sigmoid(learned["a"] * logit(p) + learned["b"])


def stake(balance, p, price, kelly_part, max_pct):
    """Contracts to buy: a fraction of Kelly, never more than max_pct of the balance."""
    cost = price + fee(price)
    if p <= cost or cost >= 1:
        return 0
    f = (p - cost) / (1 - cost)
    dollars = balance * min(max_pct, f * kelly_part)
    return int(dollars // cost)


def fair_quantiles(f, spot, now, vol_now=None):
    """The last full forecast, moved to the current price and narrowed for the time already gone.

    f: {"q", "spot", "t", "close", "vol"}. A jumpier market than at forecast time widens it again.
    """
    left = clamp((f["close"] - now) / max(1.0, f["close"] - f["t"]), 0.02, 1.0)
    q = f["q"]
    wider = clamp(vol_now / f["vol"], 1.0, 3.0) if vol_now and f.get("vol") else 1.0
    middle = spot + (q[3] - f["spot"]) * left
    return [middle + (x - q[3]) * math.sqrt(left) * wider for x in q]


def walk(levels, count, limit):
    """Buy from (price, size) levels, cheapest first, never above limit. (filled, average price)."""
    filled, cost = 0, 0.0
    for price, size in sorted(levels):
        if price > limit + 1e-9 or filled >= count:
            break
        take = min(count - filled, int(size))
        filled, cost = filled + take, cost + take * price
    return filled, (cost / filled if filled else 0.0)


def record(settled, score):
    """How the trading has actually gone, and a plain verdict."""
    total, peak, drop, curve = 0.0, 0.0, 0.0, []
    for t in settled:
        total += t["pnl"]
        peak = max(peak, total)
        drop = max(drop, peak - total)
        curve.append(round(total, 2))
    n = len(settled)
    if score["events"] < score["need"]:
        verdict = f"Too early to judge: {score['events']} of {score['need']} markets scored."
    elif score["brier_model"] >= score["brier_market"]:
        verdict = "Not proven: Kalshi's prices have been more accurate than the bot's forecasts."
    elif n < 30:
        verdict = f"Forecasts beat Kalshi so far, but {n} trades is too few to trust."
    elif total <= 0:
        verdict = "Forecasts beat Kalshi, but the trades have not made money."
    else:
        verdict = f"Ahead of Kalshi and profitable over {n} trades. That can still be luck."
    return {"trades": n, "wins": sum(t["pnl"] > 0 for t in settled), "pnl": total, "worst_drop": drop,
            "curve": curve[-200:], "verdict": verdict}


# ---- options prices ----
def smile_iv(smile, strike):
    """Implied volatility at a strike: straight lines between listed strikes, flat beyond the ends."""
    if strike <= smile[0][0]:
        return smile[0][1]
    for (k0, v0), (k1, v1) in zip(smile, smile[1:]):
        if strike <= k1:
            return v0 + (v1 - v0) * (strike - k0) / (k1 - k0)
    return smile[-1][1]


def option_prob(smile, spot, strike, seconds):
    """The options market's P(price > strike) after `seconds`. smile: [[strike, iv as a fraction]].

    This is the price of a digital option, including the slope of the smile.
    """
    if not smile or len(smile) < 3 or not spot or strike <= 0:
        return None
    t = max(seconds, 60) / (365 * 86400)
    iv = smile_iv(smile, strike)
    spread = iv * math.sqrt(t)
    if spread <= 0:
        return None
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t) / spread
    step = spot * 0.005
    slope = (smile_iv(smile, strike + step) - smile_iv(smile, strike - step)) / (2 * step)
    return clamp(N.cdf(d1 - spread) - spot * N.pdf(d1) * math.sqrt(t) * slope, 0.02, 0.98)


# ---- market type ----
def regime(rows, recent):
    """What kind of market this is: "jumpy", "trending up", "trending down", "quiet" or "choppy".

    rows: candles oldest first [time, low, high, open, close, volume]; `recent` of them are "now",
    all of them are "usual".
    """
    closes = [r[4] for r in rows]
    if len(closes) < recent * 2:
        return None
    moves = [math.log(b / a) for a, b in zip(closes, closes[1:])]

    def size(m):
        return math.sqrt(sum(x * x for x in m) / len(m))

    usual = size(moves)
    ratio = size(moves[-recent:]) / usual if usual else 1.0
    path = sum(abs(x) for x in moves[-recent:])
    net = sum(moves[-recent:])
    if ratio >= 1.6:
        return "jumpy"
    if path and abs(net) / path >= 0.35:
        return "trending up" if net > 0 else "trending down"
    return "quiet" if ratio <= 0.6 else "choppy"


# ---- the trader ----
def mix(model, mid, learned):
    """Lean on Kalshi's price only once there is a record showing how much it should be trusted."""
    if learned["events"] < learned["need"]:
        return model
    return learned["trust"] * model + (1 - learned["trust"]) * mid


def setups(settled):
    """How each kind of trade has done, as text for the trader."""
    by = {}
    for t in settled:
        if t.get("setup"):
            n, wins, pnl = by.get(t["setup"], (0, 0, 0.0))
            by[t["setup"]] = (n + 1, wins + (t["pnl"] > 0), pnl + t["pnl"])
    return "\n".join(f"{k}: {n} trades, {w} winners, {pnl:+.2f} dollars"
                     for k, (n, w, pnl) in sorted(by.items())) or "no trades yet"


def crossed(direction, level, spot):
    return bool(spot and level > 0 and ((direction == "btc_above" and spot >= level)
                                        or (direction == "btc_below" and spot <= level)))
