"""15-minute ETH/SOL/XRP late favorite: off to start but real money (not paper) by default, picks only a
95-99¢ favorite between 3 and 2 minutes left, bids (never takes), one trade a window, 99¢ take-profit."""
import asyncio, os, sys, tempfile, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import cfg                                  # noqa: E402
from test_coins import FakeLive                                  # noqa: E402
from bot.fees import FeeSchedule                                 # noqa: E402
from bot.kalshi import OrderBook                                 # noqa: E402
from bot import coins15                                          # noqa: E402
from bot.hourly import _ts                                       # noqa: E402

ISO = "2030-03-17T17:45:00Z"
OPEN_ISO = "2030-03-17T17:30:00Z"
EV = "KXETH15M-30MAR171745"
_T = lambda left: _ts(ISO) - left


def mk(yb, ya):
    return {"ticker": EV + "-45", "event_ticker": EV, "floor_strike": 3100.12, "yes_bid_dollars": f"{yb:.4f}",
            "yes_ask_dollars": f"{ya:.4f}", "volume_fp": "5000", "status": "active", "open_time": OPEN_ISO,
            "close_time": ISO, "price_ranges": [{"start": "0", "end": "1", "step": "0.01"}]}


class FakeKalshi:
    def __init__(self, markets):
        self.markets, self.trades, self.result_, self.writes = markets, [], None, 0

    async def _req(self, method, path, params=None, body=None, auth=False, write=None):
        if method != "GET" or write:
            self.writes += 1
            raise AssertionError("must never write directly")
        if path == "/markets":
            return {"markets": self.markets}
        raise AssertionError(path)

    async def books(self, ticker):
        m = self.markets[0]
        yb, ya = float(m["yes_bid_dollars"]), float(m["yes_ask_dollars"])
        return {"up": OrderBook(bids={yb: 100}, asks={ya: 100}),
                "down": OrderBook(bids={round(1 - ya, 2): 100}, asks={round(1 - yb, 2): 100})}

    async def trades_since(self, ticker, min_ts, pages=1):
        return [t for t in self.trades if t["ticker"] == ticker]

    async def result(self, ticker):
        return (self.result_, None)


BASE = dict(MAX_BUY_PRICE=0, ENABLE_ETH15=True, C15_MIN_PRICE=0.95, C15_MAX_PRICE=0.99, C15_START_S=180, C15_END_S=120,
            C15_MAX_SPREAD=0.03, C15_CONFIRM_S=0, C15_WAIT_S=20, C15_PAPER_BALANCE=100.0)


def _eth():
    d = tempfile.mkdtemp()
    config.HISTORY_DIR = d
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    ev = []
    b = coins15.Coin15Fav("ETH", "KXETH15M", lambda k, t, **d: ev.append((k, t)))
    b.state_file = os.path.join(d, "eth15.json")
    return b, ev


def test_defaults_are_off_and_real_money():
    for c in ("ETH", "SOL", "XRP"):
        assert config.DEFAULTS[f"ENABLE_{c}15"] is False
        assert config.DEFAULTS[f"{c}15_PAPER"] is False
    assert config.DEFAULTS["C15_MIN_PRICE"] == 0.75 and config.DEFAULTS["C15_MAX_PRICE"] == 0.85


def test_pick_only_heavy_favorite_in_the_entry_window():
    with cfg(**BASE):
        assert coins15.pick15([mk(0.96, 0.97)], 150, 0.95, 0.99, 0.03, 180, 120)[1] == "up"
        assert coins15.pick15([mk(0.03, 0.04)], 150, 0.95, 0.99, 0.03, 180, 120)[1] == "down"
        assert coins15.pick15([mk(0.89, 0.90)], 150, 0.95, 0.99, 0.03, 180, 120) is None    # ~90c: lost money
        assert coins15.pick15([mk(0.96, 0.97)], 300, 0.95, 0.99, 0.03, 180, 120) is None    # too early
        assert coins15.pick15([mk(0.96, 0.97)], 60, 0.95, 0.99, 0.03, 180, 120) is None     # final 2 min
        assert coins15.pick15([mk(0.90, 0.97)], 150, 0.95, 0.99, 0.03, 180, 120) is None    # wide spread


def test_real_mode_bids_fills_rests_a_99_take_profit_and_settles():
    b, ev = _eth()
    live = FakeLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ETH15_PAPER=False, TP_PRICE=0.99)):
        assert b.paper() is False
        k = FakeKalshi([mk(0.96, 0.97)])
        asyncio.run(b.step(k, FeeSchedule(), _T(150)))
        assert b.real is not None and len(live.orders) == 1 and k.writes == 0
        o = live.orders[b.real["oid"]]
        assert o["side"] == "up" and o["price"] == 0.96 and o["strategy"] == "eth15"     # bid, never the ask
        live.book_fill(b.real["oid"])
        asyncio.run(b.step(k, FeeSchedule(), _T(145)))
        assert not b.real and b.real_hold and EV in b.entered
        k.markets = [mk(0.99, 1.0)]
        asyncio.run(b.step(k, FeeSchedule(), _T(130)))
        tp = [o for o in live.orders.values() if o["strategy"].startswith("exit-take-profit")]
        assert len(tp) == 1 and len(live.orders) == 1 and tp[0]["side"] == "down" and tp[0]["price"] == 0.01
        k.result_ = "up"
        asyncio.run(b.step(k, FeeSchedule(), _T(-10)))
        assert len(live.settled) == 1 and not b.real_hold


def test_paper_bot_mode_uses_pretend_money():
    b, ev = _eth()
    with cfg(**BASE):
        k = FakeKalshi([mk(0.03, 0.04)])
        asyncio.run(b.step(k, FeeSchedule(), _T(150)))                                  # no live exchange -> paper
        assert b.pending is not None and b.pending["side"] == "down" and k.writes == 0
        assert b.state()["paper"] is True and b.state()["key"] == "eth15"


def test_always_one_contract():
    b, _ = _eth()
    with cfg(**BASE):
        assert b._contracts() == 1


def test_off_does_nothing():
    b, ev = _eth()
    live = FakeLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ENABLE_ETH15=False)):
        asyncio.run(b.step(FakeKalshi([mk(0.96, 0.97)]), FeeSchedule(), _T(150)))
        assert b.real is None and b.pending is None and not live.orders


def test_hourly_coins_switch_to_real_and_off_once():
    import json
    d = tempfile.mkdtemp()
    old = (config.SETTINGS_FILE, config.MIGRATION_FILE, config.current())
    try:
        config.SETTINGS_FILE, config.MIGRATION_FILE = os.path.join(d, "settings.json"), os.path.join(d, "mig")
        json.dump({"ENABLE_ETH": True, "ETH_PAPER": True, "SOL_PAPER": True}, open(config.SETTINGS_FILE, "w"))
        config.load()
        assert config.ENABLE_ETH is False and config.ETH_PAPER is False and config.SOL_PAPER is False
        assert json.load(open(config.SETTINGS_FILE))["ETH_PAPER"] is False
        json.dump({**json.load(open(config.SETTINGS_FILE)), "ENABLE_ETH": True}, open(config.SETTINGS_FILE, "w"))
        config.load()                                                      # only once: your later choice stays
        assert config.ENABLE_ETH is True and config.ETH_PAPER is False
        assert config.DEFAULTS["ETH_PAPER"] is False and config.DEFAULTS["ENABLE_ETH"] is False
    finally:
        config.SETTINGS_FILE, config.MIGRATION_FILE = old[0], old[1]
        config.apply(old[2])


class StopLive(FakeLive):
    async def buy_taker(self, mk, order, book):
        p = self.pos(mk)
        p.shares[order.side] += order.shares
        p.cost[order.side] += order.shares * book.best_ask
        self.took = getattr(self, "took", []) + [(order.side, order.shares, book.best_ask, order.limit)]
        return order.shares


def _held_real(b, live, k):
    asyncio.run(b.step(k, FeeSchedule(), _T(150)))
    live.book_fill(b.real["oid"])                                    # bought 1 Yes at 96c
    asyncio.run(b.step(k, FeeSchedule(), _T(145)))
    assert b.real_hold


def test_stop_loss_default_is_25_cents():
    assert config.DEFAULTS["C15_STOP_LOSS"] == 0.25


def test_real_stop_loss_sells_when_it_falls_18c_under_entry():
    b, ev = _eth()
    live = StopLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ETH15_STOP_LOSS=0, C15_STOP_LOSS=0.18)):
        k = FakeKalshi([mk(0.96, 0.97)])
        _held_real(b, live, k)
        k.markets = [mk(0.80, 0.81)]                                 # 16c down: still holding
        asyncio.run(b.step(k, FeeSchedule(), _T(120)))
        assert not getattr(live, "took", [])
        k.markets = [mk(0.78, 0.79)]                                 # 18c down: out
        asyncio.run(b.step(k, FeeSchedule(), _T(110)))
        assert live.took == [("down", 1.0, 0.22, 0.27)]               # buys the other side at the ask
        asyncio.run(b.step(k, FeeSchedule(), _T(105)))
        assert len(live.took) == 1                                   # position is closed: no repeat
        assert any(e[0] == "exit" and "stop loss" in e[1] for e in ev)


def test_stop_loss_fills_at_next_price_when_the_market_gaps_past_it():
    b, ev = _eth()
    live = StopLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ETH15_STOP_LOSS=0, C15_STOP_LOSS=0.18)):
        k = FakeKalshi([mk(0.96, 0.97)])
        _held_real(b, live, k)
        k.markets = [mk(0.40, 0.45)]                                 # jumped straight past the stop
        asyncio.run(b.step(k, FeeSchedule(), _T(110)))
        assert live.took and live.took[0][0] == "down" and live.took[0][2] == 0.6


def test_stop_loss_off_when_zero():
    b, ev = _eth()
    live = StopLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    with cfg(**dict(BASE, ETH15_STOP_LOSS=0, C15_STOP_LOSS=0)):
        k = FakeKalshi([mk(0.96, 0.97)])
        _held_real(b, live, k)
        k.markets = [mk(0.30, 0.35)]
        asyncio.run(b.step(k, FeeSchedule(), _T(110)))
        assert not getattr(live, "took", [])


def test_paper_stop_loss_closes_the_position():
    from bot.kalshi import parse_market
    b, ev = _eth()
    with cfg(**dict(BASE, ETH15_STOP_LOSS=0, C15_STOP_LOSS=0.18)):
        k = FakeKalshi([mk(0.96, 0.97)])
        m = parse_market(k.markets[0], FeeSchedule())
        b.markets[m.ticker], b.closes[m.ticker] = m, m.close
        b.ex._record_fill(m, "up", 1, 0.96, "eth15", taker=False)      # bought 1 Yes at 96c
        b.entered.add(EV)                                              # one trade per window
        asyncio.run(b.step(k, FeeSchedule(), _T(130)))
        assert b.ex.pos(m).shares["down"] == 0                         # still fine
        k.markets = [mk(0.70, 0.72)]
        asyncio.run(b.step(k, FeeSchedule(), _T(120)))
        assert b.ex.pos(m).shares["down"] == 1                         # stopped out with the other side


def test_one_contract_switch_is_on_by_default_and_caps_every_setup():
    import bot.coins as c1
    assert config.DEFAULTS["ONE_CONTRACT_ONLY"] is True
    h = c1.CoinFav("ETH", "KXETHD", lambda *a, **k: None)
    with cfg(MULTICOIN_CONTRACTS=5, ONE_CONTRACT_ONLY=True):
        assert h._contracts() == 1
    with cfg(MULTICOIN_CONTRACTS=5, ONE_CONTRACT_ONLY=False):
        assert h._contracts() == 5


def test_open_bets_show_what_is_held_and_what_is_waiting():
    b, ev = _eth()
    live = StopLive()
    b.bot = types.SimpleNamespace(ex=live, trading=True)
    from bot.exchange import Position
    live.pos = lambda mk: live.positions.setdefault(mk.ticker, Position())
    with cfg(**BASE):
        k = FakeKalshi([mk(0.96, 0.97)])
        asyncio.run(b.step(k, FeeSchedule(), _T(150)))
        rows = b.open_bets()
        assert len(rows) == 1 and rows[0]["kind"] == "bid" and rows[0]["name"] == "ETH 15m"
        assert rows[0]["side"] == "up" and rows[0]["price"] == 0.96 and rows[0]["real"] is True
        live.book_fill(b.real["oid"])
        asyncio.run(b.step(k, FeeSchedule(), _T(145)))
        rows = b.open_bets()
        assert len(rows) == 1 and rows[0]["kind"] == "held" and rows[0]["contracts"] == 1
        assert rows[0]["avg"] == 0.96 and rows[0]["worth"] == 0.96 and rows[0]["label"].startswith("above")
        assert rows[0]["if_up"] == 0.04 and rows[0]["if_down"] == -0.96


def test_open_bets_paper_and_hourly_names():
    import bot.coins as c1
    b, _ = _eth()
    with cfg(**BASE):
        asyncio.run(b.step(FakeKalshi([mk(0.03, 0.04)]), FeeSchedule(), _T(150)))
        assert b.open_bets()[0]["name"] == "ETH 15m" and b.open_bets()[0]["real"] is False
    assert c1.CoinFav("SOL", "KXSOLD", lambda *a, **k: None)._name() == "SOL 1hr"


def _stopped_paper(winner, stop=0.18):
    import csv, os
    from bot.kalshi import parse_market
    b, ev = _eth()
    with cfg(**dict(BASE, ETH15_STOP_LOSS=0, C15_STOP_LOSS=stop)):
        k = FakeKalshi([mk(0.96, 0.97)])
        m = parse_market(k.markets[0], FeeSchedule())
        b.markets[m.ticker], b.closes[m.ticker] = m, m.close
        b.ex._record_fill(m, "up", 1, 0.96, "eth15", taker=False)
        b.entered.add(EV)
        k.markets = [mk(0.70, 0.72)]
        asyncio.run(b.step(k, FeeSchedule(), _T(120)))                 # stopped out
        assert b.stoplog.pending                                       # written down, waiting for the result
        k.result_ = winner
        asyncio.run(b.step(k, FeeSchedule(), _T(-10)))                 # market has settled
        assert not b.stoplog.pending
        with open(os.path.join(config.HISTORY_DIR, "stop_loss_log.csv"), newline="") as f:
            return list(csv.DictReader(f)), ev


def test_stop_that_dodged_a_loss_is_logged_as_saved():
    rows, ev = _stopped_paper("down")
    assert len(rows) == 1 and rows[0]["verdict"] == "saved" and rows[0]["coin"] == "ETH 15m" and rows[0]["mode"] == "paper"
    assert float(rows[0]["held_pnl"]) == -0.96 and float(rows[0]["difference"]) > 0.6
    assert any("stop loss check" in e[1] and "saved" in e[1] for e in ev)


def test_stop_that_sold_a_winner_is_logged_as_cost():
    rows, ev = _stopped_paper("up")
    assert rows[0]["verdict"] == "cost" and abs(float(rows[0]["held_pnl"]) - 0.04) < 1e-9
    assert float(rows[0]["difference"]) < -0.25
    from bot import stoplog
    s = stoplog.summary()
    assert s["stops"] == 1 and s["cost"] == 1 and s["net"] < 0


def test_eth_has_its_own_stop_loss_default_16():
    assert config.DEFAULTS["ETH15_STOP_LOSS"] == 0.16
    from bot.coins15 import Coins15
    with cfg(**dict(BASE, C15_STOP_LOSS=0.25, ETH15_STOP_LOSS=0.16)):
        stops = {b.coin.split()[0]: b._stop() for b in Coins15(lambda *a, **k: None).bots}
    assert stops == {"ETH": 0.16, "SOL": 0.25, "XRP": 0.25}


# ---------------- 15-minute Early Scalper ----------------
SBASE = dict(BASE, ENABLE_ETH15S=True, ES_MIN_PRICE=0.25, ES_MAX_PRICE=0.30, ES_MIN_LEFT_S=720, ES_TAKE_PROFIT=0.22,
             TP_PRICE=0.99, C15_CONFIRM_S=0)


def _scalp():
    d = tempfile.mkdtemp()
    config.HISTORY_DIR = d
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    ev = []
    b = coins15.Coin15Scalper("ETH", "KXETH15M", lambda k, t, **kw: ev.append((k, t)))
    b.state_file = os.path.join(d, "eth15s.json")
    return b, ev


def test_scalper_defaults_off_paper_and_22c():
    for c in ("ETH", "SOL", "XRP"):
        assert config.DEFAULTS[f"ENABLE_{c}15S"] is False and config.DEFAULTS[f"{c}15S_PAPER"] is True
    assert config.DEFAULTS["ES_TAKE_PROFIT"] == 0.22


def test_pick_scalp_only_early_and_cheap():
    pk = coins15.pick_scalp
    assert pk([mk(0.27, 0.29)], 800, 0.25, 0.30, 0.03, 720, 900)[1] == "up"
    assert pk([mk(0.71, 0.73)], 800, 0.25, 0.30, 0.03, 720, 900)[1] == "down"      # Down side is 27-29c
    assert pk([mk(0.27, 0.29)], 600, 0.25, 0.30, 0.03, 720, 900) is None           # too late in the window
    assert pk([mk(0.14, 0.16)], 800, 0.25, 0.30, 0.03, 720, 900) is None           # crashed past the band
    assert pk([mk(0.50, 0.52)], 800, 0.25, 0.30, 0.03, 720, 900) is None
    assert pk([mk(0.20, 0.29)], 800, 0.25, 0.30, 0.03, 720, 900) is None           # wide spread


def test_scalper_buys_cheap_side_sells_at_plus_22_and_never_stops_out():
    b, ev = _scalp()
    with cfg(**SBASE):
        assert b.enabled() and b.paper()
        k = FakeKalshi([mk(0.27, 0.29)])
        asyncio.run(b.step(k, FeeSchedule(), _T(800)))
        assert b.pending is not None and b.pending["side"] == "up" and abs(b.pending["price"] - 0.28) < 1e-9
        k.markets = [mk(0.26, 0.28)]                                             # ask comes to the bid: fills
        asyncio.run(b.step(k, FeeSchedule(), _T(795)))
        assert EV in b.entered and b.pending is None
        asyncio.run(b.step(k, FeeSchedule(), _T(790)))
        tp = list(b.tp.values())
        assert len(tp) == 1 and tp[0]["price"] == 0.5                            # other side bid: 1 - (0.28 + 0.22)
        k.markets = [mk(0.03, 0.05)]                                             # crashes: no stop loss
        asyncio.run(b.step(k, FeeSchedule(), _T(500)))
        pos = b.ex.pos(b.markets[EV + "-45"])
        assert pos.shares["down"] == 0 and pos.shares["up"] == 1
        k.markets = [mk(0.51, 0.53)]                                             # bounce: Down ask 0.49 <= 0.50 fills the TP
        asyncio.run(b.step(k, FeeSchedule(), _T(400)))
        pos = b.ex.pos(b.markets[EV + "-45"])
        assert pos.shares["down"] == 1                                           # paired: profit locked
        assert k.writes == 0


def test_scalper_state_key_and_target():
    b, _ = _scalp()
    with cfg(**SBASE):
        st = b.state()
        assert st["key"] == "eth15s" and st["target"] == 0.22 and st["coin"] == "ETH 15m Scalper"
