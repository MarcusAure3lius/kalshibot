"""The AI BOT page. It runs ai_trader/main.py as its own program and shows what that program writes down."""
import asyncio
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

from aiohttp import web

ROOT = os.path.dirname(os.path.abspath(__file__))
FOLDER = os.path.join(ROOT, "ai_trader")
LOCAL = ("127.0.0.1", "localhost", "[::1]")


class Runner:
    def __init__(self, data=None):
        self.data = data or os.environ.get("TRADER_DATA_DIR") or os.path.join(ROOT, "trader_data")
        self.env = os.path.join(self.data, ".env")
        self.proc = None
        self.stopping = False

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
        value = str(value).strip()
        if not re.fullmatch(r"[A-Za-z0-9._\-]{1,300}", value):
            raise ValueError("That key has characters a key can't have.")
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

    def start(self):
        if self.running():
            return
        self.ensure_env()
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

    # ---- what the page shows
    def view(self):
        v = self.values()
        mode = "live" if v.get("PAPER_TRADING", "").strip().lower() == "false" else "paper"
        provider = v.get("AI_PROVIDER", "anthropic").strip().lower() or "anthropic"
        out = {"running": self.running(), "stopping": self.stopping and self.running(), "problem": self.problem(),
               "mode": mode, "exchange": v.get("EXCHANGE", ""), "symbol": v.get("SYMBOL", ""),
               "style": v.get("TRADE_STYLE", "").strip().lower() or "often", "provider": provider,
               "has_key": bool(v.get(f"{provider.upper()}_API_KEY", "").strip()), "env_path": self.env, "status": "Off",
               "kill_until": 0, "last_check": None, "last_error": None, "last_event": None, "position": None,
               "equity": None, "curve": [], "closed": [], "decisions": [], "totals": {"n": 0, "wins": 0, "pnl": 0}}
        path = os.path.join(self.data, "bot_state.db")
        if not os.path.exists(path):
            return out
        db = sqlite3.connect(path, timeout=5)
        try:
            kv = {k: json.loads(x) for k, x in db.execute("SELECT key, value FROM kv WHERE mode=?", (mode,))}
            if out["running"]:
                out["status"] = kv.get("status", "Starting")
            out["kill_until"] = (kv.get("kill") or {}).get("halt_until", 0)
            for k in ("last_check", "last_error", "last_event"):
                out[k] = kv.get(k)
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
        return web.json_response(runner.view()) if local(request) else web.Response(status=403)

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
                if body.get("mode") != runner.view()["mode"]:      # the page must know what it is starting
                    return web.json_response({"ok": False, "error": "The mode changed in the settings file. Press START again."})
                runner.start()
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
    app.router.add_post("/api/trader", action)
    app.on_cleanup.append(cleanup)
    return runner
