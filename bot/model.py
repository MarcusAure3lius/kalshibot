"""Fair value for TWAP-settled Up/Down markets.

Markets resolve Up if the Chainlink TWAP over the last L seconds of the window is >= the
strike (price at the window start). Most retail bots model the END PRICE. The real target
is an AVERAGE, which does two things:
  1. Before the averaging period starts, the average is less noisy than the end price:
         var = sigma^2 * ((s - L) + L/3)          where s = seconds left
  2. Inside the averaging period, part of the answer is already locked in:
         mean = ((L - s) * observed_avg + s * now) / L
         var  = sigma^2 * s^3 / (3 * L^2)         -> collapses fast near the close
This lock-in is where the late-window edge comes from.
All prices are in log space relative to the strike.
"""
import math
import time
from collections import deque


def norm_cdf(x):
    return 0.5 * (1 + math.erf(x / math.sqrt(2)))


def prob_up(x_now, seconds_left, sigma_per_s, L, observed_avg=None):
    """x_now = ln(price/strike). observed_avg = mean of x over [T-L, now] (if inside it)."""
    s = max(seconds_left, 0.0)
    if s >= L:
        mean = x_now
        var = sigma_per_s ** 2 * ((s - L) + L / 3)
    else:
        if observed_avg is None:        # missed some samples: assume flat so far
            observed_avg = x_now
        mean = ((L - s) * observed_avg + s * x_now) / L
        var = sigma_per_s ** 2 * s ** 3 / (3 * L ** 2)
    if var <= 1e-18:
        return 1.0 if mean >= 0 else 0.0
    p = norm_cdf(mean / math.sqrt(var))
    return min(max(p, 0.002), 0.998)


class PriceSampler:
    """1-second samples of the reference price, with TWAP and realized vol."""

    def __init__(self, keep_s=1800, halflife_s=900):
        self.samples = deque()          # (unix_second, price)
        self.keep_s = keep_s
        self.alpha = 1 - 0.5 ** (1 / halflife_s)
        self.var_ps = None              # EWMA variance of 1s log returns

    def seed_vol(self, sigma_per_s):
        self.var_ps = sigma_per_s ** 2

    def add(self, price, now=None):
        sec = int(now if now is not None else time.time())
        if self.samples and self.samples[-1][0] == sec:
            self.samples[-1] = (sec, price)
            return
        if self.samples:
            last_sec, last_p = self.samples[-1]
            gap = sec - last_sec
            if gap > 0:
                r2 = math.log(price / last_p) ** 2 / gap
                self.var_ps = r2 if self.var_ps is None else (1 - self.alpha) * self.var_ps + self.alpha * r2
            for fill in range(last_sec + 1, sec):      # carry price forward over gaps
                self.samples.append((fill, last_p))
        self.samples.append((sec, price))
        while self.samples and self.samples[0][0] < sec - self.keep_s:
            self.samples.popleft()

    def sigma(self):
        return math.sqrt(self.var_ps) if self.var_ps else None

    def sigma_minutes(self, now, window_s=1800, step_s=60, min_moves=10):
        """Per-second volatility from BTC's step_s-second moves over the last window_s seconds.
        Ignores second-to-second noise, so it reads lower than sigma(). None until there's enough data."""
        pts = {t: p for t, p in self.samples if now - window_s <= t <= now}
        if not pts:
            return None
        end = max(pts)
        r2 = []
        t = end
        while t - step_s in pts:
            r2.append(math.log(pts[t] / pts[t - step_s]) ** 2)
            t -= step_s
        if len(r2) < min_moves:
            return None
        return math.sqrt(sum(r2) / len(r2) / step_s)

    def twap(self, start, end, min_coverage=0.8):
        pts = [p for t, p in self.samples if start <= t < end]
        if len(pts) < (end - start) * min_coverage:
            return None
        return sum(pts) / len(pts)

    def price_at(self, ts, tolerance=3):
        best = None
        for t, p in self.samples:
            if abs(t - ts) <= tolerance and (best is None or abs(t - ts) < abs(best[0] - ts)):
                best = (t, p)
        return best[1] if best else None

    def mean_log_ratio(self, start, end, strike):
        pts = [math.log(p / strike) for t, p in self.samples if start <= t < end]
        return sum(pts) / len(pts) if pts else None
