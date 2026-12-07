"""Strategy logic. Pure functions: they look at fair value + books and return intents.

TAKER (pays the 0.07 * p * (1-p) fee):
  lag   - BTC moved, Kalshi's book hasn't: take asks that are cheap vs the model
  late  - final minute: most of the 60s average is already known, so the book lags the truth
MAKER (no fee on this series):
  quote - rest bids on BOTH Up and Down below fair value, skewed by inventory, so matched
          Up+Down pairs cost < $1 and pay $1 whichever way BTC goes (gabagool22-style)

There's no Up+Down arbitrage on Kalshi: it runs one book, so Up ask + Down ask is always
above $1.
"""
import math
from dataclasses import dataclass

import config


@dataclass
class TakerOrder:
    strategy: str
    side: str
    shares: float
    limit: float
    avg_price: float
    edge: float
    reason: str


@dataclass
class Quote:
    side: str
    price: float
    shares: float


def kelly_usd(p_win, cost, bankroll):
    """Fractional Kelly for a $1 binary: f* = (p - c) / (1 - c), never above the per-trade cap."""
    if cost >= 1 or p_win <= cost:
        return 0.0
    f = (p_win - cost) / (1 - cost)
    return min(config.KELLY_FRACTION * f * bankroll, config.RISK_PER_TRADE_PCT * bankroll)


def walk_asks(levels, p_win, fees, min_edge, max_usd):
    """Take ask levels cheapest-first while each still has edge. Whole contracts only."""
    shares = cost = 0.0
    worst = None
    for price, size in levels:
        if p_win - price - fees.per_share(price) < min_edge:
            break
        unit = price + fees.per_share(price)
        take = math.floor(min(size, (max_usd - cost) / unit))
        if take <= 0:
            break
        shares += take
        cost += take * unit
        worst = price
    return shares, cost, worst


def in_band(price):
    """Only buy sides priced between BUY_MIN_PRICE and BUY_MAX_PRICE."""
    return config.BUY_MIN_PRICE - 1e-9 <= price <= config.BUY_MAX_PRICE + 1e-9


def _taker(name, side, p_win, book, mkt, bankroll, min_edge, reason):
    if not book.asks or not in_band(book.best_ask):
        return None
    best = book.best_ask
    budget = kelly_usd(p_win, best + mkt.fees.per_share(best), bankroll)
    levels = [(p, q) for p, q in book.ask_levels() if in_band(p)]
    shares, cost, worst = walk_asks(levels, p_win, mkt.fees, min_edge, budget)
    if worst is None or shares < mkt.min_size:
        return None
    avg = cost / shares
    return TakerOrder(name, side, shares, worst, avg, p_win - avg, reason)


def lag(p_up, books, mkt, elapsed, bankroll):
    if not (max(config.LAG_ENTRY_START, config.NO_TRADE_FIRST_S) <= elapsed <= config.LAG_ENTRY_END):
        return []
    out = []
    for side, p in (("up", p_up), ("down", 1 - p_up)):
        o = _taker("lag", side, p, books[side], mkt, bankroll, config.LAG_MIN_EDGE,
                   f"model {p:.3f} vs ask {books[side].best_ask}")
        if o:
            out.append(o)
    return out


def late(p_up, books, mkt, seconds_left, bankroll):
    if seconds_left > config.LATE_WINDOW or seconds_left < 2:
        return []
    out = []
    for side, p in (("up", p_up), ("down", 1 - p_up)):
        b = books[side]
        if b.best_ask is None or b.best_ask > config.LATE_MAX_PRICE:
            continue
        o = _taker("late", side, p, b, mkt, bankroll, config.LATE_MIN_EDGE,
                   f"{seconds_left:.0f}s left, model {p:.3f}")
        if o:
            out.append(o)
    return out


def maker_quotes(p_up, books, mkt, inv_up, inv_down, seconds_left, elapsed, max_usd=None):
    if elapsed < max(config.MAKER_START, config.NO_TRADE_FIRST_S) or seconds_left < config.MAKER_STOP:
        return []
    imbalance = (inv_up - inv_down) / max(config.MAKER_MAX_INV, 1)
    skew = config.MAKER_SKEW * max(-1.0, min(1.0, imbalance))
    quotes = []
    for side, fair, sk in (("up", p_up, -skew), ("down", 1 - p_up, +skew)):
        net = (inv_up - inv_down) if side == "up" else (inv_down - inv_up)
        if net >= config.MAKER_MAX_INV:
            continue
        px = mkt.floor_price(fair - config.MAKER_EDGE + sk)
        ask = books[side].best_ask
        if ask is not None and px >= ask:
            px = mkt.floor_price(ask - mkt.tick_at(ask))        # never cross: stay maker
        if px < 0.01 or px > 0.99 or not in_band(px):
            continue
        size = 1 if config.ONE_CONTRACT_ONLY else config.MAKER_SIZE
        if max_usd is not None:                                  # per-trade % cap
            size = min(size, math.floor(max_usd / px))
        if size < mkt.min_size:
            continue
        quotes.append(Quote(side, px, size))
    if len(quotes) == 2 and quotes[0].price + quotes[1].price >= 1:
        return []
    return quotes


# ======================================================================================
# Rule-based setups. Each one is a checklist: every box ticked, or no trade.
# They return candidates with shares=0; the engine sizes them (sizing mode + risk caps)
# and the discipline gate decides whether they're allowed at all.
# ======================================================================================
def phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def momentum(p_model, books, mkt, elapsed, trend_z=None):
    """Mid-window momentum. All must be true:
      - inside the minute window (MOM_START_MIN to MOM_END_MIN)
      - BTC clearly on one side of the target (model >= phi(MOM_Z))
      - that side's price in the buy range, and worth it after the fee (MOM_MIN_EDGE)
      - BTC's last TREND_LOOKBACK_S seconds not moving against it, and not a spike to chase
    The engine also requires the signal to hold for MOM_CONFIRM_S seconds."""
    if p_model is None or not (config.MOM_START_MIN * 60 <= elapsed <= config.MOM_END_MIN * 60):
        return []
    need = phi(config.MOM_Z)
    for side, p in (("up", p_model), ("down", 1 - p_model)):
        ask = books[side].best_ask
        if p < need or ask is None or not (config.MOM_MIN_PRICE <= ask <= config.MOM_MAX_PRICE):
            continue
        if p - ask - mkt.fees.per_share(ask) < config.MOM_MIN_EDGE:
            continue
        if trend_z is not None:
            tz = trend_z if side == "up" else -trend_z
            if tz < -config.MOM_MAX_AGAINST_Z or tz > config.MOM_SPIKE_Z:
                continue
        limit = min(config.MOM_MAX_PRICE, round(ask + config.MAX_SLIPPAGE, 4))
        return [TakerOrder("momentum", side, 0, limit, ask, p - ask,
                           f"model {p:.0%} for {side}, ask {ask * 100:.0f}¢, minute {elapsed / 60:.1f}")]
    return []


def late_favorite(p_model, books, mkt, seconds_left, trend_z=None):
    """Final minutes: the market favorite, priced LATEFAV_MIN-MAX, with the model agreeing
    strongly (z >= LATEFAV_Z). Held to settlement unless exits are enabled for it."""
    if p_model is None or not (config.LATEFAV_END_S <= seconds_left <= config.LATEFAV_START_S):
        return []
    need = phi(config.LATEFAV_Z)
    for side, p in (("up", p_model), ("down", 1 - p_model)):
        ask = books[side].best_ask
        if ask is not None and config.LATEFAV_MIN_PRICE <= ask <= config.LATEFAV_MAX_PRICE and p >= need:
            if trend_z is not None and (trend_z if side == "up" else -trend_z) < -config.LATEFAV_MAX_AGAINST_Z:
                continue                                  # lead shrinking fast: stand aside
            limit = min(config.LATEFAV_MAX_PRICE, round(ask + config.MAX_SLIPPAGE, 4))
            return [TakerOrder("latefav", side, 0, limit, ask, p - ask,
                               f"favorite {side} at {ask * 100:.0f}¢, model {p:.0%}, {seconds_left:.0f}s left")]
    return []


def mid_favorite(books, mkt, seconds_left):
    """Late in the window, the side priced MIDFAV_MIN-MAX. Price and time are the only conditions.
    The engine also requires the price to stay in range for MIDFAV_CONFIRM_S seconds."""
    if not (config.MIDFAV_END_S <= seconds_left <= config.MIDFAV_START_S):
        return []
    for side in ("up", "down"):
        ask = books[side].best_ask
        if ask is not None and config.MIDFAV_MIN_PRICE - 1e-9 <= ask <= config.MIDFAV_MAX_PRICE + 1e-9:
            limit = min(config.MIDFAV_MAX_PRICE, round(ask + config.MAX_SLIPPAGE, 4))
            return [TakerOrder("midfav", side, 0, limit, ask, 0.0,
                               f"{side} at {ask * 100:.0f}¢, {seconds_left:.0f}s left")]
    return []


def early_scalper(books, mkt, seconds_left):
    """Early in the window: a side that has fallen to ES_MAX_PRICE (but not below ES_MIN_PRICE) while at least
    ES_MIN_LEFT_S seconds remain. The engine sells it again once it is up ES_TAKE_PROFIT."""
    if seconds_left < config.ES_MIN_LEFT_S or seconds_left > mkt.close - mkt.open:
        return []
    for side in ("up", "down"):
        ask = books[side].best_ask
        if ask is not None and config.ES_MIN_PRICE - 1e-9 <= ask <= config.ES_MAX_PRICE + 1e-9:
            limit = min(config.ES_MAX_PRICE, round(ask + config.MAX_SLIPPAGE, 4))
            return [TakerOrder("scalper", side, 0, limit, ask, 0.0,
                               f"{side} fell to {ask * 100:.0f}¢, {seconds_left / 60:.0f} min left")]
    return []


def size_usd(p_win, price, fees, bankroll, per_trade_usd, sigma):
    """Dollars to put on one trade, before the window/day caps.
    fixed: always the per-trade cap. vol: shrink when BTC is wilder than VOL_TARGET_BP.
    kelly: fractional Kelly on the estimated edge, never above the per-trade cap."""
    mode = config.SIZING_MODE
    if mode == "kelly":
        return kelly_usd(p_win, price + fees.per_share(price), bankroll)
    if mode == "vol" and sigma:
        return per_trade_usd * min(1.0, config.VOL_TARGET_BP / max(sigma * 1e4, 1e-6))
    return per_trade_usd
