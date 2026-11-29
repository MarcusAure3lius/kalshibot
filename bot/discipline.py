"""The rules gate. Every new entry has to pass every rule, every time. No exceptions, no
"just this once". Exits are never blocked by these rules: protecting a position always runs.

Rules:
  schedule      trading hours, trading days, daily blackout times (local time)
  cooldown      pause after N losing windows in a row
  weekly stop   no new trades for the rest of the week after a set loss
  trade caps    max new entries per window and per day
  volatility    skip when BTC is too quiet or too wild
  per order     spread, depth at the best price, slippage
  confirmation  a signal must hold steady for N seconds before acting on it
"""
import datetime as dt
import time

import config

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def _ranges(text):
    out = []
    for part in (text or "").split(","):
        part = part.strip()
        if "-" not in part:
            continue
        a, b = part.split("-", 1)
        try:
            ha, ma = (int(x) for x in a.strip().split(":"))
            hb, mb = (int(x) for x in b.strip().split(":"))
        except ValueError:
            continue
        out.append((ha * 60 + ma, hb * 60 + mb))
    return out


def _in_ranges(minute, ranges):
    for a, b in ranges:
        if a <= b and a <= minute <= b:
            return True
        if a > b and (minute >= a or minute <= b):          # wraps past midnight
            return True
    return False


class Discipline:
    def __init__(self, events=None, clock=time.time):
        self.events = events or (lambda *a, **k: None)
        self.clock = clock
        self.window_entries = {}          # ticker -> entries
        self.day = None
        self.day_entries = 0
        self.loss_streak = 0
        self.paused_until = 0.0
        self.week = None
        self.week_start_value = None
        self.week_pnl = 0.0
        self.weekly_stop = False
        self.signal_since = {}            # key -> first time the signal was seen (confirmation)
        self.last_block = ("", 0.0)
        self.relaxed = False              # paper nonstop: streak pause, weekly stop, day cap off

    # ---------- bookkeeping ----------
    def _roll(self, now, account):
        d = dt.datetime.fromtimestamp(now)
        if d.date() != self.day:
            self.day, self.day_entries = d.date(), 0
        wk = d.isocalendar()[:2]
        if wk != self.week:
            self.week, self.week_pnl, self.weekly_stop = wk, 0.0, False
            self.week_start_value = account

    def record_entry(self, ticker, now=None):
        now = now or self.clock()
        self.window_entries[ticker] = self.window_entries.get(ticker, 0) + 1
        self.day_entries += 1

    def record_window(self, pnl, account, now=None):
        """Called when a traded window settles."""
        now = now or self.clock()
        self._roll(now, account)
        self.week_pnl += pnl
        if pnl < 0:
            self.loss_streak += 1
            if config.MAX_LOSS_STREAK and self.loss_streak >= config.MAX_LOSS_STREAK and not self.relaxed:
                self.paused_until = now + config.COOLDOWN_MIN * 60
                self.events("pause", f"{self.loss_streak} losing windows in a row. Pausing new trades "
                                     f"for {config.COOLDOWN_MIN} min.")
                self.loss_streak = 0
        elif pnl > 0:
            self.loss_streak = 0
        if (config.WEEKLY_LOSS_PCT and self.week_start_value
                and self.week_pnl <= -config.WEEKLY_LOSS_PCT * self.week_start_value and not self.weekly_stop
                and not self.relaxed):
            self.weekly_stop = True
            self.events("halt", f"Weekly loss limit hit ({self.week_pnl:+.2f}). No new trades until next week.")

    # ---------- checks ----------
    def schedule_ok(self, now):
        d = dt.datetime.fromtimestamp(now)
        minute = d.hour * 60 + d.minute
        days = [x.strip()[:3].title() for x in config.TRADE_DAYS.split(",") if x.strip()]
        if days and DAYS[d.weekday()] not in days:
            return False, f"{DAYS[d.weekday()]} isn't a trading day"
        hours = _ranges(config.TRADE_HOURS)
        if hours and not _in_ranges(minute, hours):
            return False, f"outside trading hours ({config.TRADE_HOURS})"
        if _in_ranges(minute, _ranges(config.BLACKOUTS)):
            return False, "blackout time"
        return True, "open"

    def can_enter(self, now, account, sigma=None):
        """Account-level rules for any new entry. Returns (ok, reason)."""
        self._roll(now, account)
        ok, why = self.schedule_ok(now)
        if not ok:
            return False, why
        if self.relaxed:
            pass
        elif now < self.paused_until:
            return False, f"cooling off after a losing streak until {time.strftime('%H:%M', time.localtime(self.paused_until))}"
        elif self.weekly_stop:
            return False, "weekly loss limit reached"
        elif config.MAX_TRADES_PER_DAY and self.day_entries >= config.MAX_TRADES_PER_DAY:
            return False, f"daily trade cap reached ({self.day_entries})"
        if sigma:
            bp = sigma * 1e4
            if bp < config.VOL_MIN_BP:
                return False, f"BTC too quiet ({bp:.2f}bp/s)"
            if bp > config.VOL_MAX_BP:
                return False, f"BTC too wild ({bp:.2f}bp/s)"
        return True, "ok"

    def window_cap(self):
        return config.PAPER_MAX_TRADES_PER_WINDOW if self.relaxed else config.MAX_TRADES_PER_WINDOW

    def window_ok(self, ticker):
        n = self.window_entries.get(ticker, 0)
        if self.window_cap() and n >= self.window_cap():
            return False, f"window trade cap reached ({n})"
        return True, "ok"

    def book_ok(self, book):
        """Per-order market quality: spread and depth at the best price."""
        if book.best_ask is None or book.best_bid is None:
            return False, "no two-sided market"
        spread = book.best_ask - book.best_bid
        if spread > config.MAX_SPREAD + 1e-9:
            return False, f"spread {spread * 100:.1f}¢ too wide"
        depth = book.asks.get(book.best_ask, 0)
        if depth < config.MIN_DEPTH:
            return False, f"only {depth:.0f} contracts at the best price"
        return True, "ok"

    def confirmed(self, key, present, now, hold_s):
        """True once `present` has been true continuously for hold_s seconds."""
        if not present:
            self.signal_since.pop(key, None)
            return False
        first = self.signal_since.setdefault(key, now)
        return now - first >= hold_s

    def note_block(self, reason, now):
        """Log a blocked entry at most once a minute per reason, so the log stays readable."""
        last, t = self.last_block
        if reason != last or now - t > 60:
            self.last_block = (reason, now)
            self.events("block", f"Entry skipped: {reason}")

    # ---------- dashboard ----------
    def status(self, now, account, sigma, ticker, risk):
        rows = []
        off = "off in paper nonstop"
        if self.relaxed:
            rows.append({"name": "Paper nonstop", "ok": True, "detail": "trades until you press Stop or money runs out"})
        ok, why = self.schedule_ok(now)
        rows.append({"name": "Schedule", "ok": ok, "detail": why if not ok else f"{config.TRADE_HOURS}, {config.TRADE_DAYS}"})
        cool = now < self.paused_until and not self.relaxed
        rows.append({"name": "Loss streak", "ok": not cool,
                     "detail": (f"paused until {time.strftime('%H:%M', time.localtime(self.paused_until))}" if cool
                                else f"{self.loss_streak} in a row" + (f" ({off})" if self.relaxed else f" of {config.MAX_LOSS_STREAK}"))})
        if self.relaxed:
            rows.append({"name": "Daily result", "ok": not risk.halted,
                         "detail": risk.reason if risk.halted else f"{risk.day_pnl:+.2f} (stops {off})"})
        else:
            rows.append({"name": "Daily result", "ok": not risk.halted,
                         "detail": (risk.reason if risk.halted else
                                    f"{risk.day_pnl:+.2f} (stop {-risk.daily_loss_usd():+.2f}"
                                    + (f", lock {risk.daily_profit_usd():+.2f})" if config.DAILY_PROFIT_LOCK_PCT else ")"))})
        rows.append({"name": "Weekly result", "ok": not self.weekly_stop or self.relaxed,
                     "detail": f"{self.week_pnl:+.2f}" + (f" ({off})" if self.relaxed else f" (stop at -{config.WEEKLY_LOSS_PCT:.0%})")})
        n_day = self.day_entries
        rows.append({"name": "Entries today", "ok": self.relaxed or n_day < config.MAX_TRADES_PER_DAY,
                     "detail": f"{n_day}" + (" (no cap)" if self.relaxed else f" of {config.MAX_TRADES_PER_DAY}")})
        n_win = self.window_entries.get(ticker, 0) if ticker else 0
        rows.append({"name": "Entries this window", "ok": n_win < self.window_cap(), "detail": f"{n_win} of {self.window_cap()}"})
        if sigma:
            bp = sigma * 1e4
            rows.append({"name": "Volatility", "ok": config.VOL_MIN_BP <= bp <= config.VOL_MAX_BP,
                         "detail": f"{bp:.2f}bp/s (allowed {config.VOL_MIN_BP}-{config.VOL_MAX_BP})"})
        return rows
