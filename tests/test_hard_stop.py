"""Hard stop: close any position the moment its side is worth under HARD_STOP_PRICE."""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_discipline import MKT, book, cfg, _engine_at_minute5   # noqa: E402

OFF = dict(ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=False, ENABLE_MIDFAV=False, ENABLE_EXITS=False,
           HARD_STOP_PRICE=0.10, BLACKOUTS="")


def test_hard_stop_closes_below_10c_with_exits_off_even_in_the_last_seconds():
    async def go():
        with cfg(**OFF):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "up", 1, 0.70, "latefav", taker=False)
            await eng.step(MKT.close - 15, 60000.0, {"up": book(.10, .12), "down": book(.88, .90)})   # Up worth 10c
            assert ex.pos(MKT).shares["down"] == 0                       # not below 10c yet
            await eng.step(MKT.close - 12, 60000.0, {"up": book(.07, .09), "down": book(.91, .93)})   # Up worth 7c
            pos = ex.pos(MKT)
            assert pos.shares["down"] == 1                               # closed: bought Down at the ask
            assert pos.side_strategy[("exit-hard-stop:latefav", "down")] == 1
            await eng.step(MKT.close - 8, 60000.0, {"up": book(.02, .04), "down": book(.96, .98)})
            assert ex.pos(MKT).shares["down"] == 1                       # only once
    asyncio.run(go())


def test_hard_stop_pulls_the_take_profit_bid_first_and_can_be_turned_off():
    async def go():
        with cfg(**dict(OFF, ENABLE_MIDFAV=True, MIDFAV_TAKE_PROFIT=0.98)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "up", 1, 0.70, "midfav", taker=False)
            await eng.step(MKT.close - 200, 60000.0, {"up": book(.68, .70), "down": book(.30, .32)})
            assert len(ex.orders) == 1                                   # 2c take-profit bid resting
            await eng.step(MKT.close - 150, 60000.0, {"up": book(.05, .07), "down": book(.93, .95)})
            pos = ex.pos(MKT)
            assert pos.shares["down"] == 1 and not ex.orders              # closed once, bid gone
        with cfg(**dict(OFF, HARD_STOP_PRICE=0.0)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "up", 1, 0.70, "latefav", taker=False)
            await eng.step(MKT.close - 30, 60000.0, {"up": book(.01, .02), "down": book(.98, .99)})
            assert ex.pos(MKT).shares["down"] == 0                       # off: held to settlement
    asyncio.run(go())


def test_early_scalper_is_never_hard_stopped():
    async def go():
        with cfg(**dict(OFF, ENABLE_SCALPER=True, ES_TAKE_PROFIT=0)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "up", 1, 0.28, "scalper", taker=True)
            await eng.step(MKT.close - 300, 60000.0, {"up": book(.03, .05), "down": book(.95, .97)})   # Up worth 5c, under 10c
            assert ex.pos(MKT).shares["down"] == 0                       # held, not stopped
    asyncio.run(go())
