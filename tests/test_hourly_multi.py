"""Hourly ladder draft (paper only): buys across different strikes, never the same strike twice,
respects the gap, budget and falling check, settles per hour into the vault, never writes to Kalshi."""
import asyncio, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import cfg                                  # noqa: E402
from hourly_fixtures import FakeKalshi, mk, CLOSE, ISO               # noqa: E402
from bot.fees import FeeSchedule                                 # noqa: E402
from bot import hourly_multi as hm                               # noqa: E402

BASE = dict(MAX_BUY_PRICE=0, ENABLE_HOURLY_MULTI=True, HM_PAPER_BALANCE=100.0, HM_HIGH_ON=True, HM_HIGH_START_MIN=10,
            HM_HIGH_MIN=0.90, HM_HIGH_MAX=0.97, HM_HIGH_TARGET=0.94, HM_TOP_ON=False, HM_MID_ON=False,
            HM_END_S=60, HM_GAP_S=60, HM_CONFIRM_S=5, HM_WAIT_S=30, HM_MAX_SPREAD=0.02, HM_MAX_DROP=0.03,
            HM_DROP_LOOKBACK_S=60, HM_MAX_BUYS=10, HM_HOUR_BUDGET_PCT=0.25, HM_CONTRACTS=1, HM_MIN_ONE=True,
            HM_LOCK_SCAN=False, HM_LOCK_MIN_EDGE=0.01, HM_ENTRY="bid", HM_SIZE_PCT=0.0)

LADDER = [mk(58800, 0.40, 0.42), mk(58600, 0.84, 0.86), mk(58500, 0.92, 0.93, 5000),
          mk(58400, 0.94, 0.95), mk(58300, 0.96, 0.97)]


def _bot():
    d = tempfile.mkdtemp()
    config.HM_STATE_FILE = os.path.join(d, "hm.json")
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    config.VAULT_FILE = os.path.join(d, "vault.json")
    ev = []
    return hm.HourlyMulti(lambda k, t, **kw: ev.append((k, t))), ev


def _fill(k, ticker, yes_price):
    k.trades.append({"ticker": ticker, "taker_side": "no", "yes_price_dollars": f"{yes_price:.4f}",
                     "no_price_dollars": f"{1 - yes_price:.4f}", "count_fp": "50", "created_time": ISO,
                     "trade_id": f"t{len(k.trades)}"})


def test_choose_picks_closest_in_band_and_skips_held_and_falling():
    with cfg(**BASE):
        leg = hm.legs()[0]
        p, _ = hm.choose(LADDER, leg, 300, set(), {}, 0)
        assert p[0]["floor_strike"] == 58499.99 and p[3] == 0.93                 # 1c from 94c, busier strike wins the tie
        p, _ = hm.choose(LADDER, leg, 300, {p[0]["ticker"]}, {}, 0)
        assert p[3] == 0.95                                                      # next strike, not the held one
        assert hm.choose(LADDER, leg, 15 * 60, set(), {}, 0)[0] is None         # too early
        hist = {LADDER[3]["ticker"]: [(0, "up", 0.99), (100, "up", 0.95)]}
        p, _ = hm.choose([LADDER[3]], leg, 300, set(), hist, 100)
        assert p is None                                                         # fell 4c in the last minute


def test_buys_different_strikes_with_a_gap_and_never_writes():
    async def go():
        with cfg(**BASE):
            h, _ = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t0 = CLOSE - 600
            await h.step(k, fees, t0)
            await h.step(k, fees, t0 + 6)
            assert len(h.pending) == 1 and k.writes == 0
            first = next(iter(h.pending.values()))
            _fill(k, first["ticker"], first["price"] - 0.01)
            await h.step(k, fees, t0 + 8)
            assert not h.pending and h.buys["KXBTCD-30MAR1717"] == 1
            await h.step(k, fees, t0 + 30)
            assert not h.pending                                                 # gap not over yet
            await h.step(k, fees, t0 + 70)
            await h.step(k, fees, t0 + 76)
            assert len(h.pending) == 1
            second = next(iter(h.pending.values()))
            assert second["ticker"] != first["ticker"] and k.writes == 0         # a different strike
    asyncio.run(go())


def test_hour_budget_caps_the_rungs():
    async def go():
        with cfg(**dict(BASE, HM_HOUR_BUDGET_PCT=0.02, HM_GAP_S=1)):         # $2 of $100: two rungs max
            h, _ = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t = CLOSE - 600
            for i in range(12):
                await h.step(k, fees, t + i * 6)
                for pe in list(h.pending.values()):
                    _fill(k, pe["ticker"], pe["price"] - 0.01)
            assert h.buys["KXBTCD-30MAR1717"] <= 2
            assert h.view["legs"][0]["why"] in ("hourly budget used", "the strikes in the band are already held")
    asyncio.run(go())


def test_settles_per_hour_and_vault_takes_half_the_net():
    async def go():
        with cfg(**dict(BASE, HM_GAP_S=1)):
            h, ev = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t = CLOSE - 600
            for i in range(8):
                await h.step(k, fees, t + i * 6)
                for pe in list(h.pending.values()):
                    _fill(k, pe["ticker"], pe["price"] - 0.01)
            n = h.buys["KXBTCD-30MAR1717"]
            assert n >= 2
            cost = sum(sum(p.cost.values()) for p in h.ex.positions.values())
            k.result_ = "up"                                                     # every favorite here is Yes
            await h.step(k, fees, CLOSE + 10)
            st = h.state()
            net = n - cost
            assert st["open"] == 0 and abs(st["pnl"] - net) < 1e-6
            assert abs(st["vault"] - round(net * config.VAULT_SHARE, 2)) < 0.011
            assert any("hour KXBTCD-30MAR1717 done" in t for _, t in ev) and k.writes == 0
    asyncio.run(go())


def test_off_switch_and_paper_only():
    import importlib
    assert config.DEFAULTS["ENABLE_HOURLY_MULTI"] is True          # on, but paper money only
    from bot.exchange import KalshiExchange, PaperExchange
    with cfg(**dict(BASE, ENABLE_HOURLY_MULTI=False)):
        h, _ = _bot()
        k = FakeKalshi(list(LADDER))
        asyncio.run(h.step(k, FeeSchedule(), CLOSE - 300))
        assert h.view["status"] == "off" and not h.pending and k.writes == 0
    assert isinstance(h.ex, PaperExchange) and not isinstance(h.ex, KalshiExchange)
    assert h.ex.mode_name() == "hourly-multi-paper"


def test_ask_entry_sizes_by_balance_and_stops_at_the_hour_budget():
    async def go():
        with cfg(**dict(BASE, ONE_CONTRACT_ONLY=False, HM_ENTRY="ask", HM_SIZE_PCT=0.10, HM_HOUR_BUDGET_PCT=0.50, HM_GAP_S=1)):
            h, ev = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t = CLOSE - 300
            await h.step(k, fees, t)
            await h.step(k, fees, t + 6)
            pos = [p for p in h.ex.positions.values() if p.shares["up"] > 0]
            assert len(pos) == 1 and pos[0].shares["up"] == 10 and not h.pending      # $10 / (93c + fee) = 10
            assert k.writes == 0 and any("at the ask" in x for _, x in ev)
            for i in range(2, 12):
                await h.step(k, fees, t + i * 6)
            committed = h._committed("KXBTCD-30MAR1717")
            assert committed <= 0.50 * (h.ex.balance + committed) + 1e-6                 # never past half the account
            assert h.buys["KXBTCD-30MAR1717"] == 3                                      # three strikes in the band
    asyncio.run(go())


def test_ask_entry_never_pays_over_the_leg_max():
    async def go():
        with cfg(**dict(BASE, ONE_CONTRACT_ONLY=False, HM_ENTRY="ask", HM_SIZE_PCT=0.10, HM_HIGH_MAX=0.94, HM_HIGH_TARGET=0.94)):
            h, _ = _bot()
            k = FakeKalshi([mk(58500, 0.92, 0.94)])
            fees = FeeSchedule()
            await h.step(k, fees, CLOSE - 300)
            k.markets = [mk(58500, 0.93, 0.94)]
            orig = k.books
            async def pricier(tk):
                b = await orig(tk)
                b["up"].asks = {0.96: 100}                                              # ask jumped past the max
                return b
            k.books = pricier
            await h.step(k, fees, CLOSE - 294)
            assert not any(p.shares["up"] for p in h.ex.positions.values())
    asyncio.run(go())


def test_bid_then_ask_takes_the_ask_when_the_bid_does_not_fill():
    async def go():
        with cfg(**dict(BASE, ONE_CONTRACT_ONLY=False, HM_ENTRY="bid_then_ask", HM_SIZE_PCT=0.0, HM_CONTRACTS=2, HM_WAIT_S=10)):
            h, _ = _bot()
            k = FakeKalshi(list(LADDER))
            fees = FeeSchedule()
            t = CLOSE - 300
            await h.step(k, fees, t)
            await h.step(k, fees, t + 6)
            pe = next(iter(h.pending.values()))
            await h.step(k, fees, t + 20)                                                # no trades: bid times out
            mkt = h.markets[pe["ticker"]]
            assert h.ex.pos(mkt).shares["up"] == 2 and h.buys["KXBTCD-30MAR1717"] == 1 and k.writes == 0
    asyncio.run(go())
