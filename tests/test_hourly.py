"""Hourly favorite (paper only): picks the right strike, one trade an hour, fills from real trades,
settles, and never sends an order to Kalshi."""
import asyncio, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import cfg                                  # noqa: E402
from bot.fees import FeeSchedule                                 # noqa: E402
from bot.kalshi import OrderBook                                 # noqa: E402
from bot import hourly                                           # noqa: E402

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


LADDER = [mk(59000, 0.12, 0.14), mk(58800, 0.40, 0.42), mk(58600, 0.84, 0.86, 5000),
          mk(58500, 0.90, 0.92), mk(58400, 0.95, 0.97)]
BASE = dict(ENABLE_HOURLY=True, HOURLY_START_MIN=20, HOURLY_END_S=60, HOURLY_MIN_PRICE=0.75, HOURLY_MAX_PRICE=0.94,
            HOURLY_TARGET_PRICE=0.85, HOURLY_MAX_SPREAD=0.03, HOURLY_CONFIRM_S=10, HOURLY_WAIT_S=20,
            HOURLY_CONTRACTS=1, HOURLY_PAPER_BALANCE=100.0)


def _bot():
    d = tempfile.mkdtemp()
    config.HOURLY_STATE_FILE = os.path.join(d, "hourly.json")
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    ev = []
    return hourly.HourlyPaper(lambda k, t, **d: ev.append((k, t))), ev


def test_pick_closest_favorite_in_band_only_late_in_the_hour():
    with cfg(**BASE):
        m, side, bid, ask = hourly.pick(LADDER, 600)
        assert m["floor_strike"] == 58599.99 and side == "up" and ask == 0.86     # closest to 85c
        assert hourly.pick(LADDER, 25 * 60) is None                              # too early
        assert hourly.pick(LADDER, 30) is None                                   # final minute
        no_side = [mk(59000, 0.13, 0.15)]                                        # No priced 85-87c
        assert hourly.pick(no_side, 600)[1] == "down" and hourly.pick(no_side, 600)[3] == 0.87
        wide = [mk(58600, 0.80, 0.86)]
        assert hourly.pick(wide, 600) is None                                    # spread too wide


def test_bids_after_holding_fills_from_real_trades_once_per_hour_and_settles():
    async def go():
        with cfg(**BASE):
            h, ev = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t0 = CLOSE - 600
            await h.step(k, fees, t0)
            assert not h.pending                                                 # holding
            await h.step(k, fees, t0 + 11)
            pe = h.pending
            assert pe and pe["side"] == "up" and pe["price"] == 0.85 and k.writes == 0   # paper bid, 1c over the bid
            k.trades = [{"ticker": pe["ticker"], "taker_side": "no", "yes_price_dollars": "0.8400",
                         "no_price_dollars": "0.1600", "count_fp": "50", "created_time": ISO, "trade_id": "a"}]
            await h.step(k, fees, t0 + 13)
            mkt = h.markets[pe["ticker"]]
            assert h.ex.pos(mkt).shares["up"] == 1 and not h.pending              # filled at 85c, as a maker
            await h.step(k, fees, t0 + 40); await h.step(k, fees, t0 + 60)
            assert h.ex.pos(mkt).shares["up"] == 1 and not h.pending              # one trade per hour
            k.result_ = "up"
            await h.step(k, fees, CLOSE + 10)
            st = h.state()
            assert st["trades"] == 1 and st["wins"] == 1 and abs(st["pnl"] - 0.15) < 1e-9
            assert abs(st["balance"] + st["vault"] - 100.15) < 1e-9 and st["vault"] == 0.07 and k.writes == 0
            assert any("settled Yes" in t for _, t in ev)
    asyncio.run(go())


def test_bid_canceled_when_price_leaves_range_and_never_pays_over_the_max():
    async def go():
        with cfg(**dict(BASE, HOURLY_MAX_PRICE=0.92, HOURLY_TARGET_PRICE=0.91)):
            h, _ = _bot()
            ladder = [mk(58500, 0.90, 0.92)]
            k = FakeKalshi(ladder)
            await h.step(k, FeeSchedule(), CLOSE - 600)
            await h.step(k, FeeSchedule(), CLOSE - 589)
            assert h.pending and h.pending["price"] <= 0.92
            k.markets = [mk(58500, 0.97, 0.98)]                                  # ran away above the range
            await h.step(k, FeeSchedule(), CLOSE - 587)
            assert not h.pending and not h.ex.orders
    asyncio.run(go())


def test_off_switch_and_isolation_from_the_real_account():
    async def go():
        with cfg(**dict(BASE, ENABLE_HOURLY=False)):
            h, _ = _bot()
            k = FakeKalshi(list(LADDER))
            await h.step(k, FeeSchedule(), CLOSE - 600)
            assert h.view["status"] == "off" and not h.pending
        from bot.exchange import KalshiExchange, PaperExchange
        assert isinstance(h.ex, PaperExchange) and not isinstance(h.ex, KalshiExchange)
        assert h.ex.mode_name() == "hourly-paper" and h.ex.vault.mode == "hourly-paper"
    asyncio.run(go())


def test_events_endpoint_is_an_allowed_read_and_writes_stay_blocked():
    from bot.kalshi import request_allowed
    assert request_allowed("GET", "/events")[0]
    assert not request_allowed("POST", "/events")[0]


def test_restart_keeps_results_and_open_bets():
    async def go():
        with cfg(**BASE):
            h, _ = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            await h.step(k, fees, CLOSE - 600); await h.step(k, fees, CLOSE - 589)
            pe = h.pending
            k.trades = [{"ticker": pe["ticker"], "taker_side": "no", "yes_price_dollars": "0.8400",
                         "no_price_dollars": "0.1600", "count_fp": "50", "created_time": ISO, "trade_id": "a"}]
            await h.step(k, fees, CLOSE - 587)
            again = hourly.HourlyPaper(lambda *a, **kw: None)              # restart with a bet open
            assert again.state()["open"] == 1 and "KXBTCD-30MAR1717" in again.entered
            k.result_ = "down"
            await again.step(k, fees, CLOSE + 10)
            third = hourly.HourlyPaper(lambda *a, **kw: None)              # and again after it settled
            st = third.state()
            assert st["trades"] == 1 and st["wins"] == 0 and abs(st["pnl"] + 0.85) < 1e-9 and st["open"] == 0
    asyncio.run(go())


# ---- fair-value model (the pro method) ----
MODELCFG = dict(BASE, HOURLY_USE_MODEL=True, HOURLY_MIN_PRICE=0.85, HOURLY_MAX_PRICE=0.98, HOURLY_MIN_EDGE=0.0)


def test_fair_prob_above_is_monotonic_in_spot():
    lo = hourly.fair_prob_above(59000, 58600, 600, 0.0003)
    hi = hourly.fair_prob_above(59500, 58600, 600, 0.0003)
    assert 0 < lo < hi < 1


def test_model_picks_the_most_underpriced_favorite():
    with cfg(**MODELCFG):
        got = hourly.pick(LADDER, 600, spot=59500, sigma=0.0003)   # spot well above the strikes
        assert got and abs(got[0]["floor_strike"] - 58599.99) < 0.1   # 58600: biggest model-vs-price gap


def test_model_requires_the_minimum_edge():
    with cfg(**dict(MODELCFG, HOURLY_MIN_EDGE=0.5)):
        assert hourly.pick(LADDER, 600, spot=59500, sigma=0.0003) is None   # nothing beats the price by 50¢


def test_model_off_falls_back_to_target_price():
    with cfg(**dict(BASE, HOURLY_USE_MODEL=False)):
        got = hourly.pick(LADDER, 600, spot=59500, sigma=0.0003)
        assert got and got[3] == 0.86                              # nearest the 0.85 target, model ignored


def test_model_defaults_on_but_hourly_isolated_and_off_by_setting():
    assert config.DEFAULTS["HOURLY_USE_MODEL"] is True
    assert config.DEFAULTS["HOURLY_MIN_PRICE"] == 0.85 and config.DEFAULTS["HOURLY_START_MIN"] == 10
