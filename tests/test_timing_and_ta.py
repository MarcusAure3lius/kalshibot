"""Minute-10 entry floor, wider momentum price band, 10s hold, and the technical-analysis filter."""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_discipline import MKT, book, cfg, _engine_at_minute5   # noqa: E402
from bot import ta                                               # noqa: E402
from bot.model import PriceSampler                               # noqa: E402

NEW = dict(EARLIEST_ENTRY_MIN=10, MOM_START_MIN=10, MOM_END_MIN=14, MOM_MIN_PRICE=0.50, MOM_MAX_PRICE=0.95,
           MOM_CONFIRM_S=10, ENTRY_STYLE="instant", ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, BLACKOUTS="",
           VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False)


def _flat_engine():
    ex, eng = _engine_at_minute5()
    for t in range(MKT.open + 130, MKT.close):                   # flat BTC all window: no TA trigger
        eng.sampler.add(60000.0, now=t - 600)
    return ex, eng


def test_nothing_bought_before_minute_10_even_when_a_setup_fires():
    async def go():
        with cfg(**dict(NEW, MOM_START_MIN=3, TA_ENABLE=False)):     # momentum itself would allow minute 5
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            calm = {"up": book(.67, .70), "down": book(.30, .33)}
            for t in (300, 311, 330):
                await eng.step(MKT.open + t, 60120.0, calm)
            assert ex.pos(MKT).shares["up"] == 0 and "minute 10" in eng.entry_note
    asyncio.run(go())


def test_momentum_buys_after_minute_10_with_a_10s_hold_at_a_price_outside_the_old_band():
    async def go():
        with cfg(**dict(NEW, TA_ENABLE=False)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            pricey = {"up": book(.86, .88), "down": book(.12, .14)}    # 88c: old 55-80c band said no
            await eng.step(MKT.open + 610, 60150.0, pricey)
            assert ex.pos(MKT).shares["up"] == 0                       # signal seen, holding
            await eng.step(MKT.open + 621, 60150.0, pricey)            # held 11s
            assert ex.pos(MKT).shares["up"] >= 1
    asyncio.run(go())


def test_rsi_and_run_readings():
    assert ta.rsi([1, 2, 3, 4]) == 100 and ta.rsi([4, 3, 2, 1]) == 0 and ta.rsi([1, 2, 1, 2, 1]) == 50
    s = PriceSampler(); s.seed_vol(4e-5)
    for i in range(900):
        s.add(60000.0 * (1 + 0.00002 * max(0, i - 600)), now=1000 + i)   # flat, then a 5-minute pump
    snap = ta.snapshot(s, 1899, 60000.0 * (1 + 0.00002 * 299), 4e-5)
    assert snap["run_z"] > 2.5 and snap["rsi"] > 75
    with cfg(TA_ENABLE=True, TA_MAX_RUN_Z=2.5, TA_RSI_LIMIT=75):
        assert ta.overextended("up", snap) and ta.overextended("down", snap) is None   # only fades the run
    with cfg(TA_ENABLE=False):
        assert ta.overextended("up", snap) is None


def test_momentum_skips_buying_into_a_big_pump():
    async def go():
        with cfg(**dict(NEW, TA_ENABLE=True, TA_MAX_RUN_Z=2.5, TA_RSI_LIMIT=0, MOM_SPIKE_Z=99)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            s = eng.sampler
            for t in range(MKT.open + 130, MKT.open + 600):            # +0.6% over 5 minutes: about 3.5 sigma
                s.add(60000.0 * (1 + 0.006 * max(0, t - MKT.open - 300) / 300), now=t)
            up = {"up": book(.86, .88), "down": book(.12, .14)}
            for t in (600, 612, 625):
                await eng.step(MKT.open + t, 60360.0, up)
            assert ex.pos(MKT).shares["up"] == 0
            card = next(c for c in eng.scan(MKT.open + 625, 60360.0, up, True) if c["key"] == "momentum")
            row = next(r for r in card["checks"] if "overextended" in r["label"])
            assert not row["ok"] and "run" in row["val"]
    asyncio.run(go())


def test_lighter_value_and_trend_checks():
    from bot import strategies
    books = {"up": book(.80, .81), "down": book(.19, .20)}
    with cfg(MOM_START_MIN=3, MOM_END_MIN=14, MOM_MIN_PRICE=0.5, MOM_MAX_PRICE=0.95, MOM_Z=0.8,
             MOM_MIN_EDGE=0.01, MOM_MAX_AGAINST_Z=0.5):
        # model 83.5%, ask 81c, fee 1.08c: value +1.4c passes at 1c (failed at 2c)
        assert strategies.momentum(.835, books, MKT, 300, trend_z=-0.4)          # small move against: OK
        assert not strategies.momentum(.835, books, MKT, 300, trend_z=-0.6)      # bigger move against: no
    with cfg(MOM_START_MIN=3, MOM_END_MIN=14, MOM_MIN_PRICE=0.5, MOM_MAX_PRICE=0.95, MOM_Z=0.8,
             MOM_MIN_EDGE=0.02, MOM_MAX_AGAINST_Z=0.0):
        assert not strategies.momentum(.835, books, MKT, 300, trend_z=0.1)       # old 2c rule blocks it
        assert not strategies.momentum(.86, books, MKT, 300, trend_z=-0.1)       # old trend rule blocks it


def test_calibration_survives_a_restart_and_cards_say_when_calibrating():
    import asyncio, json, os, tempfile, time
    import config
    from bot.feeds import CompositeFeed
    config.CALIBRATION_FILE = os.path.join(tempfile.mkdtemp(), "calibration.json")
    f = CompositeFeed()
    assert not f.calibrated
    f.learn_basis(60010.0, 60004.0)                     # gap +6
    again = CompositeFeed()                              # a restart
    assert again.calibrated and again.restored and abs(again.basis - 6.0) < 1e-9
    json.dump({"history": [6.0], "saved": time.time() - 3 * 3600}, open(config.CALIBRATION_FILE, "w"))
    assert not CompositeFeed().calibrated                # too old: measure again

    async def go():
        with cfg(**dict(NEW, TA_ENABLE=False)):
            ex, eng = _engine_at_minute5()
            eng.feed.calibrated = False
            await eng.set_market(MKT)
            pricey = {"up": book(.86, .88), "down": book(.12, .14)}
            await eng.step(MKT.open + 610, 60150.0, pricey)
            card = next(c for c in eng.scan(MKT.open + 640, 60150.0, pricey, True) if c["key"] == "momentum")
            assert card["state"] != "go" and "calibrating" in card["detail"]
    asyncio.run(go())
