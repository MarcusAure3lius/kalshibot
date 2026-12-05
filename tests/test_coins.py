"""Other coins (ETH/SOL/XRP hourly favorite): picks near the dial, one trade an hour, paper fills
from real trades, and the real-money path through a shared live exchange."""
import asyncio, os, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                                    # noqa: E402
from test_discipline import cfg                                  # noqa: E402
from bot.fees import FeeSchedule                                 # noqa: E402
from bot.kalshi import OrderBook                                 # noqa: E402
from bot import coins                                            # noqa: E402
from bot.hourly import _ts                                       # noqa: E402

ISO = "2030-03-17T17:46:40Z"
OPEN_ISO = "2030-03-17T16:46:40Z"
_T = lambda left: _ts(ISO) - left


def mk(strike, yb, ya, vol=1000):
    return {"ticker": f"KXETHD-30MAR1717-T{strike - 0.01:.2f}", "event_ticker": "KXETHD-30MAR1717",
            "floor_strike": strike - 0.01, "yes_bid_dollars": f"{yb:.4f}", "yes_ask_dollars": f"{ya:.4f}",
            "volume_fp": str(vol), "status": "active", "open_time": OPEN_ISO, "close_time": ISO,
            "price_ranges": [{"start": "0", "end": "1", "step": "0.01"}]}


class FakeKalshi:
    def __init__(self, markets):
        self.markets, self.trades, self.result_, self.writes = markets, [], None, 0

    async def _req(self, method, path, params=None, body=None, auth=False, write=None):
        if method != "GET" or write:
            self.writes += 1
            raise AssertionError("paper coin must never write")
        if path == "/events":
            return {"events": [{"event_ticker": "KXETHD-30MAR1717"}]}
        if path == "/markets":
            return {"markets": self.markets[:params.get("limit", 500)]}
        raise AssertionError(path)

    async def books(self, ticker):
        m = next(x for x in self.markets if x["ticker"] == ticker)
        yb, ya = float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"])
        return {"up": OrderBook(bids={yb: 100}, asks={ya: 100}),
                "down": OrderBook(bids={round(1 - ya, 2): 100}, asks={round(1 - yb, 2): 100})}

    async def trades_since(self, ticker, min_ts, pages=1):
        return [t for t in self.trades if t["ticker"] == ticker]

    async def result(self, ticker):
        return (self.result_, None)


class FakeLive:
    live = True
    def __init__(self):
        self.orders, self.positions, self.settled = {}, {}, []
        self.balance, self.vault, self._id = 56.0, types.SimpleNamespace(locked=0.0), 0
    def mode_name(self):
        return "live"
    def pos(self, mk):
        return self.positions.setdefault(mk.ticker, types.SimpleNamespace(
            shares={"up": 0.0, "down": 0.0}, cost={"up": 0.0, "down": 0.0}))
    async def place_bid(self, mk, side, price, shares, strategy="maker", reason="", ttl=None, now=None):
        self._id += 1
        self.orders[self._id] = dict(mkt=mk, side=side, price=price, left=shares, strategy=strategy)
        return self._id
    async def cancel(self, oid):
        self.orders.pop(oid, None)
    def book_fill(self, oid):
        o = self.orders.pop(oid)
        p = self.pos(o["mkt"]); p.shares[o["side"]] += o["left"]; p.cost[o["side"]] += o["left"] * o["price"]
    async def settle(self, mk, winner, official=None):
        p = self.positions.pop(mk.ticker, None)
        if not p:
            return None
        payout, cost = p.shares[winner], sum(p.cost.values())
        self.balance += payout
        self.settled.append(dict(ticker=mk.ticker, winner=winner, up=p.shares["up"], down=p.shares["down"],
                                 cost=cost, pnl=payout - cost, strategies="eth=%.2f" % cost))
        return payout - cost


# ladder: favorites around 75c target (dial), plus others
LADDER = [mk(3100, 0.10, 0.12), mk(3080, 0.26, 0.28), mk(3060, 0.73, 0.75, 4000),
          mk(3050, 0.84, 0.86), mk(3040, 0.95, 0.97)]
BASE = dict(ENABLE_ETH=True, ETH_PAPER=True, ETH_ENTRY_CENTS=75, MULTICOIN_TOLERANCE=0.12,
            MULTICOIN_MAX_SPREAD=0.03, MULTICOIN_START_MIN=20, MULTICOIN_END_S=60,
            MULTICOIN_CONFIRM_S=0, MULTICOIN_WAIT_S=20, MULTICOIN_CONTRACTS=1, MULTICOIN_PAPER_BALANCE=100.0)


def _eth():
    d = tempfile.mkdtemp()
    config.HISTORY_DIR = d
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    ev = []
    b = coins.CoinFav("ETH", "KXETHD", lambda k, t, **d: ev.append((k, t)))
    b.state_file = os.path.join(d, "eth.json")
    return b, ev


def test_pick_targets_the_dial_in_band_and_only_late():
    with cfg(**BASE):
        got = coins.pick(LADDER, 600, 0.75, 0.12, 0.03, 20, 60)
        assert got and abs(got[0]["floor_strike"] - 3059.99) < 0.1 and got[3] == 0.75   # nearest 75c
        assert coins.pick(LADDER, 25 * 60, 0.75, 0.12, 0.03, 20, 60) is None            # too early
        assert coins.pick(LADDER, 30, 0.75, 0.12, 0.03, 20, 60) is None                 # final minute


def test_dial_moves_the_target():
    with cfg(**dict(BASE, ETH_ENTRY_CENTS=85)):
        got = coins.pick(LADDER, 600, 0.85, 0.12, 0.03, 20, 60)
        assert got and got[3] == 0.86                                                   # nearest 85c now


def test_paper_bids_hold_and_settle_without_touching_kalshi():
    b, ev = _eth()
    with cfg(**BASE):
        k = FakeKalshi(LADDER)
        asyncio.run(b.step(k, FeeSchedule(), _T(600)))
        assert b.pending is not None and k.writes == 0
        side = b.pending["side"]
        px = b.pending["price"]                                                         # a print at/below our bid fills it
        k.trades = [{"trade_id": "x1", "ticker": b.pending["ticker"], "taker_side": "no" if side == "up" else "yes",
                     "yes_price_dollars": f"{(px if side == 'up' else 1 - px) - 0.01:.2f}",
                     "no_price_dollars": f"{(1 - px if side == 'up' else px) + 0.01:.2f}", "count": 5,
                     "created_time": "2030-03-17T17:40:00Z"}]
        asyncio.run(b.step(k, FeeSchedule(), _T(590)))
        assert "KXETHD-30MAR1717" in b.entered                                          # filled from a real print
        k.result_ = side
        asyncio.run(b.step(k, FeeSchedule(), _T(-10)))
        assert b.ex.settled and b.state()["trades"] == 1 and b.state()["paper"] is True


def test_real_mode_places_fills_and_settles_through_live_exchange():
    b, ev = _eth()
    live = FakeLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ETH_PAPER=False)):
        k = FakeKalshi(LADDER)
        asyncio.run(b.step(k, FeeSchedule(), _T(600)))
        assert b.real is not None and len(live.orders) == 1 and k.writes == 0
        oid, side = b.real["oid"], b.real["side"]
        live.book_fill(oid)
        asyncio.run(b.step(k, FeeSchedule(), _T(590)))
        assert not b.real and b.real_hold
        k.result_ = side
        asyncio.run(b.step(k, FeeSchedule(), _T(-10)))
        assert len(live.settled) == 1 and not b.real_hold
        assert b.state()["paper"] is False and b.state()["trades"] == 1


def test_disabled_coin_does_nothing():
    b, ev = _eth()
    with cfg(**dict(BASE, ENABLE_ETH=False)):
        asyncio.run(b.step(FakeKalshi(LADDER), FeeSchedule(), _T(600)))
        assert b.pending is None and b.state()["enabled"] is False


def test_99c_take_profit_pairs_a_held_position():
    b, ev = _eth()
    with cfg(**dict(BASE, TP_PRICE=0.99)):
        k = FakeKalshi([dict(m) for m in LADDER])
        asyncio.run(b.step(k, FeeSchedule(), _T(600)))
        tk, side, px = b.pending["ticker"], b.pending["side"], b.pending["price"]
        k.trades = [{"trade_id": "e", "ticker": tk, "taker_side": "no" if side == "up" else "yes",
                     "yes_price_dollars": f"{(px if side == 'up' else 1 - px) - 0.01:.2f}",
                     "no_price_dollars": f"{(1 - px if side == 'up' else px) + 0.01:.2f}", "count": 5,
                     "created_time": "2030-03-17T17:40:00Z"}]
        asyncio.run(b.step(k, FeeSchedule(), _T(590)))              # entry fills
        assert "KXETHD-30MAR1717" in b.entered
        for m in k.markets:                                        # held side jumps to 99¢
            if m["ticker"] == tk:
                m["yes_bid_dollars"], m["yes_ask_dollars"] = ("0.9900", "0.9900") if side == "up" else ("0.0100", "0.0100")
        k.trades = []
        asyncio.run(b.step(k, FeeSchedule(), _T(400)))             # rests the 99¢ take-profit bid
        asyncio.run(b.step(k, FeeSchedule(), _T(399)))             # it cross-fills
        pos = b.ex.pos(b.markets[tk])
        assert pos.shares["up"] >= 1 and pos.shares["down"] >= 1    # paired -> profit locked in
