"""One-contract minimum, backtest bid fills, whole-contract paper fills and resting take-profit bids."""
import asyncio, os, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_discipline import MKT, book, cfg, _engine_at_minute5, _trade, quiet   # noqa: E402
from bot.exchange import PaperExchange, _iso_ts                                  # noqa: E402

CALM = {"up": book(.67, .70), "down": book(.30, .33)}
BASE = dict(ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, MOM_CONFIRM_S=0, BLACKOUTS="", VOL_MIN_BP=0.0,
            MIN_DEPTH=10, PACE_BUDGET=False, PAPER_NONSTOP=False)


def _small(eng, ex, usd):
    ex.balance = usd
    eng.risk.account = eng.risk.peak = eng.risk.day_start = usd


def test_ten_dollar_account_still_buys_one_contract():
    async def go():
        with cfg(ENTRY_STYLE="instant", MIN_ONE_CONTRACT=True, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            _small(eng, ex, 10.0)                                   # 5% = 50c, less than one 70c contract
            await eng.step(MKT.open + 300, 60120.0, CALM)
            assert ex.pos(MKT).shares["up"] == 1
    asyncio.run(go())


def test_ten_dollar_account_patient_bid_is_one_contract():
    async def go():
        with cfg(ENTRY_STYLE="patient", MIN_ONE_CONTRACT=True, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            _small(eng, ex, 10.0)
            await eng.step(MKT.open + 300, 60120.0, CALM)
            assert eng.pending["momentum"]["shares"] == 1
    asyncio.run(go())


def test_one_contract_minimum_respects_window_cap_and_switch():
    async def go():
        with cfg(ENTRY_STYLE="instant", MIN_ONE_CONTRACT=True, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            _small(eng, ex, 4.0)                                    # window cap 15% = 60c < one contract
            await eng.step(MKT.open + 300, 60120.0, CALM)
            assert ex.pos(MKT).shares["up"] == 0
        with cfg(ENTRY_STYLE="instant", MIN_ONE_CONTRACT=False, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            _small(eng, ex, 10.0)
            await eng.step(MKT.open + 300, 60120.0, CALM)
            assert ex.pos(MKT).shares["up"] == 0                    # switched off: old behaviour
    asyncio.run(go())


def test_backtest_clock_lets_old_trades_fill_bids():
    async def go():
        ex = PaperExchange(quiet)
        old = time.time() - 86400
        await ex.place_bid(MKT, "up", 0.68, 5, strategy="momentum", now=old)
        ex.on_trade(_trade("up", 0.67, 10, ticker=MKT.ticker, when=old + 3))   # a recorded trade from yesterday
        assert ex.pos(MKT).shares["up"] == 5
    asyncio.run(go())


def test_paper_fills_are_whole_contracts():
    async def go():
        with cfg(PAPER_QUEUE_FACTOR=0.3):
            ex = PaperExchange(quiet)
            await ex.place_bid(MKT, "up", 0.68, 5, strategy="momentum")
            for _ in range(3):
                ex.on_trade(_trade("up", 0.68, 2, ticker=MKT.ticker))      # 0.6 contracts of credit each
            n = ex.pos(MKT).shares["up"]
            assert n == 1 and n == int(n)                                    # 1.8 credit -> 1 contract
            ex.on_trade(_trade("up", 0.67, 50, ticker=MKT.ticker))           # traded through: fills the rest
            assert ex.pos(MKT).shares["up"] == 5 and not ex.orders
    asyncio.run(go())


def test_iso_timestamps_with_any_fraction_length():
    assert abs(_iso_ts("2026-11-29T02:57:00.45899Z") - _iso_ts("2026-11-29T02:57:00.458990Z")) < 1e-6
    assert _iso_ts("2026-11-29T02:57:00Z") == _iso_ts("2026-11-29T02:57:00.0Z")


def test_resting_take_profit_bid_locks_profit_without_a_fee():
    async def go():
        with cfg(ENTRY_STYLE="instant", ENABLE_EXITS=True, EXIT_MAKER_TP=True, TAKE_PROFIT=0.10, STOP_LOSS=0.12,
                 TRAIL_STOP=0.0, TIME_STOP_S=0, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.open + 300, 60120.0, CALM)               # enter Up at the 70c ask
            pos = ex.pos(MKT); n = int(pos.shares["up"]); avg = pos.cost["up"] / pos.shares["up"]
            assert n >= 1
            await eng.step(MKT.open + 303, 60120.0, CALM)               # take-profit bid goes up
            tp = eng.tp_orders["up"]; o = ex.orders[tp["oid"]]
            assert o["side"] == "down" and o["left"] == n and tp["price"] == MKT.floor_price(1 - avg - 0.10)
            assert o["strategy"].startswith("exit-take-profit")
            assert ex.window_spend(MKT) == sum(pos.cost.values())       # doesn't use the window budget
            fees_before = pos.fees
            await eng.step(MKT.open + 330, 60300.0, {"up": book(.84, .86), "down": book(.14, .16)})
            pos = ex.pos(MKT)
            assert pos.shares["down"] == n and pos.fees == fees_before   # closed as a maker: no new fee
            assert n - sum(pos.cost.values()) >= 0.10 * n - 1e-9         # at least +10c a contract locked
            assert not ex.orders and "up" not in eng.tp_orders
    asyncio.run(go())


def test_stop_loss_pulls_the_take_profit_bid_first():
    async def go():
        with cfg(ENTRY_STYLE="instant", ENABLE_EXITS=True, EXIT_MAKER_TP=True, TAKE_PROFIT=0.10, STOP_LOSS=0.12,
                 TRAIL_STOP=0.0, TIME_STOP_S=0, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.open + 300, 60120.0, CALM)
            n = int(ex.pos(MKT).shares["up"])
            await eng.step(MKT.open + 303, 60120.0, CALM)
            assert "up" in eng.tp_orders
            await eng.step(MKT.open + 310, 60000.0, {"up": book(.53, .55), "down": book(.45, .47)})
            pos = ex.pos(MKT)
            assert pos.shares["down"] == n and pos.fees > 0             # stop-loss took the ask
            assert not ex.orders                                         # and no take-profit bid left behind
    asyncio.run(go())


def test_late_favorite_gets_the_99c_take_profit_bid():
    async def go():
        with cfg(ENABLE_EXITS=True, EXIT_MAKER_TP=True, EXIT_LATE_FAV=False, TP_PRICE=0.99, **BASE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "up", 5, .88, "latefav", taker=False)
            await eng._manage_tp(MKT.close - 120, {"up": book(.88, .90), "down": book(.10, .12)}, 120)
            # held late favorite gets no +10¢ exit, but every setup now gets the 99¢ take-profit:
            # a 1¢ bid on the other side that closes it if its side reaches 99¢.
            assert len(ex.orders) == 1 and abs(eng.tp_orders["up"]["price"] - 0.01) < 1e-9
    asyncio.run(go())


def test_live_take_profit_bid_is_post_only_and_books_as_an_exit():
    from test_live import Env, run
    from bot.engine import Engine
    from bot.kalshi import OrderBook
    from bot.model import PriceSampler
    from bot.risk import RiskManager

    async def go():
        async with Env() as e:
            await e.ex.start()
            eng = Engine(e.ex, RiskManager(50), PriceSampler())
            eng.mkt = e.mkt
            e.ex.markets[e.mkt.ticker] = e.mkt
            e.ex._record_fill(e.mkt, "up", 4, 0.60, "momentum", taker=False)   # stand-in for an entry fill
            books = {"up": OrderBook(bids={0.59: 50}, asks={0.61: 50}), "down": OrderBook(bids={0.39: 50}, asks={0.41: 50})}
            with cfg(ENABLE_EXITS=True, EXIT_MAKER_TP=True, TAKE_PROFIT=0.10):
                await eng._manage_tp(e.mkt.close - 400, books, 400)
            rest = e.mock.resting()
            assert len(rest) == 1 and eng.tp_orders["up"]["price"] == 0.30
            assert rest[0].get("post_only", True)
            await e.sim("fill_resting")
            await e.ex.sync()
            pos = e.ex.pos(e.mkt)
            assert pos.shares["down"] == 4 and pos.fees == 0
            assert pos.side_strategy[("exit-take-profit:momentum", "down")] == 4
    run(go())
