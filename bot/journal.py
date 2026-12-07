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


PRICE_BUCKETS = [(0, 0.80, "<80¢"), (0.80, 0.85, "80–85¢"), (0.85, 0.90, "85–90¢"),
                 (0.90, 0.95, "90–95¢"), (0.95, 1.01, "95¢+")]
VOL_BUCKETS = [(0, 0.8, "calm"), (0.8, 1.5, "normal"), (1.5, 1e9, "wild")]        # BTC 1-min moves, bp/s-ish
TIME_BLOCKS = [(0, 6, "overnight"), (6, 12, "morning"), (12, 18, "afternoon"), (18, 24, "evening")]

MECHANISM = {
    "scalper": "Buys a side that fell early and sells a bounce. Outside backtests of 15-minute BTC markets found buy-the-dip strategies mostly lose, so judge it strictly and expect to need many trades.",
    "hourly": "Favorite-longshot bias: across prediction markets, longshots are overbet and favorites "
              "underpriced, so a resting bid on a strong favorite tends to earn a small edge. A "
              "documented reason to expect it to persist.",
    "latefav": "Leans on the same favorite-underpricing idea as the hourly, but in the noisier "
               "15-minute market where speed matters more. Judge it strictly.",
    "midfav": "No documented standalone edge — it buys mid-priced favorites late. Treat any result as "
              "a pattern until it's large and steady across different conditions.",
    "momentum": "Bets a late move keeps going to settlement. Short-term BTC moves are close to random, "
                "so a lasting edge here would be surprising — hold it to a high bar.",
}


def _edge_c(trades):
    c = sum(t.get("contracts", 1) for t in trades)
    return round(sum(t["pnl"] for t in trades) / c * 100, 2) if c else None


def _group_edges(trades, key, buckets):
    out = []
    for lo, hi, lb in buckets:
        g = [t for t in trades if t.get(key) is not None and lo <= t[key] < hi]
        if g:
            out.append({"label": lb, "n": len(g), "edge_c": _edge_c(g)})
    return out


def _setup_reliability(name, trades, has_markout=False, has_vol=False, mechanism=""):
    trades = sorted([t for t in trades if t.get("pnl") is not None], key=lambda t: t.get("time") or 0)
    n = len(trades)
    base = {"name": name, "n": n, "mechanism": mechanism, "has_markout": has_markout, "has_vol": has_vol}
    if n == 0:
        return {**base, "verdict": "no settled trades yet"}
    pnls = [t["pnl"] for t in trades]
    contracts = sum(t.get("contracts", 1) for t in trades)
    net = sum(pnls)
    edge_c = round(net / contracts * 100, 2) if contracts else None
    win_rate = sum(1 for p in pnls if p > 0) / n
    mean = net / n
    sd = math.sqrt(sum((p - mean) ** 2 for p in pnls) / (n - 1)) if n > 1 else 0.0
    eq = peak = dd = 0.0
    cur = mx = 0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
        cur = cur + 1 if p < 0 else 0
        mx = max(mx, cur)
    k = max(1, math.ceil(n * 0.05))
    tail = sum(sorted(pnls)[:k]) / k                                  # mean of the worst ~5%
    calib = []
    for lo, hi, lb in PRICE_BUCKETS:
        g = [t for t in trades if lo <= t["price"] < hi]
        if g:
            calib.append({"bucket": lb, "n": len(g), "avg_price": round(sum(t["price"] for t in g) / len(g), 3),
                          "win_rate": round(sum(1 for t in g if t["pnl"] > 0) / len(g), 3)})
    vol = _group_edges(trades, "vol_bp", VOL_BUCKETS) if has_vol else []
    tod = []
    for lo, hi, lb in TIME_BLOCKS:
        g = [t for t in trades if t.get("hour") is not None and lo <= t["hour"] < hi]
        if g:
            tod.append({"label": lb, "n": len(g), "edge_c": _edge_c(g)})
    we = [t for t in trades if t.get("weekday") in (5, 6)]
    wd = [t for t in trades if t.get("weekday") in (0, 1, 2, 3, 4)]
    week = []
    if wd:
        week.append({"label": "weekday", "n": len(wd), "edge_c": _edge_c(wd)})
    if we:
        week.append({"label": "weekend", "n": len(we), "edge_c": _edge_c(we)})
    half = n // 2
    split = None
    if n >= 8:
        split = {"first": _edge_c(trades[:half]), "second": _edge_c(trades[half:])}
    times = [t["time"] for t in trades if t.get("time")]
    span_days = round((max(times) - min(times)) / 86400, 1) if len(times) > 1 else 0
    cal_days = len({time.localtime(t).tm_yday for t in times}) if times else 0
    hours_seen = len({t["hour"] for t in trades if t.get("hour") is not None})
    mo30 = [t["mo30"] for t in trades if t.get("mo30") is not None]
    verdict = _verdict(n, edge_c, split, span_days)
    return {**base, "contracts": round(contracts, 1), "net": round(net, 2), "edge_c": edge_c,
            "win_rate": round(win_rate, 3), "mean": round(mean, 3), "sd": round(sd, 3),
            "consistency": round(mean / sd, 2) if sd > 0 else None,
            "worst": round(min(pnls), 2), "best": round(max(pnls), 2), "max_drawdown": round(dd, 2),
            "losing_streak": mx, "tail5": round(tail, 2),
            "markout30": round(sum(mo30) / len(mo30), 2) if mo30 else None,
            "calibration": calib, "by_vol": vol, "by_time": tod, "by_week": week, "split": split,
            "span_days": span_days, "cal_days": cal_days, "hours_seen": hours_seen, "verdict": verdict}


def _verdict(n, edge_c, split, span_days):
    if n < 30:
        return f"Only {n} trades — too few to tell an edge from luck. A few hundred is the rough minimum."
    if split and split["first"] is not None and split["second"] is not None and \
            (split["first"] > 0) != (split["second"] > 0):
        return ("The edge flips sign between the first and second half of the trades — not stable yet. "
                "Treat it as unproven until both halves agree.")
    if span_days < 3:
        return (f"Covers only about {span_days} days of one market mood. Needs more varied conditions "
                f"(up, down and flat BTC) before the number means much.")
    if edge_c is not None and edge_c <= 0:
        return f"Net {edge_c:+.1f}¢ a contract after fees — not currently making money."
    both = " and both halves are positive" if split and split["first"] and split["second"] and \
        split["first"] > 0 and split["second"] > 0 else ""
    return f"Holding up so far: {edge_c:+.1f}¢ a contract over {n} trades across ~{span_days} days{both}. Keep watching."


class Journal:
    def __init__(self, path=None, load_history=True, only_mode=None):
        self.path = path or config.JOURNAL_FILE
        self.only_mode = only_mode       # a paper twin keeps only its own account's windows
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
                            rm = r.get("mode") or "paper"
                            if (self.only_mode and rm != self.only_mode) or (not self.only_mode and rm == "btc-paper"):
                                continue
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

    def reliability(self, now, hourly_rows=None):
        """Per-setup read on whether an edge is real, not just how big it looks. Built from the
        logged entry fills (15-minute setups) and the hourly's settled rows."""
        by = defaultdict(list)
        for f in self.fills:
            st = f.get("strategy", "")
            if st.startswith("exit-") or f.get("pnl") is None or f.get("price") is None:
                continue
            by[root(st)].append({"time": f.get("time"), "price": f["price"], "pnl": f["pnl"],
                                  "contracts": f.get("shares") or 1, "vol_bp": f.get("vol_bp"),
                                  "hour": f.get("hour"), "weekday": f.get("weekday"), "mo30": f.get("mo30")})
        setups = [_setup_reliability(name, trades, has_markout=True, has_vol=True,
                                     mechanism=MECHANISM.get(name, ""))
                  for name, trades in by.items()]
        if hourly_rows:                                    # hourly: one strategy per settled row
            def _num(v):                                    # CSV-loaded rows carry strings
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return None
            trades = []
            for r in hourly_rows:
                up, dn, cost, pnl = _num(r.get("up")) or 0, _num(r.get("down")) or 0, _num(r.get("cost")) or 0, _num(r.get("pnl")) or 0
                c = max(up, dn) or 1
                t = _num(r.get("time"))
                lt = time.localtime(t) if t else None
                trades.append({"time": t, "price": (cost / c) if c else None, "pnl": pnl,
                               "contracts": c, "vol_bp": None, "mo30": None,
                               "hour": lt.tm_hour if lt else None, "weekday": lt.tm_wday if lt else None})
            trades = [t for t in trades if t["price"] is not None]
            if trades:
                setups.append(_setup_reliability("hourly", trades, has_markout=False, has_vol=True,
                                                 mechanism=MECHANISM.get("hourly", "")))
        setups.sort(key=lambda s: -s["n"])
        return {"setups": setups,
                "gap": "Only trades that actually filled are counted here. The bids that were placed "
                       "and never filled aren't logged yet, so fill rate and selection bias aren't "
                       "measured. Market-condition coverage grows only as the bot keeps running."}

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
