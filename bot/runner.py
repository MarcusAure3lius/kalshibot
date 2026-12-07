"""Bot controller used by the dashboard. Market data runs from launch so the chart is live
and the 60s pre-window average is ready; the Start button switches trading on and off."""
import asyncio
import collections
import csv
import json
import types
import os
import time

import aiohttp

import config
from bot.discipline import Discipline
from bot.engine import Engine
from bot.exchange import KalshiExchange, PaperExchange
from bot.journal import Journal
from bot.feeds import CompositeFeed, seed_sigma
from bot.kalshi import KalshiClient, friendly, is_ours
from bot.model import PriceSampler
from bot.recorder import Recorder
from bot.vault import Vault
from bot.risk import RiskManager
from bot.hourly_multi import HourlyMulti
from bot.hourly_pro import HourlyPro
from bot.coins import Coins
from bot.coins15 import Coins15, Coins15Scalp
from bot.altfeed import AltPrices
from bot import report


class Bot:
    def __init__(self):
        self.events = collections.deque(maxlen=150)
        self.feed = CompositeFeed()
        self.sampler = PriceSampler(halflife_s=config.VOL_HALFLIFE_S)
        self.rec = Recorder()
        self.trading = False
        self.status = "Starting up"
        self.error = ""
        self.ex = PaperExchange(self.event)
        self.ex_mode = "paper"
        self.risk = RiskManager(self.ex.balance, self.event)
        self.rules = Discipline(self.event)
        self.journal = Journal()
        self.engine = Engine(self.ex, self.risk, self.sampler, self.feed, self.event,
                             rules=self.rules, journal=self.journal)
        self._make_twin()
        self.books = None
        self.books_ts = 0.0
        self.path = collections.deque(maxlen=1200)       # (t, price, p_model, up_mid)
        self.equity = collections.deque(maxlen=500)
        self.btc_hist = collections.deque(maxlen=1440)    # (t, price) every 10s = 4 hours
        self.tape = collections.deque(maxlen=40)          # recent real Kalshi trades in this window
        self.flow = self._new_flow()                       # $ bought Up vs Down this window, per minute
        self.start_balance = self.ex.balance
        self.seen_trades = collections.deque(maxlen=3000)
        self._seen = set()
        self.session = None
        self.data = None
        self.fees = None
        self.pending_settle = set()
        self.official_checks = collections.deque(maxlen=20)   # (ticker, official, ours)
        self.since = int(time.time())                  # account stats count from here
        self.ex.on_fill = self.engine._on_fill
        self.hourly_multi = HourlyMulti(self.event)       # hourly ladder multi-buy DRAFT, paper money only, off by default
        self.hourly_pro = HourlyPro(self.event)            # BTC 1hr Pro: model-checked late favorite, paper money only, off by default
        self.hourly_pro.sampler = self.sampler
        self.coins = Coins(self.event)                    # ETH / SOL / XRP hourly favorite, each toggled on its own
        self.alts = AltPrices()                           # ETH / SOL / XRP prices for the dashboard charts (display only)
        self.coins15 = Coins15(self.event)                # ETH / SOL / XRP 15-minute late favorite, off to start
        self.coins15s = Coins15Scalp(self.event)          # ETH / SOL / XRP 15-minute Early Scalper, off to start, paper by default
        for _cb in self.coins.bots + self.coins15.bots + self.coins15s.bots:   # lets them trade real money through the live exchange
            _cb.bot = self
        self._saved = None
        config.ensure_history()
        self._load_activity()
        self._load_paper()

    # ---------- the BTC paper twin: setups switched to paper money trade pretend money beside the real ones ----------
    def _twin_event(self, kind, text, **data):
        if kind != "window":
            self.event(kind, "[BTC paper] " + text, **data)

    def _make_twin(self):
        quiet = lambda *a, **k: None
        self.paper_ex = PaperExchange(self._twin_event)
        self.paper_ex.mode_name = lambda: "btc-paper"
        self.paper_ex.vault = Vault("btc-paper")
        self.twin_state_file = os.path.join(config.HISTORY_DIR, "btc_paper_state.json")
        self.journal_twin = Journal(path=os.path.join(config.HISTORY_DIR, "journal_btc_paper.csv"), only_mode="btc-paper")
        self._twin_saved = None
        rows = self._history_rows("btc-paper")
        if rows:
            self.paper_ex.balance = rows[-1]["balance"]
            self.paper_ex.settled = rows
        try:                                              # open bets and balance survive a restart, like the paper account
            from bot.exchange import position_from_dict
            with open(self.twin_state_file) as f:
                st = json.load(f)
            self.paper_ex.balance = float(st.get("balance", self.paper_ex.balance))
            for tk, d in (st.get("positions") or {}).items():
                self.paper_ex.positions[tk] = position_from_dict(d)
            for f_ in st.get("open_fills") or []:
                self.journal_twin.add_fill(f_)
        except (OSError, ValueError):
            pass
        self.risk_twin = RiskManager(self.paper_ex.balance, self._twin_event)
        self.engine_twin = Engine(self.paper_ex, self.risk_twin, self.sampler, self.feed, self._twin_event,
                                  rules=Discipline(quiet), journal=self.journal_twin)
        self.engine_twin.twin = True
        self.engine.partner = self.engine_twin
        self.paper_ex.on_fill = self.engine_twin._on_fill

    def _save_twin(self):
        from bot.exchange import position_to_dict
        st = {"balance": round(self.paper_ex.balance, 6),
              "positions": {tk: position_to_dict(p) for tk, p in self.paper_ex.positions.items()
                            if p.shares["up"] > 0 or p.shares["down"] > 0},
              "open_fills": [{k: v for k, v in f.items() if k not in ("id", "historic")}
                             for f in self.journal_twin.fills if f.get("pnl") is None and not f.get("historic")]}
        blob = json.dumps(st, default=float)
        if blob == self._twin_saved:
            return
        try:
            tmp = self.twin_state_file + ".tmp"
            with open(tmp, "w") as f:
                f.write(blob)
            os.replace(tmp, self.twin_state_file)
            self._twin_saved = blob
        except OSError:
            pass

    # ---------- events ----------
    def event(self, kind, text, **data):
        if kind == "fill" and data.get("shares", 1) < 0.5:
            return                                  # tiny partial fills: counted, not logged
        self.events.appendleft({"t": time.time(), "kind": kind, "text": text})
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{kind}] {text}"
        print(line)
        try:
            with open(config.ACTIVITY_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": round(time.time(), 2), "kind": kind, "text": text,
                                    "mode": getattr(self, "ex_mode", "paper")}) + "\n")
        except OSError:
            pass
        try:
            os.makedirs(config.LOG_DIR, exist_ok=True)
            with open(os.path.join(config.LOG_DIR, f"kalbot-{time.strftime('%Y-%m-%d')}.log"), "a") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ---------- permanent history ----------
    def _load_activity(self):
        """Bring back the last activity lines so the blotter isn't empty after a restart or update."""
        try:
            with open(config.ACTIVITY_FILE, encoding="utf-8") as f:
                tail = collections.deque(f, maxlen=150)
            for line in tail:
                try:
                    e = json.loads(line)
                    self.events.appendleft({"t": e["t"], "kind": e["kind"], "text": e["text"]})
                except (ValueError, KeyError):
                    continue
        except OSError:
            pass

    def _history_rows(self, mode, since=0):
        rows = []
        try:
            with open(config.TRADE_LOG, newline="") as f:
                for r in csv.DictReader(f):
                    try:
                        if (r.get("mode") or "paper") != mode or float(r["time"]) < since:
                            continue
                        rows.append({"time": int(float(r["time"])), "ticker": r["ticker"], "winner": r["winner"],
                                     "up": float(r.get("up") or 0), "down": float(r.get("down") or 0),
                                     "cost": float(r.get("cost") or 0), "fees": float(r.get("fees") or 0),
                                     "paired": float(r.get("paired") or 0), "payout": float(r.get("payout") or 0),
                                     "pnl": float(r["pnl"]), "balance": float(r.get("balance") or 0), "mode": mode})
                    except (KeyError, ValueError):
                        continue
        except OSError:
            pass
        return rows[-300:]

    def _load_paper(self):
        """Paper account survives restarts and updates: balance, open bets and settled windows."""
        try:
            with open(config.STATE_FILE) as f:
                st = json.load(f)
        except (OSError, ValueError):
            return
        from bot.exchange import position_from_dict
        self.ex.balance = float(st.get("balance", self.ex.balance))
        self.start_balance = float(st.get("start_balance", self.ex.balance))
        self.since = float(st.get("since", self.since))
        for tk, d in (st.get("positions") or {}).items():
            self.ex.positions[tk] = position_from_dict(d)
        for f in st.get("open_fills") or []:
            self.journal.add_fill(f)
        self.ex.settled = self._history_rows("paper", self.since)
        self.risk = RiskManager(self.ex.balance, self.event)
        self.engine.risk = self.risk
        n = len(self.ex.positions)
        self.event("info", f"Restored paper account: balance ${self.ex.balance:.2f}, "
                           f"{len(self.ex.settled)} settled windows" + (f", {n} open bet{'s' * (n > 1)}" if n else ""))

    async def _report_window(self, ticker, pnl):
        """If the person opted in (SHARE_RESULTS + endpoint), send this window's summary. Never raises."""
        if not report.sharing_on():
            return
        try:
            mode = "paper" if not self.ex.live else self.ex_mode
            balance = self.ex.balance + self.ex.vault.locked
            trades = [t for t in self.journal.recent(50) if t.get("ticker") == ticker]
            await report.send(self.session, ticker, mode, balance, pnl, trades, log=self.event)
        except Exception:
            pass                                             # reporting must never affect trading

    def _save_paper(self):
        if self.ex.live:
            return
        from bot.exchange import position_to_dict
        st = {"balance": round(self.ex.balance, 6), "start_balance": self.start_balance, "since": self.since,
              "positions": {tk: position_to_dict(p) for tk, p in self.ex.positions.items()
                            if p.shares["up"] > 0 or p.shares["down"] > 0},
              "open_fills": [{k: v for k, v in f.items() if k not in ("id", "historic")}
                             for f in self.journal.fills if f.get("pnl") is None and not f.get("historic")],
              "saved": time.time()}
        blob = json.dumps(st, default=float)
        if blob.split('"saved"')[0] == (self._saved or "").split('"saved"')[0]:
            return
        try:
            tmp = config.STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                f.write(blob)
            os.replace(tmp, config.STATE_FILE)            # never leaves a half-written file
            self._saved = blob
        except OSError:
            pass

    async def _settle_restored(self):
        """Settle open bets that were restored from before a restart, once Kalshi has the result."""
        for _ in range(60):
            if self.engine.mkt:
                break
            await asyncio.sleep(1)
        cur = self.engine.mkt.ticker if self.engine.mkt else None
        for tk in list(dict.fromkeys(list(self.ex.positions) + list(self.paper_ex.positions))):
            if tk != cur:
                asyncio.create_task(self._settle(types.SimpleNamespace(ticker=tk, close=0)))

    # ---------- lifecycle ----------
    async def run(self):
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8))
        self.data = KalshiClient(self.session, "paper")
        try:
            self.sampler.seed_vol(await seed_sigma(self.session))
        except Exception as e:
            self.event("warn", f"Couldn't seed volatility ({e}); learning it live")
        try:
            self.fees = await self.data.fees()
        except Exception as e:
            self.event("warn", f"Couldn't read Kalshi fees ({e}); using 0.07")
            from bot.fees import FeeSchedule
            self.fees = FeeSchedule()
        self.status = "Watching the market. Press Start to trade."
        self.event("info", "Connected to market data")
        if self.feed.restored:
            self.event("info", f"Reusing the last price-feed calibration (gap ${self.feed.basis:+.2f}), so trading can start now")
        asyncio.create_task(self._settle_restored())
        await asyncio.gather(self.feed.run(), self._sample_loop(), self._market_loop(),
                             self._book_loop(), self._trades_loop(), self._trade_loop(),
                             self.hourly_multi.run(self.data, self.fees),
                             self.hourly_pro.run(self.data, self.fees),
                             self.coins.run(self.data, self.fees),
                             self.coins15.run(self.data, self.fees),
                             self.coins15s.run(self.data, self.fees),
                             self._alts_loop())

    async def _alts_loop(self):
        try:                                              # display only: never let it take the bot down
            await self.alts.run(self.session, self.data)
        except Exception as e:
            self.event("warn", f"ETH/SOL/XRP charts stopped ({e})")

    async def start(self):
        if self.trading:
            return
        self.error = ""
        mode = config.MODE
        try:
            if mode != self.ex_mode:
                await self.ex.cancel_market(self.engine.mkt) if self.engine.mkt else None
                if mode == "paper":
                    self.ex = PaperExchange(self.event)
                    self.ex_mode = "paper"
                    self._load_paper()
                else:
                    if not config.KALSHI_KEY_ID:
                        raise RuntimeError("Add your Kalshi API key in Settings first.")
                    client = KalshiClient(self.session, mode, config.KALSHI_KEY_ID)
                    ex = KalshiExchange(self.event, client, self._halt)
                    await ex.start()
                    self.ex = ex
                self.data = KalshiClient(self.session, mode)   # demo has its own markets
                self.ex_mode = mode
                self.risk = RiskManager(self.ex.balance, self.event)
                self.engine.ex, self.engine.risk = self.ex, self.risk
                if mode != "paper":
                    self.start_balance = self.ex.balance
                    self.since = int(time.time())
                    self.ex.settled = self._history_rows(mode)
                self.engine.mkt = None                          # re-pick market on this exchange
            elif self.ex.live:
                await self.ex.start()
        except FileNotFoundError:
            self.error = "No private key saved. Add it in Settings."
            return
        except Exception as e:
            self.error = friendly(e)
            self.event("warn", f"Couldn't start: {self.error}")
            return
        self.risk.halted, self.risk.reason = False, ""
        self.trading = True
        self.status = {"paper": "Paper trading", "demo": "Trading on Kalshi demo",
                       "live": "Trading with real money"}[mode]
        self.event("start", f"Started ({mode})")

    async def stop(self):
        if not self.trading:
            return
        self.trading = False
        await self.engine.pull_quotes()
        await self.engine_twin.pull_quotes()
        n = await self.ex.cancel_all()
        self.status = "Stopped. Open positions still settle normally."
        extra = f" ({n} on Kalshi)" if self.ex.live else ""
        self.event("stop", f"Stopped trading; resting bids canceled{extra}")

    def _halt(self, reason):
        """Called by the live exchange on a hard error (kill switch, blocked account...)."""
        self.risk.halt(reason)
        asyncio.ensure_future(self.stop())

    async def panic(self):
        """Stop and cancel every kalbot order on Kalshi, even if the bot thinks there are none."""
        was = self.trading
        await self.stop()
        if self.ex.live and not was:
            n = await self.ex.cancel_all()
            self.event("stop", f"Canceled {n} bot order{'s' if n != 1 else ''} on Kalshi")

    # ---------- live tools ----------
    def _live_client(self, mode):
        if not config.KALSHI_KEY_ID:
            raise RuntimeError("Add your Kalshi API key first.")
        return KalshiClient(self.session, mode, config.KALSHI_KEY_ID)

    async def check_connection(self, mode):
        """Read-only check: key works, clock OK, exchange open, where the money is."""
        c = self._live_client(mode)
        st = await c.exchange_status()
        bal = await c.balance_info()
        resting = await c.resting_orders()
        pos = await c.positions()
        crypto = bal["shards"].get(config.CRYPTO_SHARD) if bal["shards"] else bal["total"]
        return {"ok": True, "mode": mode, "trading_active": st.get("trading_active"),
                "cash_total": bal["total"], "cash_crypto": crypto, "shards": bal["shards"],
                "open_orders": len(resting), "bot_orders": sum(1 for o in resting if is_ours(o)),
                "positions": len(pos), "clock_skew": round(c.clock_skew, 1)}

    async def test_order(self, mode):
        """Place one post-only contract far from the market, read it back, cancel it."""
        c = self._live_client(mode)
        m = self.engine.mkt if (self.engine.mkt and self.data.base == c.base) else await c.current_market(self.fees)
        if not m:
            raise RuntimeError("No open window right now. Try again in a minute.")
        books = await c.books(m.ticker)
        up, down = books["up"], books["down"]
        if (up.best_bid or 0) >= 0.05:
            side, price = "up", 0.01
        elif (down.best_bid or 0) >= 0.05:
            side, price = "down", 0.01
        else:
            raise RuntimeError("The market is too close to 0 or 100 for a safe test order. Try next window.")
        r = await c.place(m, side, price, 1, "good_till_canceled", post_only=True,
                          expiration=int(time.time()) + 60)
        rid = r["order_id"]
        seen = await c.order(rid)
        await c.cancel(rid, m.ticker)
        after = await c.order(rid)
        self.event("info", f"Test order placed and canceled on Kalshi {mode} ({side.title()} 1 at 1¢)")
        return {"ok": True, "ticker": m.ticker, "side": side, "placed_status": seen.get("status"),
                "final_status": after.get("status")}

    async def move_funds(self, mode, dollars):
        c = self._live_client(mode)
        bal = await c.balance_info()
        main = bal["shards"].get(0, 0.0)
        if dollars <= 0 or dollars > main + 1e-9:
            raise RuntimeError(f"You can move up to ${main:.2f} from your main balance.")
        r = await c.transfer_to_shard(dollars, config.CRYPTO_SHARD, from_shard=0)
        self.event("info", f"Moved ${dollars:.2f} to Kalshi's crypto shard")
        return {"ok": True, "transfer_id": r.get("transfer_id")}

    def reset_paper(self):
        if self.trading or self.ex_mode != "paper":
            return False
        self.ex = PaperExchange(self.event)
        self.ex.vault.reset()                              # paper vault only; live and demo are untouched
        self.risk = RiskManager(self.ex.balance, self.event)
        self.engine.ex, self.engine.risk = self.ex, self.risk
        self.start_balance = self.ex.balance
        self.since = int(time.time())
        self.equity.clear()
        self._saved = None
        self._save_paper()
        self.event("info", f"Paper account reset to ${self.ex.balance:.2f}")
        return True

    # ---------- loops ----------
    async def _sample_loop(self):
        while True:
            raw = self.feed.raw
            if raw is not None:
                self.sampler.add(raw)
            await asyncio.sleep(1 - time.time() % 1)

    async def _market_loop(self):
        while True:
            try:
                m = self.engine.mkt
                if m is None or time.time() >= m.close:
                    new = await self.data.current_market(self.fees)
                    if new and (m is None or new.ticker != m.ticker):
                        old = m
                        await self.engine.set_market(new)
                        await self.engine_twin.set_market(new)
                        self.rec.market(new)
                        self.path.clear()
                        self.tape.clear()
                        self.flow = self._new_flow()
                        self.books = None
                        if old:
                            asyncio.create_task(self._settle(old))
                elif m.strike is None and time.time() > m.open:
                    fresh = await self.data.market(m.ticker)
                    if fresh.get("floor_strike"):
                        m.strike = float(fresh["floor_strike"])
                        self.engine.strike_proxy = None
                        self.engine_twin.strike_proxy = None
            except Exception as e:
                self.event("warn", f"Market lookup failed: {e}")
            await asyncio.sleep(2)

    async def _book_loop(self):
        while True:
            m = self.engine.mkt
            if m:
                try:
                    self.books = await self.data.books(m.ticker)
                    self.books_ts = time.time()
                except Exception as e:
                    self.event("warn", f"Order book fetch failed: {e}")
                    await asyncio.sleep(2)
            await asyncio.sleep(config.LOOP_SECONDS)

    async def _trades_loop(self):
        while True:
            m = self.engine.mkt
            if m:
                try:
                    first = m.ticker != getattr(self, "_flow_ticker", None)   # catch up on the whole window once
                    trades = await self.data.trades_since(m.ticker, m.open if first else time.time() - 30,
                                                          pages=10 if first else 1)
                    self._flow_ticker = m.ticker
                    for t in reversed(trades):                 # oldest first
                        tid = t.get("trade_id")
                        if tid in self._seen:
                            continue
                        self._seen.add(tid)
                        self.seen_trades.append(tid)
                        if len(self._seen) > 2500:
                            self._seen = set(self.seen_trades)
                        self.rec.trade(t)
                        self._tape_add(t)
                        if self.trading:
                            self.ex.on_trade(t)
                            if self.ex.live:
                                self.paper_ex.on_trade(t)
                except Exception as e:
                    self.event("warn", f"Trade fetch failed: {e}")
            await asyncio.sleep(1)

    async def _trade_loop(self):
        last_tick = last_sync = 0
        while True:
            await asyncio.sleep(config.LOOP_SECONDS)
            m, books, raw = self.engine.mkt, self.books, self.feed.raw
            if not m or not books or raw is None:
                continue
            now = time.time()
            ok = self.feed.fresh() and now - self.books_ts < 5
            try:
                if self.trading:
                    await self.engine.step(now, raw, books, feed_ok=ok)
                    if self.ex.live:                       # setups on paper money trade here, beside the real ones
                        await self.engine_twin.step(now, raw, books, feed_ok=ok)
                    if now - last_sync > (1 if self.ex.live else 2):
                        await self.ex.sync()
                        if self.ex.live:
                            await self.paper_ex.sync()
                        last_sync = now
                else:
                    self.engine.estimate(now, raw, books) if now < m.close else None
                self.engine.scan(now, raw, books, self.trading)
            except Exception as e:
                self.event("warn", f"Engine error: {e}")
            if now - last_tick >= 1:
                last_tick = now
                self._save_paper()
                self._save_twin()
                self.rec.tick(raw, books)
                up = books["up"]
                mid = (up.best_bid + up.best_ask) / 2 if up.best_bid and up.best_ask else None
                self.path.append((round(now, 1), round(self.feed.price, 2), self.engine.p_up, mid))
                if not self.btc_hist or now - self.btc_hist[-1][0] >= 10:
                    self.btc_hist.append((round(now), round(self.feed.price, 2)))
                if not self.equity or now - self.equity[-1][0] > 30:
                    self.equity.append((now, round(self._equity_now(), 2)))

    async def _settle(self, mkt):
        await asyncio.sleep(max(0, mkt.close - time.time()) + 5)
        for _ in range(120):
            try:
                winner, official = await self.data.result(mkt.ticker)
            except Exception:
                winner = None
            if winner:
                self.rec.resolve(mkt.ticker, winner, official)
                try:
                    tp = await self.paper_ex.settle(mkt, winner, official)
                    if tp is not None:
                        self.risk_twin.record(tp, self.paper_ex.balance + self.paper_ex.vault.locked)
                        if self.paper_ex.settled:
                            self.journal_twin.on_settle(self.paper_ex.settled[-1])
                        self._save_twin()
                        self.event("settle", f"[BTC paper] {mkt.ticker} settled {winner.title()}: "
                                             f"{'+' if tp >= 0 else '-'}${abs(tp):.2f}")
                except Exception as e:
                    self.event("warn", f"[BTC paper] couldn't settle {mkt.ticker} ({e})")
                pnl = await self.ex.settle(mkt, winner, official)
                off = f" at ${official:,.2f}" if official else ""
                if pnl is None:
                    self.event("settle", f"{mkt.ticker} settled {winner.title()}{off}. No position.")
                else:
                    self.risk.record(pnl, self.ex.balance + self.ex.vault.locked)   # locked profit still counts as yours
                    self.rules.record_window(pnl, self.risk.account)
                    if self.ex.settled:
                        self.journal.on_settle(self.ex.settled[-1])
                    self._save_paper()
                    self.event("settle", f"{mkt.ticker} settled {winner.title()}: "
                                         f"{'+' if pnl >= 0 else '-'}${abs(pnl):.2f}{off}")
                    await self._report_window(mkt.ticker, pnl)
                return
            await asyncio.sleep(15)
        self.event("warn", f"{mkt.ticker} not settled after 30 min")

    @staticmethod
    def _new_flow():
        return {"up": 0.0, "down": 0.0, "up_n": 0, "down_n": 0, "minutes": [[0.0, 0.0] for _ in range(15)]}

    def _tape_add(self, t):
        """Real Kalshi trades for the dashboard: who bought which side, how many, at what price."""
        try:
            side = "up" if t.get("taker_side") == "yes" else "down"
            price = float(t["yes_price_dollars"] if side == "up" else t["no_price_dollars"])
            size = float(t.get("count_fp") or t.get("count") or 0)
            from bot.exchange import _iso_ts
            when = _iso_ts(t.get("created_time"))
            self.tape.appendleft({"t": when, "side": side, "price": price, "size": size, "usd": round(size * price, 2)})
            m = self.engine.mkt
            if m and t.get("ticker") == m.ticker:
                usd = size * price
                self.flow[side] += usd
                self.flow[side + "_n"] += 1
                i = min(14, max(0, int((when - m.open) // 60)))
                self.flow["minutes"][i][0 if side == "up" else 1] += usd
        except (KeyError, ValueError, TypeError):
            pass

    def _position(self, m, b, ex=None):
        """The bet that's open right now, in plain numbers."""
        pos = (ex or self.ex).positions.get(m.ticker) if m else None
        if not pos or (pos.shares["up"] < 1e-9 and pos.shares["down"] < 1e-9):
            return None
        up, dn = pos.shares["up"], pos.shares["down"]
        cost = sum(pos.cost.values())
        side = "up" if up >= dn else "down"
        bid = b[side].best_bid if b else None
        paired = min(up, dn)
        open_n = abs(up - dn)
        worth = paired + (open_n * bid if bid is not None else 0)
        strat = ", ".join(sorted({k for k, v in pos.by_strategy.items() if v > 0 and not k.startswith("exit")}))
        return {"side": side, "contracts": round(open_n, 2), "paired": round(paired, 2),
                "avg": round(pos.cost[side] / pos.shares[side], 4) if pos.shares[side] else None,
                "cost": round(cost, 2), "if_up": round(up - cost, 2), "if_down": round(dn - cost, 2),
                "worth": round(worth, 2), "unrealized": round(worth - cost, 2) if bid is not None else None,
                "strategy": strat}

    def _open_bets(self):
        """Everything else that is open or waiting to fill, beyond the BTC bet: coins, 15-minute coins, ladder."""
        rows = []
        for b in self.coins.bots + self.coins15.bots + self.coins15s.bots + [self.hourly_multi, self.hourly_pro]:
            try:
                rows += b.open_bets()
            except Exception:
                pass
        rows += self._twin_open_bets()
        return rows

    def _twin_open_bets(self):
        """The BTC setups on paper money: what they hold and any bid waiting to fill."""
        m, rows = self.engine_twin.mkt, []
        if not m:
            return rows
        label = f"above ${m.strike:,.2f}" if m.strike else "BTC 15m"
        P = self._position(m, self.books, self.paper_ex) if self.books else None
        if P:
            rows.append({"kind": "held", "name": "BTC 15m", "real": False, "ticker": m.ticker, "label": label,
                         "side": P["side"], "contracts": P["contracts"], "paired": P["paired"], "avg": P["avg"],
                         "cost": P["cost"], "if_up": P["if_up"], "if_down": P["if_down"], "worth": P["worth"],
                         "unrealized": P["unrealized"], "close": m.close})
        for strat, pe in self.engine_twin.pending.items():
            rows.append({"kind": "bid", "name": "BTC 15m", "real": False, "ticker": m.ticker, "label": label,
                         "side": pe["side"], "price": pe["price"], "contracts": pe["shares"], "close": m.close})
        return rows

    # ---------- dashboard state ----------
    def idle_for_update(self, now=None):
        """(ok, why): safe to stop, update and restart? Nothing open, nothing resting, and either not
        trading or early in a window, well before any setup can buy."""
        now = now or time.time()
        if any(p.shares["up"] > 0 or p.shares["down"] > 0 for p in self.ex.positions.values()):
            return False, "a position is open"
        if self.ex.orders or self.engine.pending:
            return False, "an order is resting"
        if self.paper_ex.orders or self.engine_twin.pending or any(
                p.shares["up"] > 0 or p.shares["down"] > 0 for p in self.paper_ex.positions.values()):
            return False, "a paper bet is open"
        m = self.engine.mkt
        if self.trading and m:
            elapsed = now - m.open
            if not (10 <= elapsed <= max(30, config.EARLIEST_ENTRY_MIN * 60 - 30)):
                return False, "waiting for the start of the next window"
        return True, ""

    def _equity_now(self):
        marks = 0.0
        for p in self.ex.positions.values():
            marks += sum(p.cost.values())                 # value open positions at cost
        return self.ex.balance + marks + self.ex.vault.locked

    def _status_text(self):
        if self.trading and not self.feed.calibrated:
            nxt = (int(time.time()) // 900 + 1) * 900
            return (f"Calibrating against Kalshi's index. Trading starts with the "
                    f"{time.strftime('%I:%M %p', time.localtime(nxt)).lstrip('0')} window")
        return self.status

    def state(self, light=False):
        """Everything the dashboard shows. light=True leaves out the slow-changing, heavy parts
        (history, stats, the full price path) so frequent updates stay small and smooth."""
        m, b = self.engine.mkt, self.books
        now = time.time()
        rows = list(self.ex.settled)[-50:]
        pnl_total = sum(r["pnl"] for r in rows)
        traded = [r for r in self.ex.settled if r.get("time", 0) >= self.since]
        win = None
        if m:
            pos = self.ex.positions.get(m.ticker)
            quotes = [{"side": o["side"], "price": o["price"], "size": o["left"]}
                      for o in self.ex.orders.values() if o["mkt"].ticker == m.ticker]
            win = {
                "ticker": m.ticker, "open": m.open, "close": m.close, "strike": m.strike,
                "p_up": self.engine.p_up, "p_model": self.engine.p_model,
                "up": _bbo(b["up"]) if b else None, "down": _bbo(b["down"]) if b else None,
                "pos": {"up": pos.shares["up"], "down": pos.shares["down"],
                        "cost_up": round(pos.cost["up"], 2), "cost_down": round(pos.cost["down"], 2),
                        "cost": round(sum(pos.cost.values()), 2), "fees": round(pos.fees, 3)} if pos else None,
                "quotes": quotes,
                "path": list(self.path) if not light else None,
                "path_tail": list(self.path)[-6:],
                "signal": self.engine.last_signal,
                "book": b["up"].top(6) if b else None,
            }
        try:
            rules = self.rules.status(now, self.risk.account, self.sampler.sigma(), m.ticker if m else None, self.risk)
        except Exception:
            rules = []
        out = {
            "now": now, "trading": self.trading, "mode": self.ex_mode if self.trading else config.MODE,
            "status": self.risk.reason or self._status_text(), "halted": self.risk.halted, "error": self.error,
            "price": self.feed.price, "basis": round(self.feed.basis, 2),
            "sources": {k: {"price": s.price, "fresh": s.fresh()} for k, s in self.feed.sources.items()},
            "sigma": self.sampler.sigma(),
            "calibrated": self.feed.calibrated,
            "next_window": (int(now) // 900 + 1) * 900,
            "limits": {"window": round(self.risk.per_window_usd(), 2), "daily": round(self.risk.daily_loss_usd(), 2),
                       "trade": round(self.risk.per_trade_usd(), 2), "trade_pct": config.RISK_PER_TRADE_PCT,
                       "max_inv": config.MAKER_MAX_INV, "sizing": config.SIZING_MODE},
            "window": win,
            "account": {"balance": round(self.ex.balance, 2), "equity": round(self._equity_now(), 2),
                        "start": self.start_balance, "today": round(self.risk.day_pnl, 2),
                        "windows": len(traded), "wins": sum(1 for r in traded if r["pnl"] > 0),
                        "pnl": round(sum(r["pnl"] for r in traded), 2), "live": self.ex.live,
                        "vault": round(self.ex.vault.locked, 2), "vault_pending": round(self.ex.vault.pending, 2)},
            "events": list(self.events)[:60],
            "live": self.ex.live_status(),
            "rules": rules,
            "entry_note": self.engine.entry_note if self.trading else "press Start to trade",
            "setups": self.engine.setups,
            "hourly_multi": self.hourly_multi.state(),
            "hourly_pro": self.hourly_pro.state(),
            "coins": self.coins.state(),
            "coins15": self.coins15.state(),
            "coins15s": self.coins15s.state(),
            "alts": self.alts.state(),
            "entry": self.engine.entry_report(),
            "pending": [{"strategy": k, "side": v["side"], "price": v["price"], "shares": v["shares"],
                         "filled": v["counted"], "left_s": max(0, config.ENTRY_WAIT_S - (now - v["placed"]))}
                        for k, v in self.engine.pending.items()],
            "position": self._position(m, b),
            "open_bets": self._open_bets(),
            "last_action": self.engine.last_action,
            "tape": list(self.tape)[:25],
            "flow": {"up": round(self.flow["up"], 2), "down": round(self.flow["down"], 2),
                     "up_n": self.flow["up_n"], "down_n": self.flow["down_n"],
                     "minutes": [[round(a, 2), round(b, 2)] for a, b in self.flow["minutes"]]},
            "light": light,
            "history_dir": config.HISTORY_DIR,
        }
        if not light:
            out.update({
                "btc_hist": list(self.btc_hist),
                "btc_paper": {"balance": round(self.paper_ex.balance + self.paper_ex.vault.locked, 2),
                              "perf": self.journal_twin.stats(), "trades": self.journal_twin.recent(100),
                              "periods": self.journal_twin.periods(now, "btc-paper")},
                "perf": self.journal.stats(),
                "reliability": self.journal.reliability(now),
                "trades": self.journal.recent(300),
                "periods": self.journal.periods(now, "paper" if not self.ex.live else self.ex_mode),
                "settled": list(reversed(rows)),
                "equity": list(self.equity),
                "checks": [{"ticker": t, "official": o, "ours": round(e, 2)} for t, o, e in self.official_checks],
            })
        return out


def _bbo(book):
    return {"bid": book.best_bid, "ask": book.best_ask}
