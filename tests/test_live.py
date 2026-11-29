"""Live-trading tests against the simulated Kalshi in mock_kalshi.py.   python -m pytest -q"""
import asyncio
import os
import sys
import tempfile

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
PORT = 8899
os.environ["KALBOT_API_BASE"] = f"http://127.0.0.1:{PORT}/trade-api/v2"

import config                                    # noqa: E402
from bot.exchange import KalshiExchange          # noqa: E402
from bot.kalshi import KalshiClient, KalshiError, friendly, new_client_id   # noqa: E402
from bot.strategies import TakerOrder            # noqa: E402
from mock_kalshi import MockKalshi               # noqa: E402

config.TRADE_LOG = os.path.join(tempfile.gettempdir(), "kalbot_live_test.csv")
config.MODE = "live"


def run(coro):
    return asyncio.run(coro)


class Env:
    """Starts the simulated Kalshi and a signed client. `funded` puts $50 on the crypto shard."""

    def __init__(self, funded=True, wrong_key=False):
        self.funded, self.wrong_key = funded, wrong_key

    async def __aenter__(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        signer = rsa.generate_private_key(public_exponent=65537, key_size=2048) if self.wrong_key else key
        self.key_path = os.path.join(tempfile.mkdtemp(), "k.pem")
        with open(self.key_path, "wb") as f:
            f.write(signer.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
        self.mock = MockKalshi(key.public_key())
        if self.funded:
            self.mock.shards = {0: 50.0, 2: 50.0}
        self.runner = web.AppRunner(self.mock.app())
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", PORT).start()
        self.session = aiohttp.ClientSession()
        self.client = KalshiClient(self.session, "live", "test-key", self.key_path)
        self.events, self.halts = [], []
        self.ex = KalshiExchange(lambda k, t, **d: self.events.append((k, t)), self.client, self.halts.append)
        self.mkt = await self.client.current_market(await self.client.fees())
        return self

    async def __aexit__(self, *a):
        await self.session.close()
        await self.runner.cleanup()

    async def sim(self, path, body=None):
        async with self.session.post(f"http://127.0.0.1:{PORT}/_sim/{path}", json=body or {}) as r:
            return await r.json()


def test_market_parsed_with_shard_and_grid():
    async def go():
        async with Env() as e:
            assert e.mkt.exchange_index == 2 and e.mkt.strike == 59000.0
            assert e.mkt.on_grid(0.45) and not e.mkt.on_grid(0.455) and e.mkt.on_grid(0.055)
    run(go())


def test_bad_key_is_rejected_with_plain_message():
    async def go():
        async with Env(wrong_key=True) as e:
            try:
                await e.client.balance_info()
                assert False, "should have failed"
            except KalshiError as err:
                assert err.code == "unauthorized" and "API key" in friendly(err)
    run(go())


def test_start_needs_crypto_shard_funds_and_transfer_fixes_it():
    async def go():
        async with Env(funded=False) as e:
            try:
                await e.ex.start()
                assert False
            except RuntimeError as err:
                assert "move funds" in str(err).lower()
            await e.client.transfer_to_shard(40, 2)
            await e.ex.start()
            assert e.mock.shards[2] == 40 and abs(e.ex.balance - 40) < 1e-9   # min(cash, bankroll 50)
    run(go())


def test_maker_bids_fill_pair_and_settle():
    async def go():
        async with Env() as e:
            await e.ex.start()
            a = await e.ex.place_bid(e.mkt, "up", 0.40, 10)
            b = await e.ex.place_bid(e.mkt, "down", 0.50, 10)          # = YES ask at 0.50
            assert a and b
            rest = e.mock.resting()
            assert len(rest) == 2 and {o["book_side"] for o in rest} == {"bid", "ask"}
            assert all(o["client_order_id"].startswith("kalbot-") and o["order_group_id"] for o in rest)
            assert all(o["expiration_time"] and o["expiration_time"] <= e.mkt.close for o in rest)
            ask = next(o for o in rest if o["book_side"] == "ask")
            assert abs(ask["yes_price"] - 0.50) < 1e-9
            await e.sim("fill_resting")
            await e.ex.sync()
            pos = e.ex.pos(e.mkt)
            assert pos.shares == {"up": 10, "down": 10}
            assert abs(pos.cost["up"] - 4.0) < 1e-9 and abs(pos.cost["down"] - 5.0) < 1e-9 and pos.fees == 0
            await e.ex.sync()                                               # no double booking
            assert e.ex.pos(e.mkt).shares == {"up": 10, "down": 10}
            pnl = await e.ex.settle(e.mkt, "down")
            assert abs(pnl - 1.0) < 1e-9
    run(go())


def test_post_only_cross_is_skipped_quietly():
    async def go():
        async with Env() as e:
            await e.ex.start()
            assert await e.ex.place_bid(e.mkt, "up", 0.47, 10) is None       # YES ask is 0.47
            assert not e.mock.resting() and not [x for x in e.events if x[0] == "warn"]
    run(go())


def test_taker_books_real_price_and_fee_exactly_once():
    async def go():
        async with Env() as e:
            await e.ex.start()
            got = await e.ex.buy_taker(e.mkt, TakerOrder("lag", "up", 5, 0.48, 0.48, 0.05, "t"), None)
            assert got == 5
            pos = e.ex.pos(e.mkt)
            fee = round(0.07 * 5 * 0.47 * 0.53, 4)
            assert abs(pos.cost["up"] - (5 * 0.47 + fee)) < 1e-6
            await e.ex.sync()
            assert e.ex.pos(e.mkt).shares["up"] == 5
            got = await e.ex.buy_taker(e.mkt, TakerOrder("lag", "down", 3, 0.56, 0.56, 0.05, "t"), None)
            assert got == 3 and abs(e.ex.pos(e.mkt).cost["down"] - (3 * 0.55 + round(0.07 * 3 * 0.45 * 0.55, 4))) < 1e-4
    run(go())


def test_timeout_after_accept_is_reconciled_not_resent():
    async def go():
        async with Env() as e:
            await e.ex.start()
            await e.sim("fail_next", {"status": 503})
            oid = await e.ex.place_bid(e.mkt, "up", 0.40, 10)
            assert oid is not None and len(e.mock.resting()) == 1           # found it, didn't double-place
            await e.sim("fail_next", {"status": 504})
            got = await e.ex.buy_taker(e.mkt, TakerOrder("lag", "up", 2, 0.48, 0.48, 0.05, "t"), None)
            assert got == 0                                                  # unknown, not booked yet
            await e.ex.sync()
            assert e.ex.pos(e.mkt).shares["up"] == 2                         # booked from fill history
    run(go())


def test_cancel_all_cancels_only_bot_orders_including_orphans():
    async def go():
        async with Env() as e:
            await e.client.place(e.mkt, "up", 0.30, 1, "good_till_canceled", post_only=True,
                                 client_id=new_client_id())                  # orphan from a "crash"
            await e.client.place(e.mkt, "up", 0.31, 1, "good_till_canceled", post_only=True,
                                 client_id="manual-order-1")                 # placed by hand
            await e.ex.start()                                               # start cleans orphans
            left = e.mock.resting()
            assert len(left) == 1 and left[0]["client_order_id"] == "manual-order-1"
            await e.ex.place_bid(e.mkt, "up", 0.40, 5)
            n = await e.ex.cancel_all()
            assert n == 1 and len(e.mock.resting()) == 1
    run(go())


def test_kill_switch_trips_and_halts():
    async def go():
        config.KILL_CONTRACTS_15S = 5
        try:
            async with Env() as e:
                await e.ex.start()
                await e.ex.place_bid(e.mkt, "up", 0.40, 10)
                await e.sim("fill_resting")                                  # 10 > 5 within 15s
                await e.ex.place_bid(e.mkt, "up", 0.39, 10)
                assert e.halts and "Safety limit" in e.halts[0]
        finally:
            config.KILL_CONTRACTS_15S = 60
    run(go())


def test_never_uses_removed_v1_order_endpoints():
    async def go():
        async with Env() as e:
            await e.ex.start()
            await e.ex.place_bid(e.mkt, "up", 0.40, 5)
            await e.ex.cancel_all()
            writes = [r for r in e.mock.requests if r[0] in ("POST", "DELETE") and "/portfolio/orders" in r[1]]
            assert not writes, writes
    run(go())


def test_dashboard_test_order_places_and_cancels():
    async def go():
        async with Env() as e:
            from bot.runner import Bot
            bot = Bot()
            bot.session, bot.data, bot.fees = e.session, KalshiClient(e.session, "paper"), await e.client.fees()
            config.KALSHI_KEY_ID = "test-key"
            orig = config.KEY_FILE
            config.KEY_FILE = e.key_path
            try:
                chk = await bot.check_connection("live")
                assert chk["cash_crypto"] == 50 and chk["trading_active"]
                r = await bot.test_order("live")
                assert r["placed_status"] == "resting" and r["final_status"] == "canceled"
                await bot.move_funds("live", 10)
                assert e.mock.shards == {0: 40.0, 2: 60.0}
            finally:
                config.KEY_FILE, config.KALSHI_KEY_ID = orig, ""
    run(go())


def test_engine_quotes_and_requotes_through_live_exchange():
    async def go():
        async with Env() as e:
            from bot.engine import Engine
            from bot.model import PriceSampler
            from bot.risk import RiskManager

            class Feed:
                calibrated, basis = True, 0.0

                def learn_basis(self, *a):
                    pass
            await e.ex.start()
            saved = config.current()
            config.ENABLE_MAKER, config.ENABLE_MOMENTUM, config.ENABLE_LATE_FAV, config.VOL_MIN_BP = True, False, False, 0.0
            s = PriceSampler()
            s.seed_vol(4e-5)
            t0 = e.mkt.open - 70
            for i in range(170):
                s.add(59000.0, now=t0 + i)
            eng = Engine(e.ex, RiskManager(e.ex.balance), s, Feed())
            await eng.set_market(e.mkt)
            books = await e.client.books(e.mkt.ticker)
            config.PACE_BUDGET = False
            await eng.step(e.mkt.open + 150, 59000.0, books)
            rest = sorted(e.mock.resting(), key=lambda o: o["book_side"])
            assert len(rest) == 2, rest
            up = next(o for o in rest if o["book_side"] == "bid")
            assert up["yes_price"] < 0.47                        # never crosses the 47c ask
            await eng.step(e.mkt.open + 153, 59000.0 * 1.002, books)   # BTC jumps: requote
            assert len(e.mock.resting()) == 2
            await eng.pull_quotes()
            config.apply(saved)
            assert not e.mock.resting()
    run(go())


def test_patient_entry_order_is_post_only_short_lived_and_credited_to_its_setup():
    async def go():
        async with Env() as e:
            import time as _t
            await e.ex.start()
            oid = await e.ex.place_bid(e.mkt, "up", 0.40, 5, strategy="momentum", reason="test", ttl=13)
            assert oid
            o = e.mock.resting()[0]
            assert o["post_only"] if "post_only" in o else True
            assert o["expiration_time"] <= _t.time() + 14
            await e.sim("fill_resting")
            await e.ex.sync()
            pos = e.ex.pos(e.mkt)
            assert pos.shares["up"] == 5 and pos.fees == 0
            assert pos.side_strategy[("momentum", "up")] == 5
    run(go())
