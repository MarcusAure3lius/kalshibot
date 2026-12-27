"""Deterministic risk rules. No AI in here, and nothing the AI says can get past them."""
import math
from dataclasses import dataclass, field

import config


@dataclass
class Plan:
    approved: bool
    reasons: list = field(default_factory=list)      # why it was blocked
    side: str = ""                                   # "long" or "short"
    entry: float = 0.0
    stop: float = 0.0
    target: float = 0.0
    amount: float = 0.0                              # BTC
    risk: float = 0.0                                # dollars lost if stopped, fees included
    reward_to_fees: float = 0.0


def round_trip(cfg):
    """Fees for a patient entry and an exit at market."""
    return cfg.maker_fee + cfg.taker_fee


def fee_hurdle(cfg):
    """How far away the target must be, as a fraction of price."""
    return cfg.min_reward_to_fees * round_trip(cfg)


def size(equity, entry, stop_distance, cfg):
    """BTC to trade so that being stopped out costs at most the risk limit, fees included."""
    per_btc = stop_distance + entry * round_trip(cfg)
    if per_btc <= 0 or entry <= 0 or equity <= 0:
        return 0.0
    return min(equity * cfg.risk_per_trade / per_btc, equity * cfg.max_notional / entry, cfg.max_dollars / entry)


def evaluate(decision, price, atr, spread, equity, cfg, *, position_open=False, halted=False, min_amount=0.0):
    """Turn an AI decision into an approved order plan, or say every reason it is blocked."""
    action = decision.get("action")
    if action not in ("BUY", "SELL"):
        return Plan(False, ["The AI chose to wait."])
    why = []
    if halted:
        why.append("Kill switch: the daily drawdown limit was reached.")
    if position_open:
        why.append("A BTC position is already open.")
    if not 0 <= spread <= cfg.max_spread:
        why.append(f"Spread {spread:.3%} is over the {cfg.max_spread:.3%} limit.")
    if decision["confidence_score"] < cfg.min_confidence:
        why.append(f"Confidence {decision['confidence_score']:.2f} is under {cfg.min_confidence:.2f}.")
    side = "long" if action == "BUY" else "short"
    if side == "short" and not cfg.can_short:
        why.append("SELL needs a market that allows shorting; spot does not.")
    if not (price > 0 and atr > 0):
        return Plan(False, why + ["Price or ATR is missing."], side)
    distance = atr * decision["suggested_stop_atr_multiplier"]
    reward = distance * decision["suggested_target_rr_ratio"]
    sign = 1 if side == "long" else -1
    ratio = reward / (price * round_trip(cfg)) if round_trip(cfg) else float("inf")
    if ratio < cfg.min_reward_to_fees:
        why.append(f"Target is {reward / price:.2%} away, {ratio:.1f}x round-trip fees; "
                   f"it needs {cfg.min_reward_to_fees:g}x ({fee_hurdle(cfg):.2%}).")
    if distance >= price or price + sign * reward <= 0:
        why.append("The stop or target is not a possible price.")
    amount = size(equity, price, distance, cfg)
    if amount <= 0 or amount < min_amount:
        why.append("The account is too small for this trade at the risk limit.")
    return Plan(not why, why, side, price, price - sign * distance, price + sign * reward, amount,
                amount * (distance + price * round_trip(cfg)), ratio)


@dataclass
class KalshiPlan:
    """A plan to buy a Kalshi contract instead of spot BTC. Units are dollars and contracts,
    not BTC: `contract_price` is what one contract costs (0 to 1), `stop_price`/`target_price`
    are BTC spot levels used only to decide when to sell the contract back early."""
    approved: bool
    reasons: list = field(default_factory=list)
    side: str = ""                                    # "yes" or "no"
    contract_price: float = 0.0
    count: int = 0
    stop_price: float = 0.0
    target_price: float = 0.0
    risk: float = 0.0                                 # dollars lost if every contract expires worthless
    edge: float = 0.0                                 # AI confidence minus the contract's own implied odds


def kalshi_fee(count, price):
    """Kalshi's standard quadratic taker fee, rounded up to the cent like the exchange does."""
    return math.ceil(count * config.KALSHI_FEE_RATE * price * (1 - price) * 10000 - 1e-9) / 10000


def kalshi_count(equity, contract_price, cfg):
    """Contracts to buy so the worst case (every one expires worthless) costs at most the risk limit."""
    if not 0 < contract_price < 1 or equity <= 0:
        return 0
    dollars = min(equity * cfg.risk_per_trade, equity * cfg.max_notional, cfg.max_dollars)
    return max(0, int(dollars // contract_price))


def kalshi_checks(decision, book, atr, price, equity, cfg, *, position_open=False, halted=False):
    """Every gate the bot checks before buying a Kalshi contract, in order, each with its own
    pass/fail and current numbers — this is what the UI shows as "what it's waiting on"."""
    out = []

    def add(label, ok, detail):
        out.append({"label": label, "ok": bool(ok), "detail": detail})

    add("Kill switch", not halted, "Tripped: today's drawdown limit was reached." if halted else "Not tripped.")
    add("No position already open", not position_open,
       "A Kalshi contract is already held." if position_open else "Nothing open right now.")
    action = (decision or {}).get("action")
    if action not in ("BUY", "SELL"):
        add("AI gave a view", False, "The AI chose to wait this hour."
           if decision is not None else "No AI decision yet this hour.")
        return out
    side = "yes" if action == "BUY" else "no"
    add("AI gave a view", True, f"{action} with {decision['confidence_score']:.0%} confidence.")
    add("Confidence over the floor", decision["confidence_score"] >= cfg.min_confidence,
       f"{decision['confidence_score']:.0%} vs a floor of {cfg.min_confidence:.0%}.")
    book = book or {}
    bid, ask = book.get(f"{side}_bid"), book.get(f"{side}_ask")
    if bid is None or ask is None:
        add("Market has a two-sided book", False, "No market is open on Kalshi's hourly ladder right now.")
        return out
    spread = ask - bid                 # Kalshi prices are already 0-1 (cents on the dollar); a relative
    add("Book spread under the limit", spread <= cfg.max_kalshi_spread,   # spread is the wrong metric here
       f"{spread*100:.0f}c vs a limit of {cfg.max_kalshi_spread*100:.0f}c.")
    edge = decision["confidence_score"] - ask
    add("Edge over the contract's own price", edge >= cfg.min_kalshi_edge,
       f"{edge:+.0%} vs a floor of {cfg.min_kalshi_edge:.0%} (contract price {ask:.0%}).")
    count = kalshi_count(equity, ask, cfg)
    add("Account large enough for 1 contract", count >= 1,
       f"{count} contract(s) fit the risk limit." if count else "Too small for even one contract at the risk limit.")
    if not (price > 0 and atr > 0):
        add("Price and ATR available", False, "Market data is missing.")
    return out


def evaluate_kalshi(decision, book, atr, price, equity, cfg, *, position_open=False, halted=False):
    """Turn an AI decision into an approved Kalshi order plan, or say every reason it is blocked."""
    checks = kalshi_checks(decision, book, atr, price, equity, cfg, position_open=position_open, halted=halted)
    reasons = [c["detail"] for c in checks if not c["ok"]]
    action = (decision or {}).get("action")
    if action not in ("BUY", "SELL"):
        return KalshiPlan(False, reasons or ["The AI chose to wait."])
    side = "yes" if action == "BUY" else "no"
    book = book or {}
    ask = book.get(f"{side}_ask")
    if reasons or ask is None:
        return KalshiPlan(False, reasons or ["No market is open."], side)
    sign = 1 if side == "yes" else -1
    distance = atr * decision["suggested_stop_atr_multiplier"]
    reward = distance * decision["suggested_target_rr_ratio"]
    count = kalshi_count(equity, ask, cfg)
    edge = decision["confidence_score"] - ask
    return KalshiPlan(True, [], side, ask, count, price - sign * distance, price + sign * reward,
                      count * ask + kalshi_fee(count, ask), edge)


def drawdown(equity, day_high):
    return max(0.0, 1 - equity / day_high) if day_high > 0 else 0.0


def update_kill_switch(state, equity, now, cfg):
    """state: {"day", "high", "halt_until"}. Returns (new state, True only when it has just tripped).

    Drawdown is measured from the highest equity seen since 00:00 UTC.
    """
    day = int(now // 86400)
    s = dict(state or {})
    if s.get("day") != day:
        s.update(day=day, high=equity)
    s["high"] = max(s["high"], equity)
    tripped = False
    if now >= s.get("halt_until", 0) and drawdown(equity, s["high"]) >= cfg.max_drawdown:
        s["halt_until"] = now + cfg.halt_hours * 3600
        s["high"] = equity                         # so it doesn't trip again on the same loss afterwards
        tripped = True
    return s, tripped


def halted(state, now):
    return now < (state or {}).get("halt_until", 0)
