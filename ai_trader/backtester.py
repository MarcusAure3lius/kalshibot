"""Walk-forward test of the bot's written rules, with fees, slippage and the real risk engine.

    python backtester.py --days 730 --exchange coinbase --symbol BTC/USD

The AI itself is NOT tested: asking it about past dates would be cheating (it may remember what happened) and
costly. This tests the same regime rules in plain code, which shows whether the setup, stops, targets and fees can
work. Order book and funding history are not available either, so those filters are left out.
"""
import argparse
import dataclasses
import itertools
import os
import time

import numpy as np
import pandas as pd
from ta.trend import EMAIndicator

import config
import risk_engine
from data_fetcher import add_indicators, frame, make_exchange, retry

GRID = [dict(stop=s, rr=r, volume=v) for s, r, v in itertools.product((1.5, 2.0, 3.0), (2.0, 2.5, 4.0), (1.0, 1.8))]


def download(exchange, symbol, days, timeframe="1h", refresh=False):
    """Hourly history, saved on disk so later runs are quick."""
    os.makedirs(config.DATA_DIR, exist_ok=True)
    path = os.path.join(config.DATA_DIR, f"history_{exchange}_{symbol.replace('/', '-').replace(':', '-')}_{days}d.csv")
    if os.path.exists(path) and not refresh and time.time() - os.path.getmtime(path) < 86400:
        return pd.read_csv(path)
    ex = make_exchange(exchange, market_type="swap" if ":" in symbol else "spot")
    step, end = 3600_000, int(time.time() // 3600) * 3600_000
    at, rows = end - days * 86400_000, []
    fetch = retry(ex.fetch_ohlcv)
    while at < end:
        got = [r for r in fetch(symbol, timeframe, at, 300) if at <= r[0] < end]
        rows += got
        at = max(at + 300 * step, got[-1][0] + step) if got else at + 300 * step
    df = frame(rows)
    if len(df) < days * 24 * 0.8:
        raise SystemExit(f"{exchange} only returned {len(df)} of about {days * 24} candles. Kraken keeps only 720; "
                         "use --exchange coinbase --symbol BTC/USD for long history.")
    df.to_csv(path, index=False)
    return df


def prepare(df, style="careful", can_short=False):
    """Indicators on closed candles, plus the daily EMA known at that moment (never the unfinished day)."""
    out = add_indicators(df)
    days = df.assign(day=(df["time"] // 86400_000)).groupby("day")["close"].last()
    ema = EMAIndicator(days, 50).ema_indicator()
    out["day_ema50"] = (out["time"] // 86400_000 - 1).map(ema)
    out.loc[(out["time"] + 3600_000) % 86400_000 == 0, "day_ema50"] = \
        (out["time"] // 86400_000).map(ema)               # the day's last hour closes the day too
    up = (out["close"] > out["day_ema50"]) & (out["adx"] > 25) & out["higher_highs"] & (out["atr_ratio"] <= 2)
    down = (out["close"] < out["day_ema50"]) & (out["adx"] > 25) & out["lower_lows"] & (out["atr_ratio"] <= 2)
    out["signal"] = np.where(up, 1, np.where(down, -1, 0))
    if style == "often":
        out["signal"] = np.where(out["close"] > out["ema20"], 1, -1 if can_short else 0)
    return out


def simulate(d, params, cfg, start=0, end=None, equity=1000.0):
    """One pass over the candles. Entries fill at the next open at taker fee plus slippage (the pessimistic case);
    when a candle touches both stop and target, the stop is assumed."""
    end = len(d) if end is None else end
    o, h, l, atr = (d[k].to_numpy() for k in ("open", "high", "low", "atr"))
    c, t, sig, vol = (d[k].to_numpy() for k in ("close", "time", "signal", "vol_ratio"))
    slip = config.PAPER_SLIPPAGE
    trades, curve, pos, kill, blocked = [], [], None, None, 0
    for i in range(start, end):
        if pos:
            s = pos["sign"]
            bad = l[i] if s > 0 else h[i]
            good = h[i] if s > 0 else l[i]

            def leave(share, price, fee):
                n = pos["amount"] * share
                pos["left"] -= share
                pos["pnl"] += s * (price - pos["entry"]) * n - price * n * fee
            if (bad - pos["stop"]) * s <= 0:
                leave(pos["left"], (min(o[i], pos["stop"]) if s > 0 else max(o[i], pos["stop"])) * (1 - s * slip), cfg.taker_fee)
            else:
                half = pos["entry"] + s * config.PARTIAL_AT_R * pos["distance"]
                if pos["left"] == 1 and params["rr"] > config.PARTIAL_AT_R and (good - half) * s >= 0:
                    leave(config.PARTIAL_SHARE, half, cfg.taker_fee)
                    pos["stop"] = pos["entry"]
                if (good - pos["target"]) * s >= 0:
                    leave(pos["left"], pos["target"], cfg.taker_fee)
            if pos["left"] <= 1e-9 or i == end - 1:
                if pos["left"] > 1e-9:
                    leave(pos["left"], c[i], cfg.taker_fee)
                equity += pos["pnl"]
                trades.append({"time": t[i], "side": pos["sign"], "pnl": pos["pnl"], "r": pos["pnl"] / pos["risk"]})
                pos = None
        now = t[i] / 1000 + 3600
        open_pnl = pos["pnl"] + pos["sign"] * (c[i] - pos["entry"]) * pos["amount"] * pos["left"] if pos else 0.0
        kill, _ = risk_engine.update_kill_switch(kill, equity + open_pnl, now, cfg)
        curve.append(equity + open_pnl)
        if pos or i + 1 >= end or not sig[i] or not vol[i] >= params["volume"] or not np.isfinite(atr[i]):
            continue
        decision = {"action": "BUY" if sig[i] > 0 else "SELL", "confidence_score": 1.0,
                    "suggested_stop_atr_multiplier": params["stop"], "suggested_target_rr_ratio": params["rr"]}
        plan = risk_engine.evaluate(decision, o[i + 1], atr[i], 0.0, equity, cfg, halted=risk_engine.halted(kill, now))
        if not plan.approved:
            blocked += 1
            continue
        s = 1 if plan.side == "long" else -1
        entry = o[i + 1] * (1 + s * slip)
        dist = abs(plan.entry - plan.stop)
        pos = {"sign": s, "entry": entry, "amount": plan.amount, "left": 1.0, "distance": dist, "stop": entry - s * dist,
               "target": entry + s * dist * params["rr"], "risk": plan.risk, "pnl": -entry * plan.amount * cfg.taker_fee}
    return trades, np.array(curve), equity, blocked


def stats(trades, curve, start_equity):
    if not len(curve):
        return dict(trades=0, win_rate=0, profit_pct=0, max_drawdown_pct=0, profit_factor=0, average_r=0)
    pnl = np.array([x["pnl"] for x in trades])
    peak = np.maximum.accumulate(np.r_[start_equity, curve])
    lost = -pnl[pnl < 0].sum() if len(pnl) else 0
    return dict(trades=len(pnl), win_rate=round(float((pnl > 0).mean()) * 100, 1) if len(pnl) else 0,
                profit_pct=round((curve[-1] / start_equity - 1) * 100, 2),
                max_drawdown_pct=round(float((1 - np.r_[start_equity, curve] / peak).max()) * 100, 2),
                profit_factor=round(float(pnl[pnl > 0].sum() / lost), 2) if lost else None,
                average_r=round(float(np.mean([x["r"] for x in trades])), 3) if len(pnl) else 0)


def walk_forward(d, cfg, train_days=180, test_days=30, min_trades=8):
    """Choose settings on one stretch, trade them on the next unseen stretch, roll forward, repeat."""
    warm, train, test = 60 * 24, train_days * 24, test_days * 24
    equity, trades, curve, chosen, blocked = 1000.0, [], [], [], 0
    at = warm + train
    while at + 24 <= len(d):
        best, score = None, 0.0
        for params in GRID:
            tr, cv, _, _ = simulate(d, params, cfg, at - train, at)
            if len(tr) >= min_trades:
                r = np.array([x["r"] for x in tr])
                value = r.mean() / (r.std() + 0.5) * np.sqrt(len(r))
                if value > score:
                    best, score = params, value
        stop = min(at + test, len(d))
        if best:
            tr, cv, equity, b = simulate(d, best, cfg, at, stop, equity)
            trades, curve, blocked = trades + tr, curve + list(cv), blocked + b
        else:                                         # nothing made money in training: stay out
            curve += [equity] * (stop - at)
        chosen.append(best)
        at = stop
    return trades, np.array(curve), chosen, blocked


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=730)
    p.add_argument("--exchange", default="coinbase", help="where the price history comes from")
    p.add_argument("--symbol", default="BTC/USD")
    p.add_argument("--train", type=int, default=180)
    p.add_argument("--test", type=int, default=30)
    p.add_argument("--maker", type=float, help="maker fee, e.g. 0.004")
    p.add_argument("--taker", type=float, help="taker fee, e.g. 0.008")
    p.add_argument("--shorts", action="store_true", help="also allow short trades")
    p.add_argument("--style", choices=("often", "careful"), help="defaults to TRADE_STYLE")
    a = p.parse_args()
    cfg = config.load({**config.dotenv_values(config.ENV_FILE), **({"TRADE_STYLE": a.style} if a.style else {})})
    cfg = dataclasses.replace(cfg, market_type="swap" if a.shorts else cfg.market_type,
                              maker_fee=cfg.maker_fee if a.maker is None else a.maker,
                              taker_fee=cfg.taker_fee if a.taker is None else a.taker)
    d = prepare(download(a.exchange, a.symbol, a.days), cfg.style, cfg.can_short)
    if cfg.style == "often":                          # fixed rules: nothing to choose, so no training periods
        params = dict(stop=config.OFTEN["stop"], rr=config.OFTEN["rr"], volume=0)
        trades, curve, _, blocked = simulate(d, params, cfg, 60 * 24)
        print(f"Style: often. The rule says trade in {(d['signal'][60 * 24:] != 0).mean():.0%} of hours; "
              f"{len(trades) / max(1, len(curve) / 24):.1f} trades a day.")
        chosen = []
    else:
        trades, curve, chosen, blocked = walk_forward(d, cfg, a.train, a.test)
    print(f"{a.symbol} on {a.exchange}, {len(d)} hourly candles. Fees {cfg.maker_fee:.3%} maker, {cfg.taker_fee:.3%} taker.")
    if chosen:
        print(f"Unseen test periods: {len(chosen)}; sat out {sum(c is None for c in chosen)} because no settings worked in training.")
    for k, v in stats(trades, curve, 1000.0).items():
        print(f"  {k:18} {v}")
    print(f"  {'blocked_by_risk':18} {blocked}")
    held = d["close"].iloc[-1] / d["close"].iloc[-len(curve)] - 1 if len(curve) else 0
    print(f"  {'buy_and_hold_pct':18} {held * 100:.2f}")


if __name__ == "__main__":
    main()
