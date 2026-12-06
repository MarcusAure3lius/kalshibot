"""One plain row per bet that is open (or a bid waiting to fill), for the dashboard's CURRENT BET card.

Every setup builds its rows with these helpers, so the card can show what's actually held:
'XRP 1hr: 1 Yes above $2.1450 at 88c, worth 90c, closes in 7 min', and several of them at once."""


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def held_bid(m, side):
    """What the held side could be sold for right now (its best bid) from a /markets row, or None."""
    if not m:
        return None
    yb, ya = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if yb is None or ya is None:
        return None
    return yb if side == "up" else round(1 - ya, 4)


def bet_row(name, real, ticker, pos, label="", market=None, close=None):
    """A held position as a dashboard row, or None if nothing is open. `pos` has .shares and .cost per side."""
    up, dn = pos.shares["up"], pos.shares["down"]
    if up < 1e-9 and dn < 1e-9:
        return None
    side = "up" if up >= dn else "down"
    open_n, paired = abs(up - dn), min(up, dn)
    cost = sum(pos.cost.values())
    bid = held_bid(market, side)
    worth = paired + (open_n * bid if bid is not None else 0)
    return {"kind": "held", "name": name, "real": bool(real), "ticker": ticker, "label": label,
            "side": side, "contracts": round(open_n, 2), "paired": round(paired, 2),
            "avg": round(pos.cost[side] / pos.shares[side], 4) if pos.shares[side] else None,
            "cost": round(cost, 2), "if_up": round(up - cost, 2), "if_down": round(dn - cost, 2),
            "worth": round(worth, 2) if bid is not None else None,
            "unrealized": round(worth - cost, 2) if bid is not None else None, "close": close}


def bid_row(name, real, ticker, side, price, n=1, label="", close=None):
    """A bid resting on the book that hasn't filled yet."""
    return {"kind": "bid", "name": name, "real": bool(real), "ticker": ticker, "label": label, "side": side,
            "price": price, "contracts": n, "close": close}
