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


def test_old_saved_15m_band_is_replaced_once_by_the_new_one(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "HISTORY_DIR", str(tmp_path / "h"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    (tmp_path / "settings.json").write_text(json.dumps(dict(config.current(), C15_MIN_PRICE=0.95, C15_MAX_PRICE=0.99,
                                                              C15_STOP_LOSS=0.18, ETH_PAPER=True)))
    config.load()
    assert (config.C15_MIN_PRICE, config.C15_MAX_PRICE, config.C15_STOP_LOSS) == (0.75, 0.85, 0.10)   # v79 sets 0.25, then v85 sets every stop to 10c
    assert json.load(open(config.SETTINGS_FILE))["C15_MIN_PRICE"] == 0.75         # saved too, so it sticks
    config.C15_MIN_PRICE = 0.9                                                     # the person changes it later...
    config.save()
    config.load()
    assert config.C15_MIN_PRICE == 0.9                                             # ...and it is left alone
    config.apply(config.DEFAULTS)                                                  # leave no trace for other tests


def test_every_stop_loss_becomes_10c_once(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "HISTORY_DIR", str(tmp_path / "h"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    (tmp_path / "settings.json").write_text(json.dumps(dict(config.current(), STOP_LOSS=0.12, C15_STOP_LOSS=0.25,
                                                              ETH15_STOP_LOSS=0.16)))
    config.load()
    assert (config.STOP_LOSS, config.C15_STOP_LOSS, config.ETH15_STOP_LOSS) == (0.10, 0.10, 0.10)
    config.STOP_LOSS = 0.15                                                        # changed later: left alone
    config.save()
    config.load()
    assert config.STOP_LOSS == 0.15
    config.apply(config.DEFAULTS)


def test_scalper_take_profit_moves_to_18c_once(tmp_path, monkeypatch):
    import json
    monkeypatch.setattr(config, "HISTORY_DIR", str(tmp_path / "h"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    (tmp_path / "settings.json").write_text(json.dumps(dict(config.current(), ES_TAKE_PROFIT=0.22)))
    config.load()
    assert config.ES_TAKE_PROFIT == 0.18
    config.apply(config.DEFAULTS)
