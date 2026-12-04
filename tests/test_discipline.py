"""Discipline rules, exits, setups, sizing, journal and the full entry->exit->settle path."""
import asyncio, os, sys, tempfile, time
from datetime import datetime
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
config.TRADE_LOG = os.path.join(tempfile.gettempdir(), "_kal_disc.csv")
from bot.discipline import Discipline
from bot.exits import ExitManager
from bot.exchange import PaperExchange
from bot.fees import FeeSchedule
from bot.journal import Journal
from bot.kalshi import Market, OrderBook
from bot.risk import RiskManager
from bot import strategies

FEES = FeeSchedule()
RANGES = [(0, .1, .001), (.1, .9, .01), (.9, 1, .001)]
quiet = lambda *a, **k: None
at = lambda y, mo, d, h, mi: time.mktime(datetime(y, mo, d, h, mi).timetuple())   # local time
WED_10 = at(2026, 12, 2, 10, 0)


class cfg:
    """Temporarily change settings inside a with-block."""
    def __init__(self, **kw): self.kw = kw
    def __enter__(self): self.saved = config.current(); config.apply(self.kw)
    def __exit__(self, *a): config.apply(self.saved)


def book(bid, ask, depth=100):
    return OrderBook(bids={bid: depth}, asks={ask: depth})


# ---------------- schedule & discipline ----------------
def test_schedule_hours_days_blackouts():
    d = Discipline()
    with cfg(BLACKOUTS="08:28-08:36,13:58-14:10"):
        assert d.schedule_ok(WED_10)[0]
        assert d.schedule_ok(at(2026, 12, 2, 3, 0))[0]                    # any hour
        assert d.schedule_ok(at(2026, 12, 3, 10, 0))[0]                   # Thursday
        assert d.schedule_ok(at(2026, 12, 5, 10, 0))[0]                   # Saturday
        assert not d.schedule_ok(at(2026, 12, 2, 14, 5))[0]               # blackout
    with cfg(BLACKOUTS="23:30-02:59"):                                     # wraps midnight
        assert not d.schedule_ok(at(2026, 12, 2, 23, 45))[0] and not d.schedule_ok(at(2026, 12, 2, 1, 0))[0]
        assert d.schedule_ok(WED_10)[0]
    with cfg(BLACKOUTS="23:30-02:59", USE_BLACKOUTS=False):                # toggle off: trades at any hour
        assert d.schedule_ok(at(2026, 12, 2, 23, 45))[0] and d.schedule_ok(at(2026, 12, 2, 1, 0))[0]


def test_loss_streak_cooldown_and_weekly_stop():
    ev = []
    d = Discipline(events=lambda k, t, **_: ev.append(k))
    with cfg(MAX_LOSS_STREAK=3, COOLDOWN_MIN=30, WEEKLY_LOSS_PCT=0.30, BLACKOUTS=""):
        d.can_enter(WED_10, 100)
        for _ in range(3):
            d.record_window(-2, 100, WED_10)
        ok, why = d.can_enter(WED_10 + 60, 100)
        assert not ok and "cooling off" in why and "pause" in ev
        assert d.can_enter(WED_10 + 31 * 60, 100)[0]                      # cooldown over
        d.record_window(-25, 100, WED_10 + 32 * 60)                         # week now -31
        assert not d.can_enter(WED_10 + 33 * 60, 100)[0] and d.weekly_stop
        assert d.can_enter(WED_10 + 7 * 86400, 100)[0]                      # next week resets


def test_trade_caps_and_book_filters():
    d = Discipline()
    with cfg(MAX_TRADES_PER_WINDOW=2, MAX_TRADES_PER_DAY=3, MAX_SPREAD=0.03, MIN_DEPTH=20, BLACKOUTS=""):
        d.can_enter(WED_10, 100)
        d.record_entry("A"); d.record_entry("A")
        assert not d.window_ok("A")[0] and d.window_ok("B")[0]
        d.record_entry("B")
        assert "daily trade cap" in d.can_enter(WED_10, 100)[1]
        assert not d.book_ok(book(.50, .55))[0]                             # 5c spread
        assert not d.book_ok(book(.50, .52, depth=5))[0]                    # thin
        assert d.book_ok(book(.50, .52))[0]


def test_volatility_filter_and_confirmation():
    d = Discipline()
    with cfg(VOL_MIN_BP=0.15, VOL_MAX_BP=2.5, BLACKOUTS=""):
        assert "quiet" in d.can_enter(WED_10, 100, sigma=0.05e-4)[1]
        assert "wild" in d.can_enter(WED_10, 100, sigma=5e-4)[1]
        assert d.can_enter(WED_10, 100, sigma=0.6e-4)[0]
    assert not d.confirmed("k", True, 100, 20)
    assert not d.confirmed("k", True, 110, 20)
    assert d.confirmed("k", True, 121, 20)
    assert not d.confirmed("k", False, 122, 20) and not d.confirmed("k", True, 123, 20)   # broke: restart


def test_daily_profit_lock():
    r = RiskManager(100.0)
    with cfg(DAILY_PROFIT_LOCK_PCT=0.10):
        r.record(6, 106); assert not r.halted
        r.record(5, 111); assert r.halted and r.reason.startswith("Daily profit")


# ---------------- setups & sizing ----------------
MKT = Market("KXBTC15M-D", 1000, 1900, 60000.0, FEES, RANGES)


def test_momentum_and_late_favorite_rules():
    books = {"up": book(.68, .70), "down": book(.29, .31)}
    assert strategies.momentum(.95, books, MKT, 60) == []                   # before minute 3
    m = strategies.momentum(.95, books, MKT, 300)
    assert m and m[0].side == "up" and m[0].limit <= config.MOM_MAX_PRICE
    assert strategies.momentum(.70, books, MKT, 300) == []                  # lead not clear enough
    pricey = {"up": book(.86, .88), "down": book(.11, .13)}
    assert strategies.momentum(.99, pricey, MKT, 300) == []                 # above momentum price cap
    lf = strategies.late_favorite(.97, pricey, MKT, 120)
    assert lf and lf[0].strategy == "latefav" and lf[0].side == "up"
    assert strategies.late_favorite(.97, pricey, MKT, 400) == []            # too early
    assert strategies.late_favorite(.80, pricey, MKT, 120) == []            # model not convinced


def test_sizing_modes():
    with cfg(SIZING_MODE="fixed"):
        assert strategies.size_usd(.9, .7, FEES, 100, 5, 2e-4) == 5
    with cfg(SIZING_MODE="vol", VOL_TARGET_BP=0.6):
        assert abs(strategies.size_usd(.9, .7, FEES, 100, 5, 1.2e-4) - 2.5) < 1e-9   # twice as wild -> half
        assert strategies.size_usd(.9, .7, FEES, 100, 5, 0.3e-4) == 5
    with cfg(SIZING_MODE="kelly", KELLY_FRACTION=.15, RISK_PER_TRADE_PCT=.05):
        assert 0 < strategies.size_usd(.8, .7, FEES, 100, 5, None) <= 5


# ---------------- exits ----------------
def _pos_with(ex, side, n, price, strat):
    ex._record_fill(MKT, side, n, price, strat, taker=True)
    return ex.pos(MKT)


def test_exit_rules_take_profit_stop_loss_trailing():
    with cfg(ENABLE_EXITS=True, TAKE_PROFIT=0.10, STOP_LOSS=0.12, TRAIL_STOP=0.06, EXITS_STOP_S=45, MAX_SLIPPAGE=.01):
        ex = PaperExchange(quiet); pos = _pos_with(ex, "up", 10, .70, "momentum")
        xm = ExitManager()
        assert xm.check(1300, MKT, pos, {"up": book(.69, .71), "down": book(.29, .31)}, 600) == []
        tp = xm.check(1300, MKT, pos, {"up": book(.84, .86), "down": book(.14, .16)}, 600)
        assert tp and tp[0].side == "down" and tp[0].shares == 10 and "take-profit" in tp[0].strategy
        sl = ExitManager().check(1300, MKT, pos, {"up": book(.55, .57), "down": book(.43, .45)}, 600)
        assert sl and "stop-loss" in sl[0].strategy
        xm2 = ExitManager()
        xm2.check(1300, MKT, pos, {"up": book(.79, .81), "down": book(.19, .21)}, 600)    # +7c peak
        tr = xm2.check(1310, MKT, pos, {"up": book(.73, .75), "down": book(.25, .27)}, 590)
        assert tr and "trailing" in tr[0].strategy
        assert ExitManager().check(1880, MKT, pos, {"up": book(.84, .86), "down": book(.14, .16)}, 20) == []   # settlement minute
        lf = PaperExchange(quiet); p2 = _pos_with(lf, "up", 5, .88, "latefav")
        assert ExitManager().check(1300, MKT, p2, {"up": book(.50, .52), "down": book(.48, .50)}, 600) == []  # held


# ---------------- journal ----------------
def test_journal_stats():
    j = Journal(path=os.devnull, load_history=False)
    for i, pnl in enumerate([2, -1, 3, -2, -1, 4]):
        j.on_settle({"time": 1000 + i * 900, "ticker": f"T{i}", "winner": "up", "pnl": pnl})
    s = j.stats()
    assert s["windows"] == 6 and s["wins"] == 3 and s["total"] == 5
    assert s["profit_factor"] == round(9 / 4, 2) and s["max_drawdown"] == -3 and s["streak"] == "1 win"


# ---------------- full path ----------------
def test_momentum_entry_then_take_profit_then_settle():
    from bot.engine import Engine
    from bot.model import PriceSampler

    class Feed:
        calibrated, basis = True, 0.0
        def learn_basis(self, *a): pass

    async def go():
        with cfg(ENTRY_STYLE="instant", ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, ENABLE_MAKER=False, MOM_CONFIRM_S=20,
                 BLACKOUTS="",
                 VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False, TAKE_PROFIT=0.10, SIZING_MODE="fixed"):
            ex = PaperExchange(quiet); risk = RiskManager(ex.balance)
            s = PriceSampler(); s.seed_vol(4e-5)
            for i in range(200):
                s.add(60000.0, now=MKT.open - 70 + i)
            j = Journal(path=os.devnull, load_history=False)
            eng = Engine(ex, risk, s, Feed(), journal=j)
            await eng.set_market(MKT)
            calm = {"up": book(.68, .70), "down": book(.30, .32)}
            await eng.step(MKT.open + 300, 60120.0, calm)               # signal seen, not yet confirmed
            assert not ex.pos(MKT).shares["up"]
            await eng.step(MKT.open + 321, 60120.0, calm)               # held 21s: enter
            n = ex.pos(MKT).shares["up"]
            assert n >= 1 and n * .7147 <= 5.0 + 1e-6                    # within 5% of $100
            assert eng.rules.day_entries == 1
            win = {"up": book(.84, .86), "down": book(.14, .16)}
            await eng.step(MKT.open + 330, 60300.0, win)                # take profit: buy Down
            pos = ex.pos(MKT)
            assert pos.shares["down"] == n
            locked = n - sum(pos.cost.values())
            assert locked > 0
            row_pnl = await ex.settle(MKT, "down")                       # result identical either way
            assert abs(row_pnl - locked) < 1e-9
            j.on_settle(ex.settled[-1])
            st = j.stats()
            mom = next(x for x in st["by_strategy"] if x["name"] == "momentum")
            assert abs(mom["pnl"] - locked) < 0.01 and st["exits"] == {"take-profit": 1}
    asyncio.run(go())


def test_each_setup_fires_once_per_window():
    from bot.engine import Engine
    from bot.model import PriceSampler

    class Feed:
        calibrated, basis = True, 0.0
        def learn_basis(self, *a): pass

    async def go():
        with cfg(ENTRY_STYLE="instant", ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=True, ENABLE_MAKER=False, BLACKOUTS="", VOL_MIN_BP=0.0,
                 MIN_DEPTH=10, PACE_BUDGET=False, MAX_TRADES_PER_WINDOW=3, MAX_ENTRIES_PER_SETUP=1, ENABLE_EXITS=False):
            ex = PaperExchange(quiet); s = PriceSampler(); s.seed_vol(4e-5)
            for i in range(200):
                s.add(60000.0, now=MKT.open - 70 + i)
            eng = Engine(ex, RiskManager(ex.balance), s, Feed())
            await eng.set_market(MKT)
            fav = lambda: {"up": book(.88, .89), "down": book(.11, .13)}
            await eng.step(MKT.close - 90, 60300.0, fav())
            n = ex.pos(MKT).shares["up"]
            await eng.step(MKT.close - 80, 60300.0, fav())
            assert n >= 1 and ex.pos(MKT).shares["up"] == n          # no second bite
    asyncio.run(go())


# ---------------- money safety ----------------
def test_bot_can_never_request_deposits_withdrawals_or_bank_access():
    from bot.kalshi import KalshiClient, KalshiError, request_allowed, SAFETY
    for m, p in [("POST", "/portfolio/deposits"), ("POST", "/portfolio/withdrawals"), ("GET", "/bank_accounts"),
                 ("POST", "/payments/ach"), ("POST", "/portfolio/cards"), ("POST", "/portfolio/funding"),
                 ("DELETE", "/portfolio/balance"), ("POST", "/portfolio/anything_new")]:
        assert not request_allowed(m, p)[0], (m, p)
    for m, p in [("POST", "/portfolio/events/orders"), ("GET", "/portfolio/balance"), ("GET", "/markets/X-1/orderbook")]:
        assert request_allowed(m, p)[0]

    async def go():
        c = KalshiClient(None, "paper")                     # no session: proves it fails before any network use
        before = SAFETY["blocked"]
        try:
            await c._req("POST", "/portfolio/deposits", body={"amount": 100}, auth=False, write="order")
            assert False
        except KalshiError as e:
            assert e.code == "blocked_by_safety"
        assert SAFETY["blocked"] == before + 1
        try:                                                 # transfers must stay inside Kalshi
            await c._req("POST", "/portfolio/intra_exchange_instance_transfer",
                         body={"source": "bank", "destination": "event_contract", "amount": 1}, auth=False)
            assert False
        except KalshiError as e:
            assert e.code == "blocked_by_safety"
    asyncio.run(go())


# ---------------- strategy refinements ----------------
def test_trend_filter_value_check_and_spike():
    books = {"up": book(.68, .70), "down": book(.29, .31)}
    assert strategies.momentum(.95, books, MKT, 300, trend_z=0.8)                 # moving with it
    assert strategies.momentum(.95, books, MKT, 300, trend_z=-0.5) == []          # moving against
    assert strategies.momentum(.95, books, MKT, 300, trend_z=4.0) == []           # spike: don't chase
    with cfg(MOM_Z=0.3, MOM_MIN_EDGE=0.02):
        assert strategies.momentum(.72, books, MKT, 300) == []                    # 72% for 70c + fee: no value
    pricey = {"up": book(.86, .88), "down": book(.11, .13)}
    assert strategies.late_favorite(.97, pricey, MKT, 120, trend_z=-0.5)
    assert strategies.late_favorite(.97, pricey, MKT, 120, trend_z=-1.6) == []    # lead shrinking fast


def test_time_stop_closes_stale_momentum_trade():
    with cfg(ENABLE_EXITS=True, TIME_STOP_S=240, TAKE_PROFIT=.10, STOP_LOSS=.12, TRAIL_STOP=.06):
        ex = PaperExchange(quiet); pos = _pos_with(ex, "up", 10, .70, "momentum")
        flat = {"up": book(.68, .70), "down": book(.30, .32)}
        xm = ExitManager()
        assert xm.check(1300, MKT, pos, flat, 600) == []
        assert xm.check(1500, MKT, pos, flat, 400) == []
        out = xm.check(1545, MKT, pos, flat, 355)
        assert out and "time-stop" in out[0].strategy


# ---------------- paper nonstop ----------------
def test_paper_nonstop_ignores_stops_but_live_never_does():
    r = RiskManager(100.0); r.relaxed = True
    with cfg(DAILY_LOSS_PCT=0.2, DAILY_PROFIT_LOCK_PCT=0.1):
        r.record(-30, 70); assert not r.halted
        r2 = RiskManager(100.0); r2.record(-30, 70); assert r2.halted
    d = Discipline(); d.relaxed = True
    with cfg(MAX_LOSS_STREAK=2, MAX_TRADES_PER_DAY=1, BLACKOUTS="", PAPER_MAX_TRADES_PER_WINDOW=4, MAX_TRADES_PER_WINDOW=2):
        d.can_enter(WED_10, 100)
        for _ in range(3):
            d.record_window(-5, 100, WED_10)
        d.record_entry("A"); d.record_entry("A"); d.record_entry("A")
        assert d.can_enter(WED_10 + 60, 100)[0] and d.window_ok("A")[0]
        d.record_entry("A"); assert not d.window_ok("A")[0]


def test_engine_relaxes_only_in_paper_and_halts_when_out_of_money():
    from bot.engine import Engine
    from bot.model import PriceSampler

    class Feed:
        calibrated, basis = True, 0.0
        def learn_basis(self, *a): pass

    async def go():
        with cfg(PAPER_NONSTOP=True, ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=True, ENABLE_MAKER=False, BLACKOUTS="",
                 VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False):
            ex = PaperExchange(quiet); s = PriceSampler(); s.seed_vol(4e-5)
            for i in range(200):
                s.add(60000.0, now=MKT.open - 70 + i)
            risk = RiskManager(ex.balance)
            eng = Engine(ex, risk, s, Feed())
            await eng.set_market(MKT)
            risk.halt("Daily loss limit hit")
            await eng.step(MKT.open + 200, 60000.0, {"up": book(.49, .51), "down": book(.49, .51)})
            assert risk.relaxed and not risk.halted                      # nonstop clears old stops in paper
            ex.balance = 0.50
            await eng.step(MKT.close - 90, 60300.0, {"up": book(.88, .89), "down": book(.11, .13)})
            assert risk.halted and risk.reason.startswith("Out of paper money")
            ex.live = True                                               # pretend live: never relaxed
            await eng.step(MKT.close - 80, 60300.0, {"up": book(.88, .89), "down": book(.11, .13)})
            assert not risk.relaxed and not eng.rules.relaxed
    asyncio.run(go())


# ---------------- dashboard data ----------------
def test_scan_shows_checklists_and_go_signal():
    from bot.engine import Engine
    from bot.model import PriceSampler

    class Feed:
        calibrated, basis = True, 0.0
        def learn_basis(self, *a): pass

    async def go():
        with cfg(ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=True, MOM_CONFIRM_S=20, BLACKOUTS="", VOL_MIN_BP=0.0, MIN_DEPTH=10):
            ex = PaperExchange(quiet); s = PriceSampler(); s.seed_vol(4e-5)
            for i in range(200):
                s.add(60000.0, now=MKT.open - 70 + i)
            eng = Engine(ex, RiskManager(ex.balance), s, Feed())
            await eng.set_market(MKT)
            calm = {"up": book(.68, .70), "down": book(.30, .32)}
            eng.estimate(MKT.open + 60, 60120.0, calm)
            st = {c["key"]: c for c in eng.scan(MKT.open + 60, 60120.0, calm, False)}
            assert st["momentum"]["state"] == "closed" and st["latefav"]["state"] == "closed"
            eng.estimate(MKT.open + 300, 60120.0, calm)
            st = {c["key"]: c for c in eng.scan(MKT.open + 300, 60120.0, calm, False)}
            assert st["momentum"]["state"] == "confirming" and st["momentum"]["side"] == "up"
            st = {c["key"]: c for c in eng.scan(MKT.open + 321, 60120.0, calm, False)}
            assert st["momentum"]["state"] == "go" and st["momentum"]["progress"] == 1.0
    asyncio.run(go())


def test_profit_by_period():
    j = Journal(path=os.devnull, load_history=False)
    now = WED_10
    for t, pnl, mode in [(now - 3600, 2.0, "paper"), (now - 86400, -1.0, "paper"), (now - 40 * 86400, 5.0, "paper"),
                         (now - 60, 9.0, "live")]:
        j.windows.append({"time": t, "pnl": pnl, "mode": mode})
    p = j.periods(now, "paper")
    assert p["today"]["pnl"] == 2.0 and p["week"]["pnl"] == 1.0 and p["all"]["pnl"] == 6.0 and p["all"]["windows"] == 3
    assert j.periods(now, "live")["today"]["pnl"] == 9.0


# ---------------- patient (maker) entries ----------------
def _engine_at_minute5():
    from bot.engine import Engine
    from bot.model import PriceSampler

    class Feed:
        calibrated, basis = True, 0.0
        def learn_basis(self, *a): pass
    ex = PaperExchange(quiet); s = PriceSampler(); s.seed_vol(4e-5)
    for i in range(200):
        s.add(60000.0, now=MKT.open - 70 + i)
    return ex, Engine(ex, RiskManager(ex.balance), s, Feed())


def _trade(side_bought, price, size, ticker="KXBTC15M-D", when=None):
    """A Kalshi print where someone sold into bids on `side_bought` at `price`."""
    from datetime import datetime, timezone
    iso = datetime.fromtimestamp(when or time.time() + 5, timezone.utc).isoformat().replace("+00:00", "Z")
    up = side_bought == "up"
    return {"ticker": ticker, "taker_side": "no" if up else "yes", "yes_price_dollars": str(price if up else 1 - price),
            "no_price_dollars": str(1 - price if up else price), "count_fp": str(size), "created_time": iso, "trade_id": "x"}


def test_patient_entry_bids_without_fee_and_fills_as_maker():
    async def go():
        with cfg(ENTRY_STYLE="patient", ENTRY_WAIT_S=10, ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, MOM_CONFIRM_S=0,
                 BLACKOUTS="", VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False, PAPER_QUEUE_FACTOR=1.0):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            calm = {"up": book(.67, .70), "down": book(.30, .33)}
            await eng.step(MKT.open + 300, 60120.0, calm)
            pe = eng.pending["momentum"]
            assert pe["price"] == 0.68 and ex.pos(MKT).shares["up"] == 0          # one tick above the bid, below the ask
            assert list(ex.orders.values())[0]["strategy"] == "momentum"
            ex.on_trade(_trade("up", 0.68, 100))                                   # someone sells into our bid
            await eng.step(MKT.open + 303, 60120.0, calm)
            pos = ex.pos(MKT)
            assert pos.shares["up"] == pe["shares"] and pos.fees == 0              # maker: no fee
            assert abs(pos.cost["up"] - pe["shares"] * 0.68) < 1e-9                # paid our bid, not the 70c ask
            assert "momentum" not in eng.pending and eng.setup_entries["momentum"] == 1
            assert eng.last_action["kind"] == "entry" and eng.last_action["price"] == 0.68
    asyncio.run(go())


def test_patient_entry_times_out_and_follows_a_rising_bid():
    async def go():
        with cfg(ENTRY_STYLE="patient", ENTRY_WAIT_S=10, ENTRY_MAX_TRIES=2, ENTRY_FALLBACK_TAKER=False, ENABLE_MOMENTUM=True,
                 ENABLE_LATE_FAV=False, MOM_CONFIRM_S=0, BLACKOUTS="", VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.open + 300, 60120.0, {"up": book(.67, .70), "down": book(.30, .33)})
            assert eng.pending["momentum"]["price"] == 0.68
            await eng.step(MKT.open + 303, 60120.0, {"up": book(.68, .71), "down": book(.29, .32)})
            assert eng.pending["momentum"]["price"] == 0.69 and len(ex.orders) == 1   # moved up, one order only
            await eng.step(MKT.open + 311, 60120.0, {"up": book(.68, .71), "down": book(.29, .32)})
            assert "momentum" not in eng.pending and not ex.orders and eng.tries["momentum"] == 1
            assert ex.pos(MKT).shares["up"] == 0                                    # skipped, never paid the ask
            await eng.step(MKT.open + 314, 60120.0, {"up": book(.67, .70), "down": book(.30, .33)})
            assert "momentum" in eng.pending                                        # second try
            await eng.step(MKT.open + 316, 60120.0, {"up": book(.40, .42), "down": book(.58, .60)})
            assert "momentum" not in eng.pending and not ex.orders                  # signal gone: cancelled
    asyncio.run(go())


def test_patient_entry_can_fall_back_to_the_ask():
    async def go():
        with cfg(ENTRY_STYLE="patient", ENTRY_WAIT_S=10, ENTRY_FALLBACK_TAKER=True, ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False,
                 MOM_CONFIRM_S=0, BLACKOUTS="", VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            calm = {"up": book(.67, .70), "down": book(.30, .33)}
            await eng.step(MKT.open + 300, 60120.0, calm)
            await eng.step(MKT.open + 311, 60120.0, calm)
            pos = ex.pos(MKT)
            assert pos.shares["up"] >= 1 and pos.fees > 0                          # bought at the ask, paid the fee
    asyncio.run(go())


def test_auto_entry_switches_to_instant_when_bids_rarely_fill_and_resets_next_day():
    async def go():
        with cfg(ENTRY_STYLE="auto", AUTO_MIN_TRIES=4, AUTO_MIN_FILL_RATE=0.25, ENTRY_WAIT_S=10, ENTRY_MAX_TRIES=99,
                 ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, MOM_CONFIRM_S=0, BLACKOUTS="", VOL_MIN_BP=0.0,
                 MIN_DEPTH=10, PACE_BUDGET=False):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            calm = {"up": book(.67, .70), "down": book(.30, .33)}
            t = MKT.open + 200
            for _ in range(4):                                       # four bids, none fill
                await eng.step(t, 60120.0, calm); t += 11
                await eng.step(t, 60120.0, calm); t += 4
            assert eng.entry_mode("momentum") == "instant" and "bids filled" in eng.auto_off["momentum"][1]
            assert eng.entry_report()["momentum"]["mode"] == "instant"
            eng._now = WED_10 + 86400 * 400                          # another day
            assert eng.entry_mode("momentum") == "patient"
    asyncio.run(go())


def test_auto_entry_switches_when_price_moves_against_fills():
    ex, eng = _engine_at_minute5()
    with cfg(ENTRY_STYLE="auto", AUTO_MIN_TRIES=6, AUTO_MAX_ADVERSE=0.025):
        eng._now = WED_10
        eng.entry_mode("momentum")
        for _ in range(6):
            eng.journal.fills.append({"strategy": "momentum", "taker": False, "mo30": -4.0})
            eng.bid_log["momentum"].append(True)
        eng._auto_check("momentum")
        assert eng.entry_mode("momentum") == "instant" and "against fills" in eng.auto_off["momentum"][1]


FORCE = dict(ENABLE_FORCED=True, FORCE_AT_LEFT_S=120, FORCE_MIN_PRICE=0.85, FORCE_MAX_PRICE=0.95,
             FORCE_CONFIRM_S=0, FORCE_SIZE_PCT=0.02, ENABLE_MOMENTUM=False, ENABLE_LATE_FAV=False,
             ENABLE_MIDFAV=False, ENABLE_EXITS=True, BLACKOUTS="00:00-23:59", VOL_MIN_BP=0.0)
FAV = {"up": book(.89, .91), "down": book(.09, .11)}       # Up is the favorite at 91¢ (in 85-95¢)


def test_backup_favorite_buys_only_in_last_2_min_once_held_and_counted_separately():
    async def go():
        with cfg(**FORCE):
            ex, eng = _engine_at_minute5()
            j = Journal(path=os.devnull, load_history=False); eng.journal = j
            await eng.set_market(MKT)
            await eng.step(MKT.close - 300, 60050.0, FAV)               # 5 min left: too early
            assert ex.pos(MKT).shares["up"] == 0
            await eng.step(MKT.close - 90, 60050.0, FAV)                # inside last 2 min
            n = ex.pos(MKT).shares["up"]
            assert n >= 1
            await eng.step(MKT.close - 80, 60050.0, FAV)
            assert ex.pos(MKT).shares["up"] == n                        # once per window
            await ex.settle(MKT, "up"); j.on_settle(ex.settled[-1])
            row = next(r for r in j.stats()["by_strategy"] if r["name"] == "forced")
            assert row["won"] == 1 and row["done"] == 1
    asyncio.run(go())


def test_backup_favorite_skips_a_favorite_outside_85_95():
    async def go():
        with cfg(**FORCE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 90, 60050.0, {"up": book(.70, .72), "down": book(.28, .30)})  # 72¢: below band
            assert ex.pos(MKT).shares["up"] == 0
            await eng.step(MKT.close - 80, 60050.0, {"up": book(.97, .99), "down": book(.01, .03)})  # 99¢: above band
            assert ex.pos(MKT).shares["up"] == 0
    asyncio.run(go())


def test_backup_favorite_stands_aside_if_a_setup_already_bought():
    async def go():
        with cfg(**FORCE):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            eng.setup_entries["momentum"] = 1                          # a real setup already fired this window
            await eng.step(MKT.close - 90, 60050.0, FAV)               # last 2 min: backup must stay out
            assert ex.pos(MKT).shares["up"] == 0 and ex.pos(MKT).shares["down"] == 0
    asyncio.run(go())


def test_backup_favorite_waits_the_confirm_window():
    async def go():
        with cfg(**dict(FORCE, FORCE_CONFIRM_S=2)):
            ex, eng = _engine_at_minute5()
            await eng.set_market(MKT)
            await eng.step(MKT.close - 90, 60050.0, FAV)                # first sight, not held yet
            assert ex.pos(MKT).shares["up"] == 0
            await eng.step(MKT.close - 87, 60050.0, FAV)                # 3s later: held long enough
            assert ex.pos(MKT).shares["up"] >= 1
    asyncio.run(go())
