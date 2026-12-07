"""BTC 1hr Pro (paper only): model math, band/cap/spread/model gating, one trade an hour, never writes to Kalshi."""
import asyncio, os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import cfg                                  # noqa: E402
from hourly_fixtures import FakeKalshi, mk, CLOSE                # noqa: E402
from bot.fees import FeeSchedule                                 # noqa: E402
from bot import hourly_pro as hp                                 # noqa: E402

BASE = dict(MAX_BUY_PRICE=0.95, ONE_CONTRACT_ONLY=True, ENABLE_HOURLY_PRO=True, HP_PAPER_BALANCE=100.0, HP_START_S=300,
            HP_END_S=150, HP_MIN_PRICE=0.88, HP_MAX_PRICE=0.94, HP_MAX_SPREAD=0.03, HP_USE_MODEL=True, HP_MIN_EDGE=0.0,
            HP_VOL_MULT=1.0, HP_CONFIRM_S=3, HP_CONTRACTS=1, HOURLY_POLL_S=2)
SPOT, SIG = 58500.0, 2e-5


class Samp:
    def __init__(self, spot=SPOT, sig=SIG):
        self.samples = [(1, spot)]
        self.sig = sig

    def sigma_minutes(self, now):
        return self.sig


def _bot(samp=None):
    d = tempfile.mkdtemp()
    config.HP_STATE_FILE = os.path.join(d, "hp.json")
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    config.VAULT_FILE = os.path.join(d, "vault.json")
    b = hp.HourlyPro(lambda k, t, **kw: None)
    b.sampler = samp or Samp()
    return b


def test_model_probability_sane():
    assert hp.model_p_up(58500, 58000, 240, SIG) > 0.99
    assert hp.model_p_up(58000, 58500, 240, SIG) < 0.01
    p = hp.model_p_up(58500, 58499, 240, SIG)
    assert 0.45 < p < 0.6
    assert hp.model_p_up(None, 58000, 240, SIG) is None
    assert hp.model_p_up(58500, 58000, 240, SIG, mult=50) < hp.model_p_up(58500, 58000, 240, SIG)


def test_choose_needs_model_agreement_and_band_and_window():
    ladder = [mk(58300, 0.91, 0.92), mk(58490, 0.91, 0.92), mk(58000, 0.97, 0.98), mk(58600, 0.07, 0.08)]
    with cfg(**BASE):
        p, _ = hp.choose(ladder, 240, set(), SPOT, SIG)
        assert p and p[0]["floor_strike"] == 58299.99 and p[1] == "up"        # model-confirmed favorite
        assert p[3] <= 0.94
        p, why = hp.choose(ladder, 400, set(), SPOT, SIG)
        assert p is None and why == "outside its time slot"
        p, why = hp.choose(ladder, 100, set(), SPOT, SIG)
        assert p is None
        p, why = hp.choose([ladder[1]], 240, set(), SPOT, SIG)               # model says ~0.7, price 0.92
        assert p is None and "worth less" in why
    with cfg(**dict(BASE, HP_USE_MODEL=False)):
        p, _ = hp.choose([ladder[1]], 240, set(), SPOT, SIG)
        assert p is not None                                                  # model off: band only
    with cfg(**dict(BASE, MAX_BUY_PRICE=0.92)):
        p, _ = hp.choose(ladder, 240, set(), SPOT, SIG)
        assert p is None                                                      # ask 0.92 is at the global cap
    with cfg(**BASE):
        assert hp.choose(ladder, 240, set(), None, None)[0] is None           # no BTC data yet


def test_buys_one_contract_once_per_hour_paper_only():
    ladder = [mk(58300, 0.91, 0.92), mk(58200, 0.90, 0.91)]
    async def go():
        with cfg(**BASE):
            b = _bot()
            k = FakeKalshi(list(ladder))
            fees = FeeSchedule()
            t = CLOSE - 240
            for i in range(8):
                await b.step(k, fees, t + i * 3)
            ev = "KXBTCD-30MAR1717"
            assert b.buys[ev] == 1 and k.writes == 0
            held = [p for p in b.ex.positions.values() if p.shares["up"] > 0]
            assert len(held) == 1 and abs(held[0].shares["up"] - 1) < 1e-9     # 1 contract, one strike
            assert b.view["status"] == "bought this hour"
            st = b.state()
            assert st["enabled"] and st["start"] == 100.0
    asyncio.run(go())


def test_off_by_default_and_does_nothing_when_off():
    assert config.DEFAULTS["ENABLE_HOURLY_PRO"] is False
    async def go():
        with cfg(**dict(BASE, ENABLE_HOURLY_PRO=False)):
            b = _bot()
            k = FakeKalshi([mk(58300, 0.91, 0.92)])
            await b.step(k, FeeSchedule(), CLOSE - 240)
            assert b.view["status"] == "off" and not b.ex.positions
    asyncio.run(go())
