"""Rich trade logging, held-vs-actual exit effect, and the opt-in consent gate for reporting."""
import asyncio, os, sys, time
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                   # noqa: E402
from bot.journal import Journal                 # noqa: E402
from bot import report                          # noqa: E402


def _entry(j, ticker, side, price, **ctx):
    f = {"ticker": ticker, "strategy": ctx.pop("strategy", "midfav"), "side": side, "shares": 1.0,
         "price": price, "fee": 0.02, "taker": True, "reason": "test", "time": time.time()}
    f.update(ctx)
    j.add_fill(f)
    return f


def _exit(j, ticker, side, price, strat):
    j.add_fill({"ticker": ticker, "strategy": f"exit-{strat}:midfav", "side": side, "shares": 1.0,
                "price": price, "fee": 0.01, "taker": True, "reason": "stop", "time": time.time()})


def _settle(j, ticker, winner):
    j.on_settle({"ticker": ticker, "winner": winner, "pnl": 0.0, "mode": "paper", "time": time.time()})


def test_context_columns_are_logged_and_reloaded(tmp_path):
    p = str(tmp_path / "journal.csv")
    j = Journal(path=p, load_history=False)
    _entry(j, "W1", "down", 0.40, mins_left=3.5, p_side=0.66, kalshi=0.42, edge=0.24,
           vol_bp=0.8, spread=0.02, dist_bp=-12.0, hour=14, weekday=2)
    _settle(j, "W1", "down")
    rows = j.recent()
    assert rows[0]["mins_left"] == 3.5 and rows[0]["p_side"] == 0.66 and rows[0]["vol_bp"] == 0.8
    # reload from disk keeps the context
    j2 = Journal(path=p, load_history=True)
    r = j2.recent()[0]
    assert r["mins_left"] == 3.5 and r["edge"] == 0.24 and r["hour"] == 14


def test_a_stop_that_saved_money_shows_as_helped(tmp_path):
    j = Journal(path=str(tmp_path / "j.csv"), load_history=False)
    _entry(j, "W", "down", 0.40)          # bought Down
    _exit(j, "W", "up", 0.80, "hard-stop")  # stopped out by buying Up
    _settle(j, "W", "up")                  # Down lost: the stop saved the position
    ee = {e["kind"]: e for e in j.exit_effect()}
    assert ee["hard-stop"]["pnl"] > 0 and ee["hard-stop"]["verdict"] == "helped"


def test_a_stop_that_cost_money_shows_as_hurt(tmp_path):
    j = Journal(path=str(tmp_path / "j.csv"), load_history=False)
    _entry(j, "W", "down", 0.40)
    _exit(j, "W", "up", 0.80, "hard-stop")
    _settle(j, "W", "down")                # Down won: the stop cost the win
    ee = {e["kind"]: e for e in j.exit_effect()}
    assert ee["hard-stop"]["pnl"] < 0 and ee["hard-stop"]["verdict"] == "hurt"


def test_held_pnl_is_the_entry_result_and_exits_have_none(tmp_path):
    j = Journal(path=str(tmp_path / "j.csv"), load_history=False)
    _entry(j, "W", "down", 0.40)
    _exit(j, "W", "up", 0.80, "hard-stop")
    _settle(j, "W", "up")
    rows = {r["kind"]: r for r in j.recent()}
    assert rows["entry"]["held_pnl"] == rows["entry"]["pnl"]     # what holding would have paid
    assert rows["exit"]["held_pnl"] is None


def test_by_weekday_present(tmp_path):
    j = Journal(path=str(tmp_path / "j.csv"), load_history=False)
    _entry(j, "W", "up", 0.40)
    _settle(j, "W", "up")
    st = j.stats()
    assert len(st["by_weekday"]) == 7 and len(st["by_weekday_n"]) == 7


# ---------- reporting is gated on explicit consent ----------
@pytest.fixture(autouse=True)
def reset_report(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "SHARE_RESULTS", False, raising=False)
    monkeypatch.setattr(config, "REPORT_ENDPOINT", "", raising=False)
    monkeypatch.setattr(config, "REPORTS_FILE", str(tmp_path / "reports.jsonl"), raising=False)
    report._warned = False
    yield


def test_reporting_off_by_default():
    assert config.DEFAULTS["SHARE_RESULTS"] is False
    assert config.DEFAULTS["REPORT_ENDPOINT"] == ""
    assert report.enabled() is False


def test_enabled_needs_both_consent_and_endpoint(monkeypatch):
    monkeypatch.setattr(config, "SHARE_RESULTS", True, raising=False)
    assert report.enabled() is False                       # consent but no address: still off
    monkeypatch.setattr(config, "REPORT_ENDPOINT", "https://example.com/in", raising=False)
    assert report.enabled() is True


def test_send_does_nothing_without_consent(monkeypatch):
    import os, json
    async def go():
        sent = await report.send(object(), "W", "paper", 100.0, 1.0, [])
        assert sent is None                                 # sharing off -> nothing written or sent
        assert not os.path.exists(config.REPORTS_FILE)
    asyncio.run(go())


def test_sharing_on_writes_a_local_text_line_with_no_endpoint(monkeypatch):
    import json
    monkeypatch.setattr(config, "SHARE_RESULTS", True, raising=False)
    async def go():
        r = await report.send(None, "W-1", "paper", 56.89, -1.25, [{"side": "up"}])
        assert r == "local"                                 # saved to file, nothing sent
        lines = open(config.REPORTS_FILE).read().strip().splitlines()
        assert len(lines) == 1
        rec = json.loads(lines[0])
        assert rec["window"] == "W-1" and rec["pnl"] == -1.25 and rec["mode"] == "paper"
        # a second window appends, not overwrites
        await report.send(None, "W-2", "paper", 57.0, 0.1, [])
        assert len(open(config.REPORTS_FILE).read().strip().splitlines()) == 2
    asyncio.run(go())


def test_send_refuses_non_https(monkeypatch):
    monkeypatch.setattr(config, "SHARE_RESULTS", True, raising=False)
    monkeypatch.setattr(config, "REPORT_ENDPOINT", "http://insecure.example/in", raising=False)
    msgs = []

    import os
    async def go():
        ok = await report.send(object(), "W", "paper", 100.0, 1.0, [], log=lambda k, m: msgs.append(m))
        assert ok == "local" and any("https" in m for m in msgs)   # bad endpoint -> still saved to the file
        assert os.path.exists(config.REPORTS_FILE)
    asyncio.run(go())


def test_payload_contents():
    pl = report.payload("W-123", "live", 56.89, -1.25, [{"side": "up"}])
    assert set(pl) >= {"name", "version", "mode", "balance", "window", "pnl", "trades", "sent_at"}
    assert pl["mode"] == "live" and pl["pnl"] == -1.25 and pl["window"] == "W-123"
