import asyncio
import os
import tempfile

import config
from bot.engine import Engine
from bot.exchange import PaperExchange
from bot.risk import RiskManager
from bot.discipline import Discipline
from bot.journal import Journal
from bot.model import PriceSampler
from tests.test_coins15 import cfg


def _eng(live, twin=False):
    config.HISTORY_DIR = tempfile.mkdtemp()
    ex = PaperExchange(lambda *a, **k: None)
    ex.live = live
    quiet = lambda *a, **k: None
    e = Engine(ex, RiskManager(100.0, quiet), PriceSampler(halflife_s=60), None, quiet, rules=Discipline(quiet),
               journal=Journal(path=os.devnull, load_history=False))
    e.twin = twin
    return e


def test_paper_switch_moves_a_setup_to_the_twin_only_while_live():
    with cfg(MOMENTUM_PAPER=True, LATEFAV_PAPER=False):
        main_live, twin = _eng(True), _eng(False, twin=True)
        assert not main_live._runs("momentum") and twin._runs("momentum")      # on paper: twin trades it
        assert main_live._runs("latefav") and not twin._runs("latefav")        # still real: main trades it
        assert _eng(False)._runs("momentum")                                   # in paper mode main runs everything


def test_card_reports_the_paper_flag_and_the_twins_state():
    with cfg(MIDFAV_PAPER=True):
        main, twin = _eng(True), _eng(False, twin=True)
        main.partner = twin
        assert main.paper_flag("midfav") and not main.paper_flag("momentum")
        assert main._owner("midfav") is twin and main._owner("momentum") is main
        assert _eng(False)._owner("midfav") is not twin                       # paper mode: no twin


def test_defaults_keep_every_btc_setup_real():
    for k in ("MOMENTUM_PAPER", "LATEFAV_PAPER", "MIDFAV_PAPER", "FORCED_PAPER"):
        assert config.DEFAULTS[k] is False


def test_twin_buys_a_paper_setup_while_the_live_main_engine_stands_aside():
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from test_discipline import MKT, book, cfg as dcfg, _engine_at_minute5
    from test_midfav import ONLY_MID, IN

    async def go():
        with dcfg(**dict(ONLY_MID, MIDFAV_PAPER=True)):
            main_ex, main = _engine_at_minute5()
            main_ex.live = True                                     # the bot is Started live
            twin_ex, twin = _engine_at_minute5()
            twin.twin = True
            for e in (main, twin):
                await e.set_market(MKT)
            for left in (290, 279):
                await main.step(MKT.close - left, 60000.0, IN)
                await twin.step(MKT.close - left, 60000.0, IN)
            assert main_ex.pos(MKT).shares["up"] == 0               # real engine didn't buy it
            assert twin_ex.pos(MKT).shares["up"] == 1               # the paper twin did
        with dcfg(**dict(ONLY_MID, MIDFAV_PAPER=False)):
            main_ex, main = _engine_at_minute5()
            main_ex.live = True
            twin_ex, twin = _engine_at_minute5()
            twin.twin = True
            for e in (main, twin):
                await e.set_market(MKT)
            for left in (290, 279):
                await main.step(MKT.close - left, 60000.0, IN)
                await twin.step(MKT.close - left, 60000.0, IN)
            assert main_ex.pos(MKT).shares["up"] == 1 and twin_ex.pos(MKT).shares["up"] == 0
    asyncio.run(go())


SCALP = dict(ENABLE_SCALPER=True, SCALPER_PAPER=False, ENABLE_MIDFAV=False, ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=False,
             ENABLE_FORCED=False, ENTRY_STYLE="instant", BLACKOUTS="", VOL_MIN_BP=0.0, MIN_DEPTH=1, EARLIEST_ENTRY_MIN=3,
             ES_MAX_PRICE=0.30, ES_MIN_PRICE=0.25, ES_MIN_LEFT_S=720, ES_TAKE_PROFIT=0.15, TP_PRICE=0.99,
             ENABLE_EXITS=True, EXIT_MAKER_TP=True)


def test_early_scalper_buys_a_side_that_fell_to_30c_early_and_sells_15c_higher():
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from test_discipline import MKT, book, cfg as dcfg, _engine_at_minute5

    async def go():
        with dcfg(**SCALP):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            calm = {"up": book(.58, .60), "down": book(.38, .40)}
            fell = {"up": book(.68, .70), "down": book(.28, .30)}                 # Down fell to 30c
            await eng.step(MKT.close - 800, 60000.0, calm)                       # 13+ min left: nothing at 40c
            assert ex.pos(MKT).shares["down"] == 0
            await eng.step(MKT.close - 790, 60000.0, fell)                       # early (before minute 3): it buys
            pos = ex.pos(MKT)
            assert pos.shares["down"] == 1 and pos.shares["up"] == 0
            avg = pos.cost["down"] / pos.shares["down"]
            await eng.step(MKT.close - 780, 60000.0, fell)
            tp = [o for o in ex.orders.values() if o["side"] == "up"]
            assert len(tp) == 1 and abs(tp[0]["price"] - eng.mkt.floor_price(1 - avg - 0.15 + 1e-9)) < 1e-9   # rests the sell
            up_now = {"up": book(.51, .53), "down": book(.47, .49)}              # Down is up ~15c: the sell fills
            await eng.step(MKT.close - 770, 60000.0, up_now)
            pos = ex.pos(MKT)
            assert pos.shares["up"] == 1 and pos.shares["down"] == 1             # closed out (paired), not held to the end
            assert eng.setup_entries.get("scalper") == 1
    asyncio.run(go())


def test_early_scalper_waits_when_there_is_too_little_time_or_the_price_is_wrong():
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from test_discipline import MKT, book, cfg as dcfg, _engine_at_minute5

    async def go():
        with dcfg(**SCALP):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 600, 60000.0, {"up": book(.68, .70), "down": book(.28, .30)})   # 10 min left
            await eng.step(MKT.close - 790, 60000.0, {"up": book(.88, .90), "down": book(.08, .10)})   # crashed past 25c
            await eng.step(MKT.close - 790, 60000.0, {"up": book(.58, .60), "down": book(.38, .40)})   # not at 30c yet
            assert ex.pos(MKT).shares["down"] == 0 and ex.pos(MKT).shares["up"] == 0
        with dcfg(**dict(SCALP, ENABLE_SCALPER=False)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 790, 60000.0, {"up": book(.68, .70), "down": book(.28, .30)})
            assert ex.pos(MKT).shares["down"] == 0                               # off by default
    asyncio.run(go())


def test_early_scalper_is_off_and_on_paper_by_default():
    assert config.DEFAULTS["ENABLE_SCALPER"] is False and config.DEFAULTS["SCALPER_PAPER"] is True
