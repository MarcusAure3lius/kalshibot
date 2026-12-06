"""Mid Entry: 1 contract of the side priced 65-75c, under 5 minutes left, after 10s in range."""
import asyncio, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_discipline import MKT, book, cfg, _engine_at_minute5   # noqa: E402

ONLY_MID = dict(ENABLE_MIDFAV=True, ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=False, ENTRY_STYLE="instant",
                MIDFAV_START_S=300, MIDFAV_END_S=20, MIDFAV_MIN_PRICE=0.65, MIDFAV_MAX_PRICE=0.75,
                MIDFAV_CONFIRM_S=10, MIDFAV_CONTRACTS=1, MIDFAV_TAKE_PROFIT=0.95, BLACKOUTS="", ENABLE_EXITS=True, EXIT_MAKER_TP=True)
IN = {"up": book(.68, .70), "down": book(.30, .32)}        # Up 70c: in range
OUT = {"up": book(.76, .78), "down": book(.22, .24)}       # Up 78c: out of range


def test_buys_one_contract_after_10s_in_range_with_under_5_min_left():
    async def go():
        with cfg(**ONLY_MID):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 320, 60000.0, IN)          # 5:20 left: too early
            await eng.step(MKT.close - 290, 60000.0, IN)          # starts the 10s count
            assert ex.pos(MKT).shares["up"] == 0
            await eng.step(MKT.close - 279, 60000.0, IN)          # 11s in range
            pos = ex.pos(MKT)
            assert pos.shares["up"] == 1 and pos.shares["down"] == 0
            await eng.step(MKT.close - 200, 60000.0, IN)
            assert ex.pos(MKT).shares["up"] == 1                  # once per window
    asyncio.run(go())


def test_leaving_the_range_restarts_the_count():
    async def go():
        with cfg(**ONLY_MID):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 290, 60000.0, IN)
            await eng.step(MKT.close - 285, 60000.0, OUT)         # left the range after 5s
            await eng.step(MKT.close - 280, 60000.0, IN)          # back in: count starts over
            await eng.step(MKT.close - 275, 60000.0, IN)          # only 5s since re-entering
            assert ex.pos(MKT).shares["up"] == 0
            await eng.step(MKT.close - 269, 60000.0, IN)          # 11s
            assert ex.pos(MKT).shares["up"] == 1
    asyncio.run(go())


def test_works_for_down_and_ignores_model_volatility_spread_and_depth():
    async def go():
        with cfg(**dict(ONLY_MID, VOL_MIN_BP=99.0, MAX_SPREAD=0.0, MIN_DEPTH=10_000, TA_ENABLE=True)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            down = {"up": book(.27, .29), "down": book(.71, .73)}  # model sees BTC flat (~50%): doesn't matter
            await eng.step(MKT.close - 290, 60000.0, down)
            await eng.step(MKT.close - 279, 60000.0, down)
            assert ex.pos(MKT).shares["down"] == 1
    asyncio.run(go())


def test_patient_bid_is_canceled_if_price_leaves_range_and_never_pays_over_75c():
    async def go():
        with cfg(**dict(ONLY_MID, ENTRY_STYLE="patient", ENTRY_WAIT_S=10)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 290, 60000.0, {"up": book(.73, .75), "down": book(.25, .27)})
            await eng.step(MKT.close - 279, 60000.0, {"up": book(.73, .75), "down": book(.25, .27)})
            pe = eng.pending["midfav"]
            assert pe["shares"] == 1 and pe["price"] <= 0.75
            await eng.step(MKT.close - 277, 60000.0, OUT)          # price left the range
            assert "midfav" not in eng.pending and not ex.orders
    asyncio.run(go())


def test_held_to_settlement_and_shown_on_the_dashboard():
    async def go():
        with cfg(**ONLY_MID):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 290, 60000.0, IN)
            await eng.step(MKT.close - 279, 60000.0, IN)
            await eng.step(MKT.close - 270, 60000.0, {"up": book(.20, .22), "down": book(.78, .80)})   # crash
            assert ex.pos(MKT).shares["down"] == 0                    # no stop-loss
            rest = list(ex.orders.values())
            assert len(rest) == 1 and rest[0]["side"] == "down" and rest[0]["price"] == 0.05   # only the 95c take-profit bid
            card = next(c for c in eng.scan(MKT.close - 250, 60000.0, IN, True) if c["key"] == "midfav")
            assert card["name"] == "Mid Entry" and card["side"] == "up" and card["state"] == "in"
    asyncio.run(go())


async def _enter(eng):
    await eng.set_market(MKT)
    await eng.step(MKT.close - 290, 60000.0, IN)
    await eng.step(MKT.close - 279, 60000.0, IN)


def test_take_profit_at_95c_with_a_resting_bid_then_sits_out_the_window():
    async def go():
        with cfg(**dict(ONLY_MID, ENABLE_EXITS=False)):            # works even with Manage exits off
            ex, eng = _engine_at_minute5()
            await _enter(eng)
            await eng.step(MKT.close - 275, 60000.0, IN)          # take-profit bid goes up
            bid = next(iter(ex.orders.values()))
            assert bid["side"] == "down" and bid["price"] == 0.05
            await eng.step(MKT.close - 200, 60000.0, {"up": book(.95, .96), "down": book(.04, .05)})
            pos = ex.pos(MKT)
            entry_fee = pos.fees
            assert pos.shares["up"] == 1 and pos.shares["down"] == 1   # closed: $1 back at settlement either way
            assert abs(pos.cost["down"] - 0.05) < 1e-9                 # exit cost 5c, as a maker: no fee
            await eng.step(MKT.close - 150, 60000.0, IN)          # back in range: stays out
            await eng.step(MKT.close - 130, 60000.0, IN)
            assert ex.pos(MKT).shares["up"] == 1 and ex.pos(MKT).fees == entry_fee
    asyncio.run(go())


def test_take_profit_buys_the_ask_if_the_price_jumps_past_95c():
    async def go():
        with cfg(**ONLY_MID):
            ex, eng = _engine_at_minute5()
            await _enter(eng)                                      # no bid placed yet: jumps straight to 97c
            await eng.step(MKT.close - 278, 60000.0, {"up": book(.97, .98), "down": book(.02, .03)})
            pos = ex.pos(MKT)
            assert pos.shares["down"] == 1 and not ex.orders
    asyncio.run(go())


def test_take_profit_off_holds_to_the_end():
    async def go():
        with cfg(**dict(ONLY_MID, MIDFAV_TAKE_PROFIT=0.0)):
            ex, eng = _engine_at_minute5()
            await _enter(eng)
            await eng.step(MKT.close - 200, 60000.0, {"up": book(.97, .98), "down": book(.02, .03)})
            assert ex.pos(MKT).shares["down"] == 0 and not ex.orders
    asyncio.run(go())


def test_live_bid_filled_just_before_cancel_counts_and_blocks_a_second_buy():
    from test_live import Env, run
    from bot.engine import Engine
    from bot.model import PriceSampler
    from bot.risk import RiskManager
    from bot.strategies import TakerOrder

    async def go():
        async with Env() as e:
            await e.ex.start()
            eng = Engine(e.ex, RiskManager(50), PriceSampler())
            eng.mkt = e.mkt
            o = TakerOrder("midfav", "up", 1, 0.75, 0.70, 0.0, "test")
            await eng._place_patient(1000, o, 0.40, 1)
            await e.sim("fill_resting")                       # Kalshi fills it; the bot hasn't synced yet
            await eng._close_pending("midfav", 1003, "signal gone")
            pos = e.ex.pos(e.mkt)
            assert pos.shares["up"] == 1 and eng.setup_entries.get("midfav") == 1
            assert pos.side_strategy[("midfav", "up")] == 1     # credited to mid favorite, not "maker"
    run(go())


def test_late_favorite_after_a_closed_mid_favorite_gets_the_99c_take_profit():
    from bot.exits import entry_strategy

    async def go():
        with cfg(**dict(ONLY_MID, TP_PRICE=0.99)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            ex._record_fill(MKT, "down", 1, 0.70, "midfav", taker=False)
            ex._record_fill(MKT, "up", 1, 0.02, "exit-take-profit:midfav", taker=False)   # mid fav closed
            ex._record_fill(MKT, "down", 1, 0.93, "latefav", taker=False)                  # then late fav buys
            pos = ex.pos(MKT)
            assert entry_strategy(pos, "down") == "latefav"
            await eng._manage_tp(MKT.close - 40, {"up": book(.05, .07), "down": book(.93, .95)}, 40)
            # every setup now gets the 99¢ take-profit: a 1¢ bid on the up side closes the late
            # favorite if its (down) side reaches 99¢.
            assert len(ex.orders) == 1 and abs(eng.tp_orders["down"]["price"] - 0.01) < 1e-9
    asyncio.run(go())


# ---------- optional confidence checks (MIDFAV_CONFIDENCE) ----------
CONF = dict(ONLY_MID, MIDFAV_CONFIDENCE=True, MIDFAV_RISE_MIN=0.01, MIDFAV_MAX_VOL_BP=1.0)
LOW = {"up": book(.58, .60), "down": book(.40, .42)}       # Up 60c a minute earlier
HIGH = {"up": book(.80, .82), "down": book(.18, .20)}      # Up 82c a minute earlier


def _fill_btc(eng, t0, t1, step_bp=0.0):
    """1-second BTC prices from t0 to t1. step_bp: size of an up/down zigzag every minute."""
    import math
    p = 60000.0
    for t in range(int(t0), int(t1) + 1):
        if step_bp and t % 60 == 0:
            p *= math.exp((1 if (t // 60) % 2 else -1) * step_bp / 1e4)
        eng.sampler.add(p, now=t)


def _run(before, wild=0.0):
    """Mid Entry with confidence on: Up priced `before` a minute ago, 70c now."""
    async def go():
        with cfg(**CONF):
            ex, eng = _engine_at_minute5()
            _fill_btc(eng, MKT.close - 1900, MKT.close - 270, wild)
            await eng.set_market(MKT)
            await eng.step(MKT.close - 350, 60000.0, before)
            await eng.step(MKT.close - 345, 60000.0, before)
            await eng.step(MKT.close - 290, 60000.0, IN)
            await eng.step(MKT.close - 279, 60000.0, IN)
            return ex.pos(MKT).shares["up"], eng
    return asyncio.run(go())


def test_confidence_buys_when_price_rose_into_range_and_btc_is_calm():
    n, eng = _run(LOW)
    assert n == 1
    card = next(c for c in eng.setups if c["key"] == "midfav") if eng.setups else None
    assert card is None or any("rose" in x["label"] for x in card["checks"])


def test_confidence_skips_a_side_that_fell_into_range():
    n, _ = _run(HIGH)
    assert n == 0


def test_confidence_skips_when_btc_is_wild():
    n, _ = _run(LOW, wild=20.0)          # 20 bp a minute = about 2.6 bp/s
    assert n == 0


def test_confidence_skips_without_a_minute_of_price_history():
    async def go():
        with cfg(**CONF):
            ex, eng = _engine_at_minute5()
            _fill_btc(eng, MKT.close - 1900, MKT.close - 270)
            await eng.set_market(MKT)
            await eng.step(MKT.close - 290, 60000.0, IN)          # bot just started watching
            await eng.step(MKT.close - 279, 60000.0, IN)
            assert ex.pos(MKT).shares["up"] == 0
    asyncio.run(go())


def test_confidence_off_by_default():
    import config
    assert config.DEFAULTS["MIDFAV_CONFIDENCE"] is False


def test_sigma_minutes_ignores_second_to_second_noise():
    from bot.model import PriceSampler
    s = PriceSampler()
    for t in range(0, 1800):
        s.add(60000.0 * (1.0005 if t % 2 else 1.0), now=t)   # 5 bp flicker every second, flat each minute
    assert s.sigma() > 1e-5 and s.sigma_minutes(1799) < 1e-6


def test_confidence_checks_show_on_the_mid_favorite_card():
    async def go():
        with cfg(**CONF):
            ex, eng = _engine_at_minute5()
            _fill_btc(eng, MKT.close - 1900, MKT.close - 270)
            await eng.set_market(MKT)
            await eng.step(MKT.close - 350, 60000.0, LOW)
            await eng.step(MKT.close - 290, 60000.0, IN)
            cards = eng.scan(MKT.close - 290, 60000.0, IN, True)
            mid = next(c for c in cards if c["key"] == "midfav")
            labels = {x["label"]: (x["ok"], x["val"]) for x in mid["checks"]}
            rose = next(v for k, v in labels.items() if k.startswith("Price rose"))
            calm = next(v for k, v in labels.items() if k.startswith("BTC calm"))
            assert rose == (True, "+10.0¢") and calm[0] is True
    asyncio.run(go())


def test_midfav_size_pct_buys_a_share_of_the_account():
    async def go():
        with cfg(**dict(ONLY_MID, ONE_CONTRACT_ONLY=False, MIDFAV_SIZE_PCT=0.15, MAX_WINDOW_PCT=0.25,
                        LIVE_BANKROLL_USD=100.0, MIN_ONE_CONTRACT=True)):
            ex, eng = _engine_at_minute5()
            ex.balance = 100.0
            await eng.set_market(MKT)
            await eng.step(MKT.close - 290, 60000.0, IN)
            await eng.step(MKT.close - 279, 60000.0, IN)
            n = ex.pos(MKT).shares["up"]
            # 15% of 100 = $15; at ~70¢ that's well over 1 contract and more than the fixed-1 default
            assert n > 1
    asyncio.run(go())


def test_midfav_size_pct_zero_keeps_fixed_contracts():
    import config
    assert config.DEFAULTS["MIDFAV_SIZE_PCT"] == 0.0        # off by default: unchanged behavior
