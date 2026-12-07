"""Exit management: take-profit, stop-loss, trailing stop and time stop on open positions.

On Kalshi, closing a position early means buying the opposite side: 10 Up + 10 Down always
pays exactly $10, so buying the other side locks in the result no matter how BTC ends.
For an unpaired lot on `side` bought at average `avg` (fees included):
    result per contract if closed now = 1 - (opposite ask) - fee(opposite ask) - avg
Exits are never blocked by schedule or discipline rules.
"""
import config
from bot.strategies import TakerOrder


def entry_strategy(pos, side):
    """Which setup the still-open part of this side belongs to: each setup's contracts on `side`
    minus the contracts its own exits bought on the other side. Largest remainder wins."""
    other = "down" if side == "up" else "up"
    closed = {}
    for (strat, s), shares in pos.side_strategy.items():
        if s == other and strat.startswith("exit") and ":" in strat:
            owner = strat.split(":", 1)[1]
            closed[owner] = closed.get(owner, 0.0) + shares
    best, n = "", 0.0
    for (strat, s), shares in pos.side_strategy.items():
        if s == side and not strat.startswith("exit"):
            left = shares - closed.get(strat, 0.0)
            if left > n + 1e-9:
                best, n = strat, left
    return best


class ExitManager:
    def __init__(self):
        self.peak = {}                    # (ticker, side) -> best result per contract seen
        self.last_try = {}                # (ticker, side) -> time of last exit attempt
        self.opened = {}                  # (ticker, side) -> when the open lot was first seen

    def reset(self):
        self.peak.clear()
        self.last_try.clear()
        self.opened.clear()

    def unrealized(self, pos, side, books, fees):
        """(open contracts, result per contract if closed now) for the unpaired part of `side`."""
        other = "down" if side == "up" else "up"
        open_n = pos.shares[side] - pos.shares[other]
        if open_n < 1 or pos.shares[side] <= 0:
            return 0, None
        opp_ask = books[other].best_ask
        if opp_ask is None:
            return open_n, None
        avg = pos.cost[side] / pos.shares[side]
        return open_n, 1 - opp_ask - fees.per_share(opp_ask) - avg

    def hard_stops(self, now, mkt, pos, books):
        """HARD_STOP_PRICE: close any open lot whose side is worth less than that (1 - the other side's
        ask), straight away. Independent of ENABLE_EXITS and of the time left."""
        if config.HARD_STOP_PRICE <= 0:
            return []
        out = []
        for side in ("up", "down"):
            other = "down" if side == "up" else "up"
            open_n = int(pos.shares[side] - pos.shares[other] + 1e-9)
            ask = books[other].best_ask
            if open_n < 1 or ask is None or 1 - ask >= config.HARD_STOP_PRICE - 1e-9:
                continue
            key = (mkt.ticker, side)
            if now - self.last_try.get(key, 0) < 3:
                continue
            strat = entry_strategy(pos, side)
            if strat == "scalper":
                continue                                  # no stop of any kind: it sells at its take-profit or holds to the end
            self.last_try[key] = now
            limit = min(0.99, round(ask + config.MAX_SLIPPAGE, 4))
            out.append(TakerOrder(f"exit-hard-stop:{strat or side}", other, float(open_n), limit, ask, 1 - ask,
                                  f"hard stop: {side} fell to {(1 - ask) * 100:.0f}¢"))
        return out

    def check(self, now, mkt, pos, books, seconds_left, resting_tp=()):
        """Return exit orders (buying the opposite side) for any lot that hit a rule.
        resting_tp: sides whose take-profit is already a resting bid, so the taker version is skipped."""
        if not config.ENABLE_EXITS or seconds_left < config.EXITS_STOP_S:
            return []
        out = []
        for side in ("up", "down"):
            open_n, per = self.unrealized(pos, side, books, mkt.fees)
            key = (mkt.ticker, side)
            if per is None or open_n < 1:
                self.peak.pop(key, None)
                self.opened.pop(key, None)
                continue
            self.opened.setdefault(key, now)
            strat = entry_strategy(pos, side)
            if (strat == "latefav" and not config.EXIT_LATE_FAV) or strat in ("forced", "midfav", "scalper"):
                continue                                  # held to settlement (the scalper has its own take-profit)
            peak = max(self.peak.get(key, per), per)
            self.peak[key] = peak
            reason = None
            if per >= config.TAKE_PROFIT:
                reason = None if side in resting_tp else "take-profit"
            elif per <= -config.STOP_LOSS:
                reason = "stop-loss"
            elif config.TRAIL_STOP and peak >= config.TRAIL_STOP and peak - per >= config.TRAIL_STOP:
                reason = "trailing-stop"
            elif (config.TIME_STOP_S and strat == "momentum" and per <= 0
                  and now - self.opened[key] >= config.TIME_STOP_S):
                reason = "time-stop"
            if not reason or now - self.last_try.get(key, 0) < 3:
                continue
            self.last_try[key] = now
            other = "down" if side == "up" else "up"
            ask = books[other].best_ask
            limit = min(0.99, round(ask + config.MAX_SLIPPAGE, 4))
            out.append(TakerOrder(f"exit-{reason}:{strat or side}", other, float(int(open_n)), limit, ask,
                                  per, f"{reason}: {side} lot at {per * 100:+.1f}¢/contract"))
        return out
