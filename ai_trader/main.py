"""The hourly loop. Run it from the AI BOT page, or: python main.py  (add --once for a single check now)"""
import dataclasses
import logging
import logging.handlers
import os
import sys
import threading
import time

import ccxt

import config
import risk_engine
from ai_agent import AIAgent
from data_fetcher import DataError, DataFetcher
from execution_engine import ExecutionEngine, LiveBroker, PaperBroker, Store, Unknown, notify

log = logging.getLogger("trader")


class Bot:
    def __init__(self, cfg, data=None, broker=None, agent=None):
        self.store = Store(cfg.db_path, cfg.mode)
        self.data = data or DataFetcher(cfg)
        self.stop = threading.Event()
        self.broker = broker or (PaperBroker(cfg, self.store, self.data) if cfg.paper else LiveBroker(cfg))
        fees = None if cfg.fees_from_env else self.broker.fees()
        if fees:                                      # the account's real rates beat the defaults
            cfg = dataclasses.replace(cfg, maker_fee=max(0.0, fees[0]), taker_fee=fees[1])
            self.broker.cfg = self.data.cfg = cfg
        self.cfg = cfg
        self.agent = agent or AIAgent(cfg)
        self.engine = ExecutionEngine(cfg, self.store, self.broker, self.data, self.stop)
        self.last_equity = 0.0

    def check_equity(self):
        """Record equity and trip the kill switch when the day's drawdown reaches the limit."""
        bid, ask = self.data.ticker()
        price = (bid + ask) / 2
        equity, btc = self.broker.equity(price), self.broker.held()
        self.store.put("account", {"t": time.time(), "btc": btc, "price": price, "swap": self.cfg.can_short,
                                   "cash": equity if self.cfg.can_short else equity - btc * price})
        state, tripped = risk_engine.update_kill_switch(self.store.get("kill"), equity, time.time(), self.cfg)
        self.store.put("kill", state)
        self.store.save_equity(equity)
        self.last_equity = time.time()
        if tripped:
            self.engine.alert(f"KILL SWITCH: down {self.cfg.max_drawdown:.0%} today. No new trades for "
                              f"{self.cfg.halt_hours:g} hours. An open position keeps its stop.")
        return equity, risk_engine.halted(state, time.time())

    def cycle(self):
        """One full check, in the order the rules require."""
        self.store.put("status", "Checking the account")
        blocked = self.engine.reconcile()
        equity, halted = self.check_equity()
        if halted:
            return self.finish("Kill switch is on, so the AI was not asked.")
        self.store.put("status", "Reading the market")
        snap = self.data.snapshot()
        self.store.put("status", "Asking the AI")
        decision, raw = self.agent.decide(snap)
        if self.stop.is_set():
            return self.finish("Stopped before trading.")
        book = self.data.book()                       # prices moved while it was thinking
        price = (book["bid"] + book["ask"]) / 2
        plan = risk_engine.evaluate(decision, price, snap["structure_1h"]["atr"], book["spread"], equity, self.cfg,
                                    position_open=bool(self.engine.pos or blocked), halted=halted,
                                    min_amount=self.engine.min_size(price))
        if plan.approved:
            self.store.put("status", "Placing the trade")
            verdict = self.engine.open_trade(plan)
        else:
            verdict = decision["reasoning"] if decision.get("error") else " ".join(plan.reasons + ([blocked] if blocked and blocked not in plan.reasons
                                               and decision["action"] != "WAIT" else []))
        self.store.save_decision(decision, verdict, snap, raw)
        if decision.get("error"):
            notify(self.cfg, f"ERROR: {decision['reasoning']}")
        return self.finish(verdict)

    def finish(self, text):
        self.store.put("last_check", {"t": time.time(), "text": text})
        log.info("cycle: %s", text)
        return text

    def guarded(self, fn, what):
        """A failure is logged and alerted (once per ten minutes), and the loop carries on."""
        try:
            return fn()
        except (ccxt.BaseError, DataError, Unknown) as e:
            text = f"{what} failed: {type(e).__name__}: {str(e)[:200]}"
        except Exception as e:
            log.exception("%s crashed", what)
            text = f"{what} crashed: {type(e).__name__}: {str(e)[:200]}"
        log.error(text)
        if time.time() - self.store.get("last_error", {"t": 0})["t"] > 600:
            notify(self.cfg, f"ERROR: {text}")
        self.store.put("last_error", {"t": time.time(), "text": text})
        return None

    def run(self):
        self.store.put("last_error", {"t": 0, "text": ""})
        self.guarded(self.engine.reconcile, "Startup check")
        due = next_wake(time.time())
        while not self.stop.is_set():
            self.store.put("status", f"Waiting for the {time.strftime('%H:%M:%S', time.localtime(due))} check")
            self.stop.wait(max(0.0, min(config.POLL_SECONDS, due - time.time())))
            if self.stop.is_set():
                break
            if time.time() >= due:
                self.guarded(self.cycle, "The hourly check")
                due = next_wake(time.time())
            if self.engine.pos:
                self.guarded(self.engine.manage, "Position check")
            if time.time() - self.last_equity > 60:
                self.guarded(self.check_equity, "Equity check")
        self.store.put("status", "Stopped")


def next_wake(now):
    """Five seconds after the next candle closes."""
    return (int((now - config.WAKE_DELAY) // config.CANDLE_SECONDS) + 1) * config.CANDLE_SECONDS + config.WAKE_DELAY


def lock():
    """Only one copy may run. The lock is released by the system when the program ends."""
    f = open(os.path.join(config.DATA_DIR, "bot.lock"), "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("The AI bot is already running.")
    return f


def main():
    os.makedirs(config.DATA_DIR, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(os.path.join(config.DATA_DIR, "bot.log"), maxBytes=2_000_000,
                                                   backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[handler, logging.StreamHandler()])
    log.setLevel(logging.INFO)
    held = lock()
    try:
        cfg = config.load()
    except config.ConfigError as e:
        sys.exit(f"Settings problem: {e}")
    bot = Bot(cfg)
    log.info("started: %s, %s on %s, %s", cfg.mode.upper(), cfg.symbol, cfg.exchange, cfg.ai_model)
    if "--once" in sys.argv:
        print(bot.guarded(bot.cycle, "The check") or bot.store.get("last_error")["text"])
        return
    if "--managed" in sys.argv:                       # started by the dashboard: stop when it closes the pipe
        def watch():
            sys.stdin.buffer.read()
            bot.stop.set()
        threading.Thread(target=watch, daemon=True).start()
    try:
        bot.run()
    except KeyboardInterrupt:
        bot.stop.set()
        bot.store.put("status", "Stopped")
    held.close()


if __name__ == "__main__":
    main()
