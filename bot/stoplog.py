"""Stop-loss scorecard: for every stop-out, what holding to settlement would have done instead.

Each stop is written down when it fires (waiting_for_result), and finished once Kalshi settles the market:
  stopped_pnl = what the closed trade actually made or lost (entry, the stop's buy cost and fee)
  held_pnl    = what the same contract would have made holding to the end (win $1, lose $0, minus the entry)
  difference  = stopped_pnl - held_pnl: positive means the stop saved that much, negative means it cost that much.
Rows go to stop_loss_log.csv in the history folder. Unfinished stops are kept in stop_loss_pending.json
so a restart doesn't lose them."""
import csv
import json
import os
import time

import config

FIELDS = ["time", "mode", "coin", "ticker", "side", "contracts", "entry", "stop_cents", "stop_buy_cost",
          "left_s", "winner", "stopped_pnl", "held_pnl", "difference", "verdict"]


def _paths():
    d = config.HISTORY_DIR
    return os.path.join(d, "stop_loss_log.csv"), os.path.join(d, "stop_loss_pending.json")


def _load_pending(tag):
    try:
        with open(_paths()[1]) as f:
            return json.load(f).get(tag, {})
    except (OSError, ValueError):
        return {}


def _save_pending(tag, pend):
    path = _paths()[1]
    try:
        with open(path) as f:
            allp = json.load(f)
    except (OSError, ValueError):
        allp = {}
    allp[tag] = pend
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w") as f:
            json.dump(allp, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass


class StopLog:
    def __init__(self, tag, coin):
        self.tag, self.coin = tag, coin
        self.pending = _load_pending(tag)             # ticker -> record

    def add(self, ticker, real, side, n, entry, stop_cost, left_s, close):
        r = self.pending.get(ticker)
        if r:                                         # a partial fill retried: add to the same stop
            r["contracts"] += n
            r["stop_buy_cost"] = round(r["stop_buy_cost"] + stop_cost, 4)
        else:
            self.pending[ticker] = dict(time=int(time.time()), mode="real" if real else "paper", coin=self.coin,
                                        ticker=ticker, side=side, contracts=n, entry=round(entry, 4),
                                        stop_cents=int(round(config.C15_STOP_LOSS * 100)),
                                        stop_buy_cost=round(stop_cost, 4), left_s=int(left_s), close=close)
        _save_pending(self.tag, self.pending)

    def due(self, now):
        return [tk for tk, r in self.pending.items() if now >= (r.get("close") or 0) + 5]

    def finish(self, ticker, winner):
        """Score a stop once the market has settled. Returns the finished row."""
        r = self.pending.pop(ticker, None)
        if not r:
            return None
        n, entry = r["contracts"], r["entry"]
        stopped = n * 1.0 - r["stop_buy_cost"] - entry * n
        held = (n if winner == r["side"] else 0.0) - entry * n
        diff = stopped - held
        row = {k: r.get(k) for k in FIELDS}
        row.update(winner=winner, stopped_pnl=round(stopped, 4), held_pnl=round(held, 4),
                   difference=round(diff, 4), verdict="saved" if diff > 1e-9 else "cost" if diff < -1e-9 else "even")
        path = _paths()[0]
        new = not os.path.exists(path)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", newline="") as f:
                w = csv.DictWriter(f, FIELDS)
                if new:
                    w.writeheader()
                w.writerow(row)
        except OSError:
            pass
        _save_pending(self.tag, self.pending)
        return row


def summary():
    """Totals across every scored stop: how many saved or cost money and the net effect."""
    out = {"stops": 0, "saved": 0, "cost": 0, "even": 0, "net": 0.0, "by_coin": {}}
    try:
        with open(_paths()[0], newline="") as f:
            for r in csv.DictReader(f):
                d = float(r["difference"])
                out["stops"] += 1
                out[r["verdict"]] = out.get(r["verdict"], 0) + 1
                out["net"] += d
                c = out["by_coin"].setdefault(r["coin"], {"stops": 0, "net": 0.0})
                c["stops"] += 1
                c["net"] += d
    except (OSError, ValueError, KeyError):
        pass
    out["net"] = round(out["net"], 2)
    return out
