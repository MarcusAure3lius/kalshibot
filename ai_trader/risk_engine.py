"""Deterministic risk rules. No AI in here, and nothing the AI says can get past them."""
from dataclasses import dataclass, field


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
