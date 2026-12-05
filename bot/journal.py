"""Trade journal and performance stats. Every fill is written down with why it happened, how
good the price was (markout), and, once the window settles, what it earned.

Per-fill profit at settlement: (1 if its side won else 0) * contracts - cost (price + fee).
Exit fills are credited back to the setup that opened the position, so each setup's numbers
include how its exits went.
"""
import csv
import math
import os
import time
from collections import defaultdict

import config

MARKOUTS = (5, 30)


def root(strategy):
    """'exit-stop-loss:momentum' -> 'momentum'; 'momentum' -> 'momentum'."""
    return strategy.split(":", 1)[1] if ":" in strategy else strategy


class Journal:
    def __init__(self, path=None, load_history=True):
        self.path = path or config.JOURNAL_FILE
        self.fills = []                  # dicts
        self.windows = []                # settled rows from the exchange
        self._pending = []               # fills waiting for markouts
        if load_history:
            self._load()

    # ---------- recording ----------
    def add_fill(self, f):
        f = dict(f)
        f.setdefault("time", time.time())
        f["id"] = len(self.fills)
        for h in MARKOUTS:
            f[f"mo{h}"] = None
        f["pnl"] = None
        self.fills.append(f)
        self._pending.append(f)

    def update_markouts(self, now, ticker, books):
        """Markout = how far the price moved in your favour h seconds after the fill (in ¢).
        Positive means you bought well; consistently negative means faster traders are
        filling you right before the price moves against you."""
        keep = []
        for f in self._pending:
            if f["ticker"] != ticker:
                if now - f["time"] < max(MARKOUTS) + 60:
                    keep.append(f)
                continue
            b = books[f["side"]]
            mid = (b.best_bid + b.best_ask) / 2 if b.best_bid is not None and b.best_ask is not None else None
            for h in MARKOUTS:
                if f[f"mo{h}"] is None and now - f["time"] >= h and mid is not None:
                    f[f"mo{h}"] = round((mid - f["price"]) * 100, 2)
            if any(f[f"mo{h}"] is None for h in MARKOUTS) and now - f["time"] < max(MARKOUTS) + 60:
                keep.append(f)
        self._pending = keep

    def on_settle(self, row):
        """row = the exchange's settled-window row (ticker, winner, pnl, ...)."""
        self.windows.append(row)
        for f in self.fills:
            if f["ticker"] == row["ticker"] and f["pnl"] is None:
                f["pnl"] = round((f["shares"] if f["side"] == row["winner"] else 0) - f["shares"] * f["price"] - f["fee"], 4)
                self._write(f)

    # ---------- persistence ----------
    CONTEXT = ["mins_left", "p_side", "kalshi", "edge", "vol_bp", "spread", "dist_bp", "hour", "weekday"]
    FIELDS = (["time", "ticker", "strategy", "side", "shares", "price", "fee", "taker", "reason"]
              + CONTEXT + ["mo5", "mo30", "pnl"])

    def _write(self, f):
        try:
            new = not os.path.exists(self.path)
            with open(self.path, "a", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=self.FIELDS, extrasaction="ignore")
                if new:
                    w.writeheader()
                w.writerow(f)
        except OSError:
            pass

    def _load(self):
        """Bring back settled history so stats survive restarts."""
        try:
            if os.path.exists(config.TRADE_LOG):
                with open(config.TRADE_LOG) as fh:
                    for r in csv.DictReader(fh):
                        try:
                            self.windows.append({"time": int(float(r["time"])), "ticker": r["ticker"], "winner": r["winner"],
                                                 "pnl": float(r["pnl"]), "cost": float(r.get("cost") or 0),
                                                 "mode": r.get("mode") or "paper", "historic": True})
                        except (KeyError, ValueError):
                            continue
            if os.path.exists(self.path):
                with open(self.path) as fh:
                    for r in csv.DictReader(fh):
                        try:
                            f = {k: r.get(k) for k in self.FIELDS}
                            for k in ("time", "shares", "price", "fee"):
                                f[k] = float(f[k])
                            for k in ("mo5", "mo30", "pnl", "mins_left", "p_side", "kalshi",
                                      "edge", "vol_bp", "spread", "dist_bp"):
                                f[k] = float(f[k]) if f.get(k) not in ("", None) else None
                            for k in ("hour", "weekday"):
                                f[k] = int(float(f[k])) if f.get(k) not in ("", None) else None
                            f["taker"] = str(f["taker"]) == "True"
                            f["historic"] = True
                            self.fills.append(f)
                        except (KeyError, ValueError):
                            continue
        except OSError:
            pass

    # ---------- profit by period ----------
    def periods(self, now, mode="paper"):
        """Profit for today, this week (from Monday), this month and all time, for one mode."""
        lt = time.localtime(now)
        day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        week0 = day0 - lt.tm_wday * 86400
        month0 = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
        out = {}
        for name, t0 in (("today", day0), ("week", week0), ("month", month0), ("all", 0)):
            rows = [w for w in self.windows if w.get("pnl") is not None and (w.get("mode") or "paper") == mode
                    and w.get("time", 0) >= t0]
            out[name] = {"pnl": round(sum(w["pnl"] for w in rows), 2), "windows": len(rows),
                         "wins": sum(1 for w in rows if w["pnl"] > 0),
                         "series": [[w["time"], round(w["pnl"], 2)] for w in rows][-200:]}
        return out

    # ---------- stats ----------
    def stats(self):
        w = [x for x in self.windows if x.get("pnl") is not None]
        pnls = [x["pnl"] for x in w]
        wins = [p for p in pnls if p > 0]
        losses = [p for p in pnls if p < 0]
        eq, peak, dd = 0.0, 0.0, 0.0
        for p in pnls:
            eq += p
            peak = max(peak, eq)
            dd = min(dd, eq - peak)
        streak, kind = 0, None
        for p in reversed(pnls):
            k = "win" if p > 0 else "loss" if p < 0 else None
            if k is None:
                continue
            if kind is None:
                kind = k
            if k != kind:
                break
            streak += 1
        n = len(pnls)
        avg = sum(pnls) / n if n else 0.0
        sd = math.sqrt(sum((p - avg) ** 2 for p in pnls) / (n - 1)) if n > 1 else 0.0
        out = {
            "windows": n, "wins": len(wins), "losses": len(losses),
            "win_rate": len(wins) / n if n else None,
            "total": round(sum(pnls), 2),
            "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
            "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
            "profit_factor": round(sum(wins) / -sum(losses), 2) if losses and wins else None,
            "expectancy": round(avg, 3) if n else None,
            "consistency": round(avg / sd, 2) if sd > 0 else None,     # per-window mean / stdev
            "max_drawdown": round(dd, 2),
            "best": round(max(pnls), 2) if pnls else None,
            "worst": round(min(pnls), 2) if pnls else None,
            "streak": f"{streak} {kind}{'s' if streak != 1 else ''}" if kind else "",
        }
        # by setup, from per-fill results
        by = defaultdict(lambda: {"fills": 0, "contracts": 0.0, "pnl": 0.0, "open": 0, "mo5": [], "mo30": [],
                                  "won": 0, "done": 0})
        for f in self.fills:
            s = by[root(f["strategy"])]
            s["fills"] += 1
            s["contracts"] += f["shares"]
            if f.get("pnl") is None:
                s["open"] += 1
            else:
                s["pnl"] += f["pnl"]
                if not f["strategy"].startswith("exit"):
                    s["done"] += 1
                    s["won"] += 1 if f["pnl"] > 0 else 0
            for h in MARKOUTS:
                if f.get(f"mo{h}") is not None and not f["strategy"].startswith("exit"):
                    s[f"mo{h}"].append(f[f"mo{h}"])
        out["by_strategy"] = [{"name": k, "fills": v["fills"], "contracts": round(v["contracts"], 2), "pnl": round(v["pnl"], 2),
                               "open": v["open"], "won": v["won"], "done": v["done"],
                               "win_rate": round(v["won"] / v["done"], 3) if v["done"] else None,
                               "mo5": round(sum(v["mo5"]) / len(v["mo5"]), 2) if v["mo5"] else None,
                               "mo30": round(sum(v["mo30"]) / len(v["mo30"]), 2) if v["mo30"] else None}
                              for k, v in sorted(by.items(), key=lambda kv: -kv[1]["contracts"])]
        exits = defaultdict(int)
        for f in self.fills:
            if f["strategy"].startswith("exit-"):
                exits[f["strategy"].split(":")[0][5:]] += 1
        out["exits"] = dict(exits)
        hours = [0.0] * 24
        hours_n = [0] * 24
        for x in w:
            hh = time.localtime(x["time"] - 900).tm_hour
            hours[hh] += x["pnl"]
            hours_n[hh] += 1
        out["by_hour"] = [round(h, 2) for h in hours]
        out["by_hour_n"] = hours_n
        days = [0.0] * 7
        days_n = [0] * 7
        for x in w:
            dd = time.localtime(x["time"] - 900).tm_wday
            days[dd] += x["pnl"]
            days_n[dd] += 1
        out["by_weekday"] = [round(d, 2) for d in days]
        out["by_weekday_n"] = days_n
        out["exit_effect"] = self.exit_effect()
        return out

    def exit_effect(self):
        """For each exit kind (stop, take-profit, ...), how it did against simply holding to
        settlement. An exit fill's own settled P&L IS its effect vs holding: 1 Down + 1 Up pays a
        fixed $1, so a positive number means that exit saved money, negative means it cost money."""
        agg = defaultdict(lambda: {"count": 0, "pnl": 0.0, "saved": 0, "cost": 0})
        for f in self.fills:
            st = f.get("strategy", "")
            if not st.startswith("exit-") or f.get("pnl") is None:
                continue
            kind = st.split(":")[0][5:]            # exit-hard-stop:midfav -> hard-stop
            a = agg[kind]
            a["count"] += 1
            a["pnl"] += f["pnl"]
            a["saved" if f["pnl"] > 0 else "cost"] += 1
        return [{"kind": k, "count": v["count"], "pnl": round(v["pnl"], 2),
                 "saved": v["saved"], "cost": v["cost"],
                 "verdict": ("helped" if v["pnl"] > 0.01 else "hurt" if v["pnl"] < -0.01 else "even")}
                for k, v in sorted(agg.items(), key=lambda kv: kv[1]["pnl"])]

    def recent(self, n=200):
        """Settled fills, newest first, with their trade context, for the Data tab's table.
        Entry fills carry held_pnl = their own settled result, i.e. what holding to settlement paid."""
        rows = []
        for f in self.fills:
            if f.get("pnl") is None:
                continue
            is_exit = f.get("strategy", "").startswith("exit-")
            exit_kind = f.get("strategy", "").split(":")[0][5:] if is_exit else None   # hard-stop / take-profit
            rows.append({"time": f.get("time"), "ticker": f.get("ticker"), "setup": root(f.get("strategy", "")),
                         "kind": "exit" if is_exit else "entry", "exit_kind": exit_kind, "side": f.get("side"),
                         "price": f.get("price"), "shares": f.get("shares"),
                         "mins_left": f.get("mins_left"), "p_side": f.get("p_side"), "kalshi": f.get("kalshi"),
                         "edge": f.get("edge"), "vol_bp": f.get("vol_bp"), "spread": f.get("spread"),
                         "dist_bp": f.get("dist_bp"), "hour": f.get("hour"), "weekday": f.get("weekday"),
                         "reason": f.get("reason"), "mo30": f.get("mo30"), "pnl": f.get("pnl"),
                         "held_pnl": None if is_exit else f.get("pnl")})
        return rows[::-1][:n]
