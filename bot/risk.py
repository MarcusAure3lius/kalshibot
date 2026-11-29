"""Hard limits, all as a share of the account so they shrink and grow with it.

account value = cash + money currently tied up in this and the previous window's contracts.
It's measured at the start of each window, so spending during the window doesn't shrink
the limits mid-window.
"""
import datetime as dt

import config


class RiskManager:
    def __init__(self, start_balance, events=None):
        self.events = events or (lambda *a, **k: None)
        self.account = start_balance        # value the % limits are based on
        self.peak = start_balance
        self.day = dt.date.today()
        self.day_start = start_balance
        self.day_pnl = 0.0
        self.halted = False
        self.reason = ""
        self.relaxed = False                # paper nonstop: account-level stops off (never in live)

    # ---------- limits in dollars ----------
    def per_trade_usd(self):
        return config.RISK_PER_TRADE_PCT * self.account

    def per_window_usd(self):
        return config.MAX_WINDOW_PCT * self.account

    def daily_loss_usd(self):
        return config.DAILY_LOSS_PCT * self.day_start

    def daily_profit_usd(self):
        return config.DAILY_PROFIT_LOCK_PCT * self.day_start

    def set_account(self, value):
        """Called at each window open with cash + open positions."""
        self.account = max(0.0, value)
        if dt.date.today() != self.day:
            self._new_day()

    def _new_day(self):
        self.day, self.day_pnl, self.day_start = dt.date.today(), 0.0, self.account
        if self.halted and self.reason.startswith("Daily"):
            self.halted, self.reason = False, ""

    # ---------- results ----------
    def record(self, pnl, balance):
        if dt.date.today() != self.day:
            self._new_day()
        self.day_pnl += pnl
        self.peak = max(self.peak, balance)
        if self.relaxed:
            return
        if self.day_pnl <= -self.daily_loss_usd():
            self.halt(f"Daily loss limit hit ({self.day_pnl:+.2f}, limit "
                      f"{config.DAILY_LOSS_PCT:.0%} of ${self.day_start:.2f})")
        elif config.DAILY_PROFIT_LOCK_PCT and self.day_pnl >= self.daily_profit_usd():
            self.halt(f"Daily profit target reached ({self.day_pnl:+.2f}). Locked in until tomorrow.")
        elif balance < self.peak * (1 - config.MAX_DRAWDOWN_PCT):
            self.halt(f"Drawdown limit hit (peak ${self.peak:.2f}, now ${balance:.2f})")

    def halt(self, why):
        if not self.halted:
            self.events("halt", f"Stopped trading: {why}")
        self.halted, self.reason = True, why

    def room(self, window_spend, balance):
        """Dollars still allowed in this window."""
        if self.halted:
            return 0.0
        return max(0.0, min(self.per_window_usd() - window_spend, balance))

    def paced_window_usd(self, elapsed):
        """With pacing on, the window budget unlocks gradually: one trade's worth at the
        first allowed second, the full budget by the time quoting stops."""
        full = self.per_window_usd()
        if not config.PACE_BUDGET or elapsed is None:
            return full
        start = config.NO_TRADE_FIRST_S
        end = config.WINDOW_SECONDS - config.MAKER_STOP
        frac = min(1.0, max(0.0, (elapsed - start) / max(end - start, 1)))
        return min(full, self.per_trade_usd() + frac * (full - self.per_trade_usd()))

    def trade_budget(self, window_spend, balance, elapsed=None):
        """Dollars allowed for the next single order: 5% of the account (by default),
        never more than what's left of the (paced) window budget."""
        if self.halted:
            return 0.0
        left = self.paced_window_usd(elapsed) - window_spend
        return max(0.0, min(self.per_trade_usd(), left, balance))
