"""Run: python -m pytest -q"""
import asyncio, os, random, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
config.TRADE_LOG = "/tmp/_kal_test.csv"
from bot.fees import FeeSchedule
from bot.model import prob_up
from bot.kalshi import Market, books_from_orderbook, OrderBook
from bot import strategies
from bot.exchange import PaperExchange

FEES = FeeSchedule()
RANGES = [(0, .1, .001), (.1, .9, .01), (.9, 1, .001)]
MKT = Market("KXBTC15M-T", 0, 900, 60000.0, FEES, RANGES)
quiet = lambda *a, **k: None

def test_fee_matches_kalshi():
    assert abs(FEES.taker_fee(100, .5) - 1.75) < 1e-9
    assert abs(FEES.per_share(.9) - .0063) < 1e-9
    assert FeeSchedule.from_series({"fee_type": "quadratic", "fee_multiplier": 1}).maker_rate == 0

def test_book_mapping():
    b = books_from_orderbook({"orderbook_fp": {"yes_dollars": [["0.4500", "10"], ["0.4600", "5"]],
                                               "no_dollars": [["0.5200", "7"]]}})
    assert b["up"].best_bid == .46 and b["up"].best_ask == .48
    assert b["down"].best_bid == .52 and b["down"].best_ask == .54

def test_tapered_ticks():
    assert MKT.floor_price(.9567) == .956 and MKT.floor_price(.4567) == .45 and MKT.floor_price(.0567) == .056

def _mc(x0, s, sig, L, known=None, n=4000):
    r = random.Random(3); w = 0
    for _ in range(n):
        x, path = x0, []
        for _ in range(int(s)):
            x += r.gauss(0, sig); path.append(x)
        win = ((known or []) + path)[-L:]
        w += sum(win) / len(win) >= 0
    return w / n

def test_model_matches_simulation():
    assert abs(prob_up(4e-4, 300, 5e-5, 60) - _mc(4e-4, 300, 5e-5, 60)) < .03
    assert abs(prob_up(-2e-4, 20, 5e-5, 60, 3e-4) - _mc(-2e-4, 20, 5e-5, 60, [3e-4] * 40)) < .03

def test_maker_pairs_and_skew():
    books = {"up": OrderBook(asks={.6: 100}), "down": OrderBook(asks={.45: 100})}
    q = strategies.maker_quotes(.55, books, MKT, 0, 0, 400, 200)
    assert len(q) == 2 and sum(x.price for x in q) < 1
    q2 = {x.side: x.price for x in strategies.maker_quotes(.55, books, MKT, 15, 0, 400, 200)}
    assert q2["up"] < {x.side: x.price for x in q}["up"]

def test_walk_asks_whole_contracts():
    sh, cost, worst = strategies.walk_asks([(.5, 10.5), (.55, 10), (.7, 10)], .63, FEES, .04, 100)
    assert worst == .55 and sh == 20

def test_paper_fill_from_kalshi_trades_and_settle():
    async def go():
        ex = PaperExchange(quiet); start = ex.balance
        await ex.place_bid(MKT, "up", .45, 10); await ex.place_bid(MKT, "down", .50, 10)
        import time; later = "2999-01-01T00:00:00Z"
        ex.on_trade({"ticker": MKT.ticker, "taker_side": "no", "yes_price_dollars": "0.44", "no_price_dollars": "0.56", "count_fp": "50", "created_time": later})
        ex.on_trade({"ticker": MKT.ticker, "taker_side": "yes", "yes_price_dollars": "0.51", "no_price_dollars": "0.49", "count_fp": "50", "created_time": later})
        pnl = await ex.settle(MKT, "up")
        assert abs(pnl - .5) < 1e-6 and abs(ex.balance + ex.vault.locked - start - .5) < 1e-6
        assert abs(ex.vault.locked - .25) < 1e-9                  # half the profit is locked away
    asyncio.run(go())

def test_request_signing_verifies(tmp_path):
    import base64
    from cryptography.hazmat.primitives import serialization, hashes
    from cryptography.hazmat.primitives.asymmetric import rsa, padding
    from bot.kalshi import KalshiClient
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = tmp_path / "k.pem"
    pem.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    c = KalshiClient(None, "demo", "kid", str(pem))
    h = c._sign("GET", "/portfolio/balance?x=1")
    msg = (h["KALSHI-ACCESS-TIMESTAMP"] + "GET/trade-api/v2/portfolio/balance").encode()
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg,
        padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH), hashes.SHA256())
    assert h["KALSHI-ACCESS-KEY"] == "kid"


def test_every_order_capped_at_5pct_of_account():
    from bot.engine import Engine
    from bot.model import PriceSampler
    from bot.risk import RiskManager

    class Feed:
        calibrated, basis = True, 0.0

        def learn_basis(self, *a):
            pass

    async def go():
      saved = config.current()
      config.ENABLE_MAKER, config.ENABLE_MOMENTUM, config.ENABLE_LATE_FAV = True, False, False
      config.VOL_MIN_BP, config.MIN_DEPTH = 0.0, 0
      try:
        for balance in (100.0, 40.0, 1000.0):
              config.PAPER_START_BALANCE = balance
              ex = PaperExchange(quiet)
              risk = RiskManager(ex.balance)
              s = PriceSampler(); s.seed_vol(4e-5)
              mkt = Market("KXBTC15M-CAP", 1000, 1900, 60000.0, FEES, RANGES)
              for i in range(200):
                  s.add(60000.0, now=mkt.open - 70 + i)
              eng = Engine(ex, risk, s, Feed())
              await eng.set_market(mkt)
              assert abs(risk.per_trade_usd() - 0.05 * balance) < 1e-9
              # deep, fairly priced book: maker bids on both sides
              books = {"up": OrderBook(bids={.48: 500}, asks={.52: 500}), "down": OrderBook(bids={.48: 500}, asks={.52: 500})}
              config.PACE_BUDGET = False
              await eng.step(mkt.open + 150, 60000.0, books)
              assert ex.orders, "should be quoting"
              for o in ex.orders.values():
                  assert o["price"] * o["left"] <= 0.05 * balance + 1e-9, (balance, o)
              # a big mispricing: taker buys must also stay under 5%
              ex.orders.clear(); eng.quotes = {}
              books = {"up": OrderBook(bids={.10: 500}, asks={.12: 5000}), "down": OrderBook(bids={.86: 500}, asks={.88: 500})}
              before = ex.balance
              config.ENABLE_LAG = True
              await eng.step(mkt.open + 250, 60000.0 * 1.0005, books)
              config.ENABLE_LAG, config.PACE_BUDGET = False, True
              spent_taker = sum(v for k, v in ex.pos(mkt).by_strategy.items() if k != "maker")
              assert spent_taker <= 0.05 * balance + 1e-6, (balance, spent_taker)
              assert before - ex.balance <= 0.15 * balance + 1e-6          # window cap 15%
      finally:
        config.apply(saved)
    asyncio.run(go())


def test_bid_too_small_for_5pct_is_skipped():
    books = {"up": OrderBook(asks={.6: 100}), "down": OrderBook(asks={.45: 100})}
    # $0.30 budget can't buy a 55c contract or a 41c one: no quotes at all
    assert strategies.maker_quotes(.55, books, MKT, 0, 0, 400, 200, max_usd=0.30) == []
    q = strategies.maker_quotes(.55, books, MKT, 0, 0, 400, 200, max_usd=2.0)
    assert all(x.price * x.shares <= 2.0 for x in q) and q


def test_new_entry_rules():
    books = {"up": OrderBook(asks={.6: 100}), "down": OrderBook(asks={.45: 100})}
    assert strategies.maker_quotes(.55, books, MKT, 0, 0, 800, 60) == []            # first 2 minutes: nothing
    assert strategies.maker_quotes(.55, books, MKT, 0, 0, 700, 150)                  # after: quotes
    # a 92% favorite / 8% long shot: neither side is inside the 15-85c band
    hi = {"up": OrderBook(asks={.95: 100}), "down": OrderBook(asks={.07: 100})}
    assert strategies.maker_quotes(.92, hi, MKT, 0, 0, 500, 300) == []
    # taker: never buys outside the band even with a big model edge
    cheap = OrderBook(asks={.10: 500})
    assert strategies._taker("lag", "up", .60, cheap, MKT, 100, .02, "") is None
    assert strategies.lag(.60, {"up": cheap, "down": OrderBook(asks={.95: 10})}, MKT, 300, 100) == []


def test_budget_unlocks_gradually():
    from bot.risk import RiskManager
    r = RiskManager(100.0)
    early, mid, late = (r.paced_window_usd(t) for t in (120, 465, 810))
    assert abs(early - 5.0) < 1e-9 and 5 < mid < 15 and abs(late - 15.0) < 1e-9
    assert r.trade_budget(4.0, 100.0, 125) < 1.5          # most of the early budget already used
    config.PACE_BUDGET = False
    assert r.trade_budget(4.0, 100.0, 125) == 5.0
    config.PACE_BUDGET = True
