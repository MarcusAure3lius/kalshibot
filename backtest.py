"""Replay what the bot recorded (data/*.jsonl) through the same engine with paper fills.

    python backtest.py                     # every recorded day
    python backtest.py data/2026-11-28.jsonl
Change settings in the dashboard (they're saved to settings.json), then re-run to compare.
"""
import asyncio
import glob
import json
import sys

import config
from bot.engine import Engine
from bot.exchange import PaperExchange
from bot.fees import FeeSchedule
from bot.kalshi import Market, OrderBook
from bot.model import PriceSampler
from bot.risk import RiskManager


class Basis:
    """Stand-in for the live feed's basis learner."""
    def __init__(self):
        self.basis, self.hist = 0.0, []

    @property
    def calibrated(self):
        return bool(self.hist)

    def learn_basis(self, official, ours):
        self.hist = (self.hist + [official - ours])[-12:]
        self.basis = sorted(self.hist)[len(self.hist) // 2]


def book(top):
    return OrderBook(bids={p: s for p, s in top["b"]}, asks={p: s for p, s in top["a"]})


async def run(paths):
    config.TRADE_LOG = config.TRADE_LOG.replace("trades.csv", "backtest_trades.csv")
    config.VAULT_FILE = config.VAULT_FILE.replace("vault.json", "backtest_vault.json")   # never touch the real vault
    quiet = lambda *a, **k: None
    ex = PaperExchange(quiet)
    ex.vault.reset()
    risk = RiskManager(ex.balance)
    sampler = PriceSampler(halflife_s=config.VOL_HALFLIFE_S)
    engine = Engine(ex, risk, sampler, Basis(), quiet)
    markets, results, last_sec = {}, [], None
    for path in paths:
        for line in open(path):
            e = json.loads(line)
            k, t = e["k"], e["t"]
            if k == "market":
                d = e["m"]
                d["fees"] = FeeSchedule(**d["fees"])
                d["ranges"] = [tuple(r) for r in d["ranges"]]
                m = Market(**d)
                markets[m.ticker] = m
                await engine.set_market(m)
            elif k == "tick" and engine.mkt:
                if int(t) != last_sec:
                    sampler.add(e["raw"], t)
                    last_sec = int(t)
                await engine.step(t, e["raw"], {"up": book(e["up"]), "down": book(e["down"])})
            elif k == "trade":
                ex.on_trade(e["tr"])
            elif k == "resolve" and e["ticker"] in markets:
                pnl = await ex.settle(markets[e["ticker"]], e["winner"])
                if pnl is not None:
                    risk.record(pnl, ex.balance + ex.vault.locked)
                    results.append(pnl)
    print(f"windows traded: {len(results)}   profitable: {sum(r > 0 for r in results)}")
    print(f"profit locked in the vault: {ex.vault.locked:.2f}   (tradable cash {ex.balance:.2f})")
    print(f"total P&L: {sum(results):+.2f}   final balance: {ex.balance + ex.vault.locked:.2f}   "
          f"{'HALTED: ' + risk.reason if risk.halted else ''}")
    print(f"per-window detail: {config.TRADE_LOG}")


if __name__ == "__main__":
    files = sys.argv[1:] or sorted(glob.glob(f"{config.DATA_DIR}/*.jsonl"))
    if not files:
        sys.exit("No recorded data yet. Run the bot for a while first.")
    asyncio.run(run(files))
