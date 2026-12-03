"""Turn the downloaded data into one row per (window, minute) where a side was priced 65-75¢
with 5 to 1 minutes left. Columns hold the candidate "bot confidence" readings and the outcome.

python midfav_build.py  ->  data_midfav/rows.csv.gz
"""
import datetime as dt, gzip, json, math, os, statistics, sys
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bot.model import prob_up   # the bot's own model, unchanged

D = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data_midfav")
LO, HI = 0.65, 0.75
L = 60
VOL_MULT = 1.15


def ts(iso):
    return int(dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def fee(p):
    return math.ceil(0.07 * p * (1 - p) * 100 - 1e-9) / 100


def main():
    ms = sorted(json.load(open(os.path.join(D, "markets.json"))), key=lambda m: m["open_time"])
    C = json.load(gzip.open(os.path.join(D, "candles.json.gz"), "rt"))
    B = {int(k): v for k, v in json.load(gzip.open(os.path.join(D, "btc.json.gz"), "rt")).items()}

    # EWMA variance of 1-minute log returns (half-life 15 min), keyed by minute start
    var, ewvar, prev = {}, None, None
    a = 1 - 0.5 ** (1 / 15)
    for t in sorted(B):
        c = B[t][3]
        if prev is not None and t - prev[0] == 60:
            r2 = math.log(c / prev[1]) ** 2
            ewvar = r2 if ewvar is None else (1 - a) * ewvar + a * r2
        prev = (t, c)
        var[t] = ewvar

    def btc_at(t):            # Coinbase price at second t (close of the minute ending at t)
        r = B.get(t - 60)
        return r[3] if r else None

    basis_hist, rows = [], []
    for m in ms:
        op, cl = ts(m["open_time"]), ts(m["close_time"])
        strike = m["floor_strike"]
        pre = B.get(op - 60)
        if strike and pre:
            basis_hist.append((pre[0] + pre[3]) / 2 - strike)   # Coinbase minus BRTI, the minute before open
        basis = statistics.median(basis_hist[-8:]) if basis_hist else 0.0
        cand = {r[0]: r for r in C.get(m["ticker"], [])}
        if not strike or not cand:
            continue
        k_cb = strike + basis
        up_won = m["result"] == "yes"
        for s in (300, 240, 180, 120, 60):
            t = cl - s
            r = cand.get(t)
            if not r or r[1] is None or r[2] is None:
                continue
            ybid, yask = r[1], r[2]
            books = {"up": (ybid, yask), "down": (1 - yask, 1 - ybid)}
            for side, (bid, ask) in books.items():
                if not (LO - 1e-9 <= ask <= HI + 1e-9) or bid <= 0:
                    continue
                px, v = btc_at(t), var.get(t - 60)
                if px is None or not v:
                    continue
                sig = math.sqrt(v / 60)                       # per second
                x = math.log(px / k_cb)
                p_up = prob_up(x, s, sig * VOL_MULT, L)
                p_side = p_up if side == "up" else 1 - p_up
                sd = sig * VOL_MULT * math.sqrt((s - L) + L / 3)
                z = (x if side == "up" else -x) / sd
                sgn = 1 if side == "up" else -1

                def move(back):            # BTC move over the last `back` seconds, toward our side, in sd units
                    old = btc_at(t - back)
                    return None if old is None else sgn * math.log(px / old) / (sig * math.sqrt(back))

                def kmid(back):            # our side's Kalshi mid `back` seconds ago
                    q = cand.get(t - back)
                    if not q or q[1] is None or q[2] is None:
                        return None
                    um = (q[1] + q[2]) / 2
                    return um if side == "up" else 1 - um
                mid = (bid + ask) / 2
                k1, k2 = kmid(60), kmid(120)
                # take-profit: does our side's bid reach 98¢ in a later minute of this window?
                tp = False
                for s2 in range(s - 60, -1, -60):
                    q = cand.get(cl - s2)
                    if q:
                        hi_bid = q[3] if side == "up" else (1 - q[6] if q[6] is not None else None)
                        if hi_bid is not None and hi_bid >= 0.98:
                            tp = True; break
                won = up_won if side == "up" else not up_won
                rows.append(dict(ticker=m["ticker"], t=t, s=s, side=side, ask=ask, bid=bid, spread=round(ask - bid, 4),
                                 vol_min=r[7], p_side=p_side, edge=p_side - ask, z=z,
                                 btc1=move(60), btc2=move(120), sig_bp=sig * 1e4,
                                 k1=None if k1 is None else mid - k1, k2=None if k2 is None else mid - k2,
                                 won=int(won), tp=int(tp), fee=fee(ask)))
    df = pd.DataFrame(rows)
    df.to_csv(os.path.join(D, "rows.csv.gz"), index=False)
    print(len(df), "rows from", df.ticker.nunique(), "windows")


if __name__ == "__main__":
    main()
