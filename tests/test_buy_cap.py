import asyncio
import tempfile

import config
from bot.exchange import PaperExchange
from bot.strategies import TakerOrder
from bot.kalshi import OrderBook, parse_market
from bot.fees import FeeSchedule
from tests.test_coins15 import cfg, mk


def _ex():
    config.HISTORY_DIR = tempfile.mkdtemp()
    return PaperExchange(lambda *a, **k: None)


def _book(*asks):
    b = OrderBook()
    b.asks = {p: 5.0 for p in asks}
    return b


def test_bid_at_or_above_cap_is_refused_but_below_is_placed():
    with cfg(MAX_BUY_PRICE=0.95):
        ex, m = _ex(), parse_market(mk(0.94, 0.95), FeeSchedule())
        assert asyncio.run(ex.place_bid(m, "up", 0.95, 1, strategy="latefav")) is None
        assert asyncio.run(ex.place_bid(m, "up", 0.96, 1, strategy="midfav")) is None
        assert asyncio.run(ex.place_bid(m, "up", 0.94, 1, strategy="latefav")) is not None


def test_taker_never_fills_at_cap_but_can_fill_below():
    with cfg(MAX_BUY_PRICE=0.95):
        ex, m = _ex(), parse_market(mk(0.94, 0.95), FeeSchedule())
        order = TakerOrder("forced", "up", 3.0, 0.99, 0.94, 0.0, "x")
        got = asyncio.run(ex.buy_taker(m, order, _book(0.94, 0.95, 0.97)))
        assert got == 3 and ex.pos(m).shares["up"] == 3
        got = asyncio.run(ex.buy_taker(m, TakerOrder("forced", "up", 2.0, 0.99, 0.95, 0.0, "x"), _book(0.95, 0.97)))
        assert got == 0


def test_exits_and_hedges_are_not_capped_and_cap_can_be_turned_off():
    with cfg(MAX_BUY_PRICE=0.95):
        ex, m = _ex(), parse_market(mk(0.04, 0.05), FeeSchedule())
        assert asyncio.run(ex.place_bid(m, "down", 0.97, 1, strategy="exit-take-profit:latefav")) is not None
        got = asyncio.run(ex.buy_taker(m, TakerOrder("exit-stop-loss:eth", "down", 1.0, 0.99, 0.96, 0.0, "x"), _book(0.96)))
        assert got == 1
        got = asyncio.run(ex.buy_taker(m, TakerOrder("ladder-lock", "down", 1.0, 0.99, 0.96, 0.0, "x"), _book(0.96)))
        assert got == 1
    with cfg(MAX_BUY_PRICE=0):
        ex, m = _ex(), parse_market(mk(0.96, 0.97), FeeSchedule())
        assert asyncio.run(ex.place_bid(m, "up", 0.96, 1, strategy="latefav")) is not None
