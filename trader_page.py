"""The AI BOT page. It runs ai_trader/main.py as its own program and shows what that program writes down."""
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

from aiohttp import web

ROOT = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.join(ROOT, "ai_trader")
LOCAL = ("127.0.0.1", "localhost", "[::1]")
sys.path.insert(0, FOLDER)
import kalshi_client as _kalshi_client          # noqa: E402  (ai_trader's own, key/paper-only reads)
sys.path.remove(FOLDER)


class Charts:
    """Public prices for the page, straight from the exchange, so the charts work while the bot is stopped."""
    # name: (candle size, how many, seconds before asking again)
    SERIES = {"minutes": ("1m", 61, 20), "fives": ("5m", 289, 60), "hours": ("1h", 120, 60), "days": ("1d", 200, 300)}

    def __init__(self):
        self.lock, self.key, self.ex, self.cache = threading.Lock(), None, None, {}

    def _get(self, name, keep, fetch):
        at, value = self.cache.get(name, (0, None))
        if time.time() - at > keep:
            try:
                value = fetch()
            except Exception as e:                    # keep showing the last good prices, and try again soon
                if value is None:
                    raise
                self.error = str(e)[:150]
                at = time.time() - keep + 10
            else:
                at = time.time()
            self.cache[name] = (at, value)
        return value

    def load(self, exchange, symbol, swap=False):
        """Runs in a thread. Raises when there is nothing at all to show."""
        import ccxt
        with self.lock:
            chart_exchange = "kraken" if exchange == "kalshi" else exchange
            if self.key != (chart_exchange, symbol, swap):
                if chart_exchange not in ("kraken", "coinbase", "bybit"):
                    raise ValueError("EXCHANGE in the settings file isn't one the bot knows.")
                if swap and ":" not in symbol:
                    symbol_ = symbol + ":" + symbol.split("/")[-1]
                else:
                    symbol_ = symbol
                self.ex = getattr(ccxt, chart_exchange)({"enableRateLimit": True, "timeout": 10000})
                self.ex.requests_trust_env = self.ex.session.trust_env = True
                self.key, self.symbol, self.cache = (chart_exchange, symbol, swap), symbol_, {}
            self.error = ""
            out = {"price": self._get("price", 4, lambda: float(self.ex.fetch_ticker(self.symbol)["last"]))}
            for name, (tf, count, keep) in self.SERIES.items():
                size = {"m": 60, "h": 3600, "d": 86400}[tf[-1]] * int(tf[:-1])
                since = int((time.time() - size * count) * 1000)
                rows = self._get(name, keep, lambda: self.ex.fetch_ohlcv(self.symbol, tf, since, 300))
                out[name] = [[r[0] / 1000, *map(float, r[1:5])] for r in rows][-count:]
            return dict(out, now=time.time(), error=self.error)


class Runner:
    def __init__(self, data=None):
        self.data = data or os.environ.get("TRADER_DATA_DIR") or os.path.join(ROOT, "trader_data")
        self.env = os.path.join(self.data, ".env")
        self.proc = None
        self.stopping = False
        self.mode = "paper"                           # what the running program was started as

    # ---- settings file
    def ensure_env(self):
        if os.path.exists(self.env):
            return
        os.makedirs(self.data, exist_ok=True)
        shutil.copyfile(os.path.join(FOLDER, ".env.example"), self.env)
        try:
            os.chmod(self.env, 0o600)
        except OSError:
            pass
        try:                                          # the AI key you gave the previous AI bot, if there was one
            with open(os.path.join(ROOT, "mind_data", "settings.json"), encoding="utf-8") as f:
                key = json.load(f).get("api_key")
            if key:
                self.set_value("ANTHROPIC_API_KEY", key)
        except (OSError, ValueError, AttributeError):
            pass

    def values(self):
        self.ensure_env()
        with open(self.env, encoding="utf-8") as f:
            return dict(line.strip().split("=", 1) for line in f if "=" in line and not line.lstrip().startswith("#"))

    def set_value(self, name, value):
        value, allowed = str(value).strip(), r"[A-Za-z0-9._\-+/=]{1,300}"
        if name == "EXCHANGE_API_SECRET":             # Coinbase's is several lines long: kept as one
            value, allowed = value.replace("\r", "").replace("\n", "\\n"), r"[A-Za-z0-9._\-+/= \\]{1,2000}"
        if not re.fullmatch(allowed, value):
            raise ValueError("That has characters it can't have. Copy it again.")
        with open(self.env, encoding="utf-8") as f:
            lines = f.read().splitlines()
        out = [f"{name}={value}" if x.split("=")[0].strip() == name else x for x in lines]
        if out == lines and f"{name}={value}" not in lines:
            out.append(f"{name}={value}")
        with open(self.env, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")

    # ---- the program
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, mode, confirm=""):
        if self.running():
            raise ValueError("It's already running.")
        if mode == "live":
            v = self.values()
            if confirm != "REAL":
                raise ValueError("Real money needs your confirmation.")
            if (v.get("EXCHANGE", "").strip().lower() or "kalshi") == "kalshi":
                if not _kalshi_client.has_saved_key():
                    raise ValueError("Save a Kalshi API key on the main bot's Settings page first.")
            elif not (v.get("EXCHANGE_API_KEY", "").strip() and v.get("EXCHANGE_API_SECRET", "").strip()):
                raise ValueError("Save your exchange key first.")
        elif mode != "paper":
            raise ValueError("unknown mode")
        elif self.view("live")["position"]:
            raise ValueError("A real trade is still open. Start REAL MONEY so it's looked after, or close it on the exchange first.")
        self.set_value("PAPER_TRADING", "False" if mode == "live" else "True")
        self.mode = mode
        self.stopping = False
        self.out = open(os.path.join(self.data, "start.log"), "w+", encoding="utf-8")
        self.proc = subprocess.Popen([sys.executable, "main.py", "--managed"], cwd=FOLDER, stdin=subprocess.PIPE,
                                     stdout=self.out, stderr=subprocess.STDOUT,
                                     env=dict(os.environ, TRADER_DATA_DIR=self.data))

    def stop(self):
        """Closing its input asks it to finish what it is doing. It is never killed in the middle of an order.
        The same thing happens by itself if this dashboard closes."""
        if self.running() and not self.stopping:
            self.stopping = True
            self.proc.stdin.close()

    def problem(self):
        """Why the program ended on its own, if it did."""
        if self.proc is None or self.running() or self.proc.returncode == 0:
            return ""
        try:
            with open(os.path.join(self.data, "start.log"), encoding="utf-8") as f:
                lines = [x.strip() for x in f if x.strip()]
            return lines[-1][:400] if lines else "The bot stopped unexpectedly."
        except OSError:
            return "The bot stopped unexpectedly."

    # ---- real money setup
    def save_live(self, body):
        """Exchange, pair, dollar limit and (when typed) the exchange key."""
        if self.running():
            raise ValueError("Press STOP first.")
        exchange, symbol = body.get("exchange"), body.get("symbol")
        if exchange not in ("kraken", "coinbase") or symbol not in ("BTC/USD", "BTC/USDT"):
            raise ValueError("Pick an exchange and a pair.")
        try:
            most = float(body.get("most"))
        except (TypeError, ValueError):
            most = 0
        if not 5 <= most <= 1e6:
            raise ValueError("The most per trade must be at least $5.")
        v = self.values()
        if (exchange, symbol) != (v.get("EXCHANGE", "").strip(), v.get("SYMBOL", "").strip()) \
                and (self.view("live")["position"] or self.view("paper")["position"]):
            raise ValueError("A trade is open, so the exchange and pair can't change yet.")
        key, secret = str(body.get("key") or "").strip(), str(body.get("secret") or "").strip()
        if bool(key) != bool(secret):
            raise ValueError("Paste both parts of the exchange key.")
        if exchange != v.get("EXCHANGE", "").strip() and not key and v.get("EXCHANGE_API_KEY", "").strip():
            raise ValueError("Your saved key is for the other exchange. Paste the new one.")
        for name, value in (("EXCHANGE", exchange), ("SYMBOL", symbol), ("LIVE_MAX_DOLLARS", f"{most:g}" if most < 1e5 else str(int(most))),
                            ("EXCHANGE_API_KEY", key), ("EXCHANGE_API_SECRET", secret)):
            if value:
                self.set_value(name, value)

    def test_key(self):
        """Read the balance, nothing else. Runs in a thread."""
        import ccxt
        if self.running():
            raise ValueError("Press STOP first. Two programs can't use the key at once.")
        v = self.values()
        name = v.get("EXCHANGE", "").strip()
        secret = v.get("EXCHANGE_API_SECRET", "").strip().replace("\\n", "\n")
        ex = getattr(ccxt, name)({"apiKey": v.get("EXCHANGE_API_KEY", "").strip(), "secret": secret,
                                  "enableRateLimit": True, "timeout": 15000})
        ex.requests_trust_env = ex.session.trust_env = True
        try:
            total = ex.fetch_balance().get("total") or {}
        except ccxt.NetworkError as e:
            raise ValueError(f"Couldn't reach {name}: {type(e).__name__}. Try again.")
        except Exception as e:                        # a bad key can fail in many ways; never show the key itself
            why = str(e).replace(secret, "***").replace(v.get("EXCHANGE_API_KEY", "").strip() or "\0", "***")[:200]
            raise ValueError(f"{name.title()} didn't accept the key. {why}")
        quote = v.get("SYMBOL", "").strip().split("/")[-1]
        cash, btc = float(total.get(quote) or 0), float(total.get("BTC") or 0)
        note = f"Connected. {name.title()} shows {cash:,.2f} {quote} and {btc:.6f} BTC."
        other = "USDT" if quote == "USD" else "USD"
        if cash < 5:
            note += f" There isn't enough {quote} to trade."
            if float(total.get(other) or 0) >= 5:
                note += f" You do have {float(total[other]):,.2f} {other}, so pick BTC/{other} instead."
        if btc > 0.0003:
            note += " The bot won't trade while the account holds Bitcoin it didn't buy."
        return note

    # ---- what the page shows
    def view(self, mode="paper"):
        v = self.values()
        provider = v.get("AI_PROVIDER", "anthropic").strip().lower() or "anthropic"
        exchange = v.get("EXCHANGE", "").strip().lower() or "kalshi"
        out = {"running": self.running(), "stopping": self.stopping and self.running(), "problem": self.problem(),
               "mode": mode, "running_mode": self.mode if self.running() else None, "is_kalshi": exchange == "kalshi",
               "has_exchange_key": bool(v.get("EXCHANGE_API_KEY", "").strip() and v.get("EXCHANGE_API_SECRET", "").strip()),
               "has_kalshi_key": _kalshi_client.has_saved_key(),
               "most": v.get("LIVE_MAX_DOLLARS", "").strip() or "50", "exchange": exchange, "symbol": v.get("SYMBOL", ""),
               "style": v.get("TRADE_STYLE", "").strip().lower() or "often", "provider": provider,
               "has_key": bool(v.get(f"{provider.upper()}_API_KEY", "").strip()), "env_path": self.env, "status": "Off",
               "kill_until": 0, "last_check": None, "last_error": None, "last_event": None, "position": None, "checks": [],
               "equity": None, "account": None, "start_balance": v.get("PAPER_START_BALANCE", "") or "1000", "curve": [], "closed": [], "decisions": [], "totals": {"n": 0, "wins": 0, "pnl": 0}}
        path = os.path.join(self.data, "bot_state.db")
        if not os.path.exists(path):
            return out
        db = sqlite3.connect(path, timeout=5)
        try:
            kv = {k: json.loads(x) for k, x in db.execute("SELECT key, value FROM kv WHERE mode=?", (mode,))}
            if out["running"] and mode == self.mode:
                out["status"] = kv.get("status", "Starting")
            out["kill_until"] = (kv.get("kill") or {}).get("halt_until", 0)
            for k in ("last_check", "last_error", "last_event", "account"):
                out[k] = kv.get(k)
            out["checks"] = kv.get("checks") or []
            rows = db.execute("SELECT ts, equity FROM equity WHERE mode=? ORDER BY ts DESC LIMIT 10000", (mode,)).fetchall()
            if rows:
                out["equity"] = rows[0][1]
                out["curve"] = [r[1] for r in rows[::-1][::max(1, len(rows) // 300)]]
            row = db.execute("SELECT data FROM positions WHERE mode=? AND status IN ('entering','open')", (mode,)).fetchone()
            out["position"] = json.loads(row[0]) if row else None
            done = db.execute("SELECT closed, side, pnl, data FROM positions WHERE mode=? AND status='closed' "
                              "ORDER BY closed DESC", (mode,)).fetchall()
            out["closed"] = [{"t": c, "side": s, "pnl": p, "how": json.loads(d).get("how", "")} for c, s, p, d in done[:30]]
            out["totals"] = {"n": len(done), "wins": sum(r[2] > 0 for r in done), "pnl": sum(r[2] for r in done)}
            out["decisions"] = [{"t": t, "verdict": x, **json.loads(d)} for t, x, d in db.execute(
                "SELECT ts, verdict, decision FROM decisions WHERE mode=? ORDER BY ts DESC LIMIT 40", (mode,))]
        except sqlite3.OperationalError:              # still creating its tables
            pass
        finally:
            db.close()
        return out


def setup(app, runner=None):
    runner = runner or Runner()

    def local(request):
        return request.host.rsplit(":", 1)[0] in LOCAL

    async def page(_):
        return web.FileResponse(os.path.join(ROOT, "web", "trader.html"), headers={"Cache-Control": "no-store"})

    async def moved(_):
        raise web.HTTPFound("/trader")

    async def state(request):
        if not local(request):
            return web.Response(status=403)
        return web.json_response(runner.view("live" if request.query.get("mode") == "live" else "paper"))

    charts = Charts()

    async def chart(request):
        if not local(request):
            return web.Response(status=403)
        v = runner.values()
        try:
            data = await asyncio.to_thread(charts.load, v.get("EXCHANGE", "").strip().lower() or "kraken",
                                           v.get("SYMBOL", "").strip().upper() or "BTC/USDT",
                                           v.get("MARKET_TYPE", "").strip().lower() == "swap")
        except Exception as e:
            return web.json_response({"error": f"Couldn't load prices: {type(e).__name__}: {str(e)[:150]}"})
        return web.json_response(data)

    async def action(request):
        # The custom header stops other websites from posting here through your browser.
        if not local(request) or request.headers.get("X-Trader") != "1":
            return web.Response(status=403)
        try:
            body = await request.json()
            name = body.get("action")
        except (ValueError, AttributeError):
            return web.json_response({"ok": False, "error": "bad request"}, status=400)
        try:
            if name == "start":
                runner.start(body.get("mode"), body.get("confirm"))
            elif name == "live_settings":
                runner.save_live(body)
            elif name == "test_key":
                return web.json_response({"ok": True, "message": await asyncio.to_thread(runner.test_key)})
            elif name == "stop":
                runner.stop()
            elif name == "ai_key":
                runner.ensure_env()
                runner.set_value(runner.view()["provider"].upper() + "_API_KEY", body.get("key") or "")
            else:
                return web.json_response({"ok": False, "error": "unknown action"}, status=400)
        except (OSError, ValueError) as e:
            return web.json_response({"ok": False, "error": str(e)})
        return web.json_response({"ok": True})

    async def cleanup(_):
        if runner.running():
            runner.stop()
            for _i in range(40):
                if not runner.running():
                    break
                await asyncio.sleep(0.25)

    app.router.add_get("/trader", page)
    app.router.add_get("/mind", moved)
    app.router.add_get("/api/trader", state)
    app.router.add_get("/api/trader/chart", chart)
    app.router.add_post("/api/trader", action)
    app.on_cleanup.append(cleanup)
    return runner
