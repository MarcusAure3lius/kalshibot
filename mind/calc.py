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
