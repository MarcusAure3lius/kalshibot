"""Trade history and the paper account survive restarts and updates."""
import asyncio
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config  # noqa: E402


def _fresh_history():
    d = tempfile.mkdtemp(prefix="kalbot-hist-")
    config.ROOT = tempfile.mkdtemp()                 # no old files to migrate
    config.HISTORY_DIR = d
    config.TRADE_LOG = os.path.join(d, "trades.csv")
    config.JOURNAL_FILE = os.path.join(d, "journal.csv")
    config.ACTIVITY_FILE = os.path.join(d, "activity.jsonl")
    config.STATE_FILE = os.path.join(d, "paper_state.json")
    return d


def test_paper_account_open_bets_and_activity_survive_a_restart():
    saved = (config.ROOT, config.HISTORY_DIR, config.TRADE_LOG, config.JOURNAL_FILE, config.ACTIVITY_FILE, config.STATE_FILE)
    d = _fresh_history()
    try:
        from bot.runner import Bot
        from bot.fees import FeeSchedule
        from bot.kalshi import Market
        mkt = Market("KXBTC15M-OLD", 1000, 1900, 60000.0, FeeSchedule(), [(0, 1, .01)])
        b = Bot()
        b.ex._record_fill(mkt, "up", 5, 0.70, "momentum", taker=True)       # open bet
        b.ex.balance -= 5 * 0.70
        settled_mkt = Market("KXBTC15M-DONE", 0, 900, 60000.0, FeeSchedule(), [(0, 1, .01)])
        b.ex._record_fill(settled_mkt, "down", 4, 0.60, "latefav", taker=True)
        asyncio.run(b.ex.settle(settled_mkt, "down"))                        # writes trades.csv
        b.journal.on_settle(b.ex.settled[-1])
        b.event("info", "something worth remembering")
        b._save_paper()
        bal = b.ex.balance

        b2 = Bot()                                                            # "after the update"
        assert abs(b2.ex.balance - bal) < 1e-6
        p = b2.ex.positions["KXBTC15M-OLD"]
        assert p.shares["up"] == 5 and p.side_strategy[("momentum", "up")] == 5
        assert [r["ticker"] for r in b2.ex.settled] == ["KXBTC15M-DONE"]
        assert any("worth remembering" in e["text"] for e in b2.events)
        st = b2.state()
        assert st["account"]["windows"] == 1 and st["periods"]["all"]["windows"] == 1
        assert any(f["strategy"] == "momentum" and f["pnl"] is None for f in b2.journal.fills)   # open fill kept
        assert st["history_dir"] == d

        b2.reset_paper()                                                      # reset clears the account...
        b3 = Bot()
        assert b3.ex.balance == config.PAPER_START_BALANCE and not b3.ex.positions
        assert b3.state()["periods"]["all"]["windows"] == 1                   # ...but never the history
    finally:
        config.ROOT, config.HISTORY_DIR, config.TRADE_LOG, config.JOURNAL_FILE, config.ACTIVITY_FILE, config.STATE_FILE = saved
        shutil.rmtree(d, ignore_errors=True)


def test_old_history_in_the_bot_folder_is_copied_over():
    saved = (config.ROOT, config.HISTORY_DIR, config.TRADE_LOG)
    root, d = tempfile.mkdtemp(), tempfile.mkdtemp()
    try:
        with open(os.path.join(root, "trades.csv"), "w") as f:
            f.write("time,ticker,winner,pnl\n1,T,up,1.0\n")
        config.ROOT, config.HISTORY_DIR = root, os.path.join(d, "kalbot-history")
        assert config.ensure_history()
        assert open(os.path.join(config.HISTORY_DIR, "trades.csv")).read().endswith("1,T,up,1.0\n")
        assert os.path.exists(os.path.join(root, "trades.csv"))               # copied, not moved
    finally:
        config.ROOT, config.HISTORY_DIR, config.TRADE_LOG = saved
        shutil.rmtree(root, ignore_errors=True); shutil.rmtree(d, ignore_errors=True)
