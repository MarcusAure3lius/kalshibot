"""Shared fakes for the hourly-ladder tests (KXBTCD-style markets and a read-only Kalshi stand-in)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.kalshi import OrderBook                                 # noqa: E402

CLOSE = 1_900_000_000
ISO = "2030-03-17T17:46:40Z"                                     # = CLOSE
OPEN_ISO = "2030-03-17T16:46:40Z"


def mk(strike, yb, ya, vol=1000):
    return {"ticker": f"KXBTCD-30MAR1717-T{strike - 0.01:.2f}", "event_ticker": "KXBTCD-30MAR1717",
            "floor_strike": strike - 0.01, "yes_bid_dollars": f"{yb:.4f}", "yes_ask_dollars": f"{ya:.4f}",
            "volume_fp": str(vol), "status": "active", "open_time": OPEN_ISO, "close_time": ISO,
            "price_ranges": [{"start": "0", "end": "1", "step": "0.01"}]}


class FakeKalshi:
    """Read-only stand-in for KalshiClient. Any write raises."""
    def __init__(self, markets):
        self.markets, self.trades, self.result_ = markets, [], None
        self.writes = 0

    async def _req(self, method, path, params=None, body=None, auth=False, write=None):
        if method != "GET" or write:
            self.writes += 1
            raise AssertionError("hourly paper must never write to Kalshi")
        if path == "/events":
            return {"events": [{"event_ticker": "KXBTCD-30MAR1717"}]}
        if path == "/markets":
            return {"markets": self.markets[:params.get("limit", 200)]}
        raise AssertionError(path)

    async def books(self, ticker):
        m = next(x for x in self.markets if x["ticker"] == ticker)
        yb, ya = float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"])
        up = OrderBook(bids={yb: 100}, asks={ya: 100})
        down = OrderBook(bids={round(1 - ya, 2): 100}, asks={round(1 - yb, 2): 100})
        return {"up": up, "down": down}

    async def trades_since(self, ticker, min_ts, pages=1):
        return [t for t in self.trades if t["ticker"] == ticker]

    async def result(self, ticker):
        return (self.result_, None)

    async def place(self, *a, **k):
        self.writes += 1
        raise AssertionError("hourly paper must never place an order")
