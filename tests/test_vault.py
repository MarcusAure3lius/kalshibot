"""Profit vault: half of every profit is locked for good and never traded."""
import asyncio, json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import MKT, book, cfg, _engine_at_minute5   # noqa: E402
from bot.exchange import PaperExchange                           # noqa: E402

quiet = lambda *a, **k: None


def _bet(ex, side, n, price):
    ex._record_fill(MKT, side, n, price, "momentum", taker=False)


def test_half_of_each_profit_is_locked_and_losses_never_touch_it():
    async def go():
        ex = PaperExchange(quiet); start = ex.balance
        _bet(ex, "up", 10, 0.60)                                 # +$4.00 if Up
        pnl = await ex.settle(MKT, "up")
        assert abs(pnl - 4.0) < 1e-9 and ex.vault.locked == 2.0
        assert abs(ex.balance - (start + 2.0)) < 1e-9            # only the other half is tradable
        assert ex.settled[-1]["locked"] == 2.0 and ex.settled[-1]["vault"] == 2.0
        _bet(ex, "up", 10, 0.60)
        await ex.settle(MKT, "down")                             # -$6.00
        assert ex.vault.locked == 2.0                            # a loss never takes from the vault
        assert abs(ex.balance - (start + 2.0 - 6.0)) < 1e-9
        _bet(ex, "up", 3, 0.667)                                 # +$0.999: locks 49c (whole cents, rounded down)
        await ex.settle(MKT, "up")
        assert ex.vault.locked == 2.49
    asyncio.run(go())


def test_vault_survives_a_restart_and_reset_paper_clears_only_paper():
    async def go():
        ex = PaperExchange(quiet)
        _bet(ex, "up", 10, 0.50)
        await ex.settle(MKT, "up")
        again = PaperExchange(quiet)                             # a new run reads the saved vault
        assert again.vault.locked == 2.5
        data = json.load(open(config.VAULT_FILE))
        data["live"] = {"locked": 7.0, "pending": 0.0}
        json.dump(data, open(config.VAULT_FILE, "w"))
        again.vault.reset()
        after = json.load(open(config.VAULT_FILE))
        assert after["paper"]["locked"] == 0 and after["live"]["locked"] == 7.0
    asyncio.run(go())


def test_bot_sizes_trades_off_unlocked_cash_only():
    async def go():
        with cfg(ENTRY_STYLE="instant", ENABLE_MOMENTUM=True, ENABLE_LATE_FAV=False, MOM_CONFIRM_S=0, BLACKOUTS="",
                 VOL_MIN_BP=0.0, MIN_DEPTH=10, PACE_BUDGET=False, PAPER_NONSTOP=False):
            ex, eng = _engine_at_minute5()
            _bet(ex, "up", 100, 0.50)                            # +$50 -> $25 locked
            await ex.settle(MKT, "up")
            assert ex.vault.locked == 25.0
            await eng.set_market(MKT)
            assert abs(eng.risk.account - ex.balance) < 1e-9     # limits measured on tradable cash, not the vault
            assert abs(eng.risk.per_trade_usd() - 0.05 * ex.balance) < 1e-9
    asyncio.run(go())


def test_live_locked_profit_moves_to_the_main_balance():
    from test_live import Env, run

    async def go():
        async with Env() as e:                                   # $50 main, $50 crypto
            await e.ex.start()
            e.ex.markets[e.mkt.ticker] = e.mkt
            e.ex._record_fill(e.mkt, "up", 10, 0.50, "momentum", taker=False)
            pnl = await e.ex.settle(e.mkt, "up")
            assert abs(pnl - 5.0) < 1e-9
            assert e.ex.vault.locked == 2.5 and e.ex.vault.pending == 0
            assert abs(e.mock.shards[2] - 47.5) < 1e-9 and abs(e.mock.shards[0] - 52.5) < 1e-9
            assert e.ex.balance <= 47.5 + 1e-9                   # the bot can't count the locked $2.50
            assert any(k == "vault" for k, _ in e.events)
    run(go())


def test_live_failed_move_stays_locked_and_is_retried():
    from test_live import Env, run

    async def go():
        async with Env() as e:
            await e.ex.start()
            e.ex.markets[e.mkt.ticker] = e.mkt
            e.mock.shards[2] = 1.0                               # not enough crypto cash to move $2.50 yet
            e.ex._record_fill(e.mkt, "up", 10, 0.50, "momentum", taker=False)
            await e.ex.settle(e.mkt, "up")
            assert e.ex.vault.pending == 2.5 and e.ex.balance == 0   # still locked: cash 1.00 - 2.50 pending
            e.mock.shards[2] = 10.0
            await e.ex._move_to_vault()
            assert e.ex.vault.pending == 0 and abs(e.mock.shards[2] - 7.5) < 1e-9
    run(go())
