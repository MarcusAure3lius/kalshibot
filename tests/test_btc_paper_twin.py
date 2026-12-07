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
