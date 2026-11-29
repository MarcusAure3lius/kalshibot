import os
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
os.makedirs(os.path.join(DATA, "hist"), exist_ok=True)
import numpy as np, pandas as pd
df = pd.read_pickle(os.path.join(DATA, "model_rows.pkl"))
fav_up = df.mid >= .5
df["fav_ask"] = np.where(fav_up, df.ask, 1 - df.bid)                 # price to buy the favorite now
df["fav_win"] = np.where(fav_up, df.y, 1 - df.y)
df["fee"] = 0.07 * df.fav_ask * (1 - df.fav_ask)
df["pnl"] = df.fav_win - df.fav_ask - df.fee
cut = np.sort(df.open.unique()); split = cut[int(len(cut) * .6)]
rng = np.random.default_rng(0)
def stat(s):
    per = s.groupby("ticker").pnl.agg(["sum", "count"])
    if len(per) < 15: return (len(per), np.nan, np.nan, np.nan)
    k = rng.integers(0, len(per), (400, len(per))); b = per["sum"].values[k].sum(1) / per["count"].values[k].sum(1)
    return (len(per), per["sum"].sum() / per["count"].sum() * 100, np.percentile(b, 2.5) * 100, np.percentile(b, 97.5) * 100)
print("Buy the favorite at the ask, hold to settlement. ¢ per contract after fees.  TRAIN = older 60%, TEST = newer 40%")
rows = []
for tlo, thi in [(120, 360), (360, 600), (600, 780), (780, 840), (840, 900)]:
    for alo, ahi in [(.55, .7), (.7, .85), (.85, .93), (.93, .97), (.97, .995)]:
        s = df[(df.t >= tlo) & (df.t < thi) & (df.fav_ask >= alo) & (df.fav_ask < ahi)]
        tr, te = stat(s[s.open < split]), stat(s[s.open >= split])
        rows.append([f"{tlo}-{thi}s", f"{alo*100:.0f}-{ahi*100:.1f}¢", tr[0], tr[1], te[0], te[1], te[2], te[3]])
print(pd.DataFrame(rows, columns=["time", "fav ask", "train win", "train ¢", "test win", "test ¢", "test lo", "test hi"]).to_string(index=False, float_format=lambda v: f"{v:+.2f}"))
