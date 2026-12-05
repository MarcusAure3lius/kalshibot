"""kalbot: launch the dashboard.  python app.py  (the start scripts do this for you)"""
import asyncio
import json
import os
import sys
import time
import webbrowser

from aiohttp import web

import config
from bot.runner import Bot
from bot import activation
import updater

WEB = os.path.join(config.ROOT, "web")
bot = Bot()


async def index(_):
    page = "index.html" if activation.is_unlocked() else "lock.html"
    return web.FileResponse(os.path.join(WEB, page),
                            headers={"Cache-Control": "no-store"})   # always show the newest dashboard


async def activate(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    ok = activation.activate(body.get("phrase", ""))
    return web.json_response({"ok": ok})


UPDATE = {"current": updater.version(), "latest": None, "available": False, "source": "", "error": "", "checked": 0}


def full_state(light=False):
    s = bot.state(light)
    s["version"] = updater.version()
    s["version_label"] = updater.label(s["version"])
    s["update"] = UPDATE
    return s


async def update_check(_=None):
    info = await asyncio.to_thread(updater.check)
    UPDATE.update(info, checked=time.time())
    return web.json_response(UPDATE) if _ is not None else None


async def restart(_):
    """Reload the bot's code without touching the black window: start.bat relaunches on exit code 3."""
    if bot.trading:
        return web.json_response({"ok": False, "error": "Press STOP first."})
    print("\n  Restarting to load the newest code...\n")
    asyncio.get_event_loop().call_later(1.0, os._exit, 3)
    return web.json_response({"ok": True, "restarting": True})


async def update_apply(_):
    if bot.trading:
        return web.json_response({"ok": False, "error": "Press STOP first. Updates never install while the bot is trading."})
    ok, msg = await asyncio.to_thread(updater.apply)
    if not ok:
        return web.json_response({"ok": False, "error": msg})
    changed = "->" in msg
    if changed:
        print(f"\n  {msg} Restarting with the new version...\n")
        asyncio.get_event_loop().call_later(1.0, os._exit, 3)    # start.bat restarts on exit code 3
    return web.json_response({"ok": True, "message": msg, "restarting": changed})


RESUME_FILE = os.path.join(config.ROOT, "backup", "resume.json")   # trading state across an update restart


async def _update_loop():
    """Check every 15 minutes; with "Install updates while running" on, install at a safe moment."""
    await asyncio.sleep(60)
    while True:
        try:
            await update_check()
            if UPDATE.get("available") and config.AUTO_UPDATE_LIVE:
                await _install_when_safe()
        except Exception as e:
            bot.event("warn", f"Update check failed: {e}")
        await asyncio.sleep(UPDATE_CHECK_S)


UPDATE_CHECK_S = 900


async def _install_when_safe():
    latest = updater.label(UPDATE.get("latest") or "")
    bot.event("info", f"{latest} is available. It installs as soon as nothing is open or resting.")
    for _ in range(int(45 * 60 / 5)):                      # wait up to 45 minutes for a safe moment
        if not config.AUTO_UPDATE_LIVE:
            return
        ok, _why = bot.idle_for_update()
        if ok:
            break
        await asyncio.sleep(5)
    else:
        bot.event("info", f"{latest} is waiting: the bot hasn't been idle long enough. It tries again later.")
        return
    was, mode = bot.trading, bot.ex_mode
    if was:
        await bot.stop()
    bot.event("info", f"Installing {latest}: testing the download first...")
    ok, msg = await asyncio.to_thread(updater.apply)
    if ok and "->" in msg:
        try:
            os.makedirs(os.path.dirname(RESUME_FILE), exist_ok=True)
            with open(RESUME_FILE, "w") as f:
                json.dump({"trading": was, "mode": mode, "t": time.time(), "msg": msg}, f)
        except OSError:
            pass
        bot.event("info", f"{msg} Restarting to load it" + (", then trading resumes." if was else "."))
        print(f"\n  {msg} Restarting with the new version...\n")
        asyncio.get_event_loop().call_later(1.5, os._exit, 3)    # start.bat / start.command relaunch on 3
        return
    bot.event("warn", f"Update not installed: {msg}")
    if was:
        await bot.start()


async def _resume_after_update():
    """After an update restart, pick up where we left off: same mode, trading again if it was."""
    try:
        with open(RESUME_FILE) as f:
            r = json.load(f)
        os.remove(RESUME_FILE)
    except (OSError, ValueError):
        return
    if time.time() - r.get("t", 0) > 15 * 60:
        return
    bot.event("info", f"Running {updater.label(updater.version())} after an automatic update.")
    if r.get("trading") and r.get("mode") == config.MODE:
        await asyncio.sleep(5)                                 # let the price feeds connect
        await bot.start()
        if bot.trading:
            bot.event("info", "Resumed trading after the update.")


async def _settings_watch():
    """settings.json changed on disk (an edit, or another tool): load it, no restart needed."""
    path = config.SETTINGS_FILE
    last = os.path.getmtime(path) if os.path.exists(path) else 0
    while True:
        await asyncio.sleep(3)
        try:
            m = os.path.getmtime(path)
        except OSError:
            continue
        if m == last:
            continue
        last = m
        try:
            with open(path) as f:
                disk = json.load(f)
        except (OSError, ValueError):
            continue                                           # mid-write; next pass gets it
        before = config.current()
        changed = {k: v for k, v in disk.items() if k in before and before[k] != config._coerce(k, v)}
        if not changed:
            continue
        if bot.trading and "MODE" in changed and changed["MODE"] != bot.ex_mode:
            changed.pop("MODE")
            bot.event("warn", "settings.json asks for a different mode: ignored while trading. Stop the bot first.")
        config.apply(changed)
        if changed:
            shown = ", ".join(k for k in changed if not k.endswith("TOKEN"))
            bot.event("info", f"Settings reloaded from settings.json: {shown or 'token'}")


async def open_history(_):
    """Open the trade history folder in File Explorer / Finder."""
    import subprocess
    config.ensure_history()
    try:
        if sys.platform.startswith("win"):
            os.startfile(config.HISTORY_DIR)            # noqa: only ever this one folder
        elif sys.platform == "darwin":
            subprocess.Popen(["open", config.HISTORY_DIR])
        else:
            subprocess.Popen(["xdg-open", config.HISTORY_DIR])
        return web.json_response({"ok": True, "path": config.HISTORY_DIR})
    except Exception as e:
        return web.json_response({"ok": False, "error": f"Couldn't open it: {e}", "path": config.HISTORY_DIR})


async def safety_page(_):
    return web.FileResponse(os.path.join(WEB, "safety.html"), headers={"Cache-Control": "no-store"})


async def safety(_):
    from bot import kalshi
    probes = [("POST", "/portfolio/deposits"), ("POST", "/portfolio/withdrawals"), ("GET", "/bank_accounts"),
              ("POST", "/payments/ach"), ("POST", "/portfolio/cards/charge"), ("DELETE", "/portfolio/positions")]
    s = bot.state()
    return web.json_response({
        "allowed": [{"method": m, "path": p, "purpose": why} for m, p, why in kalshi.ALLOWED],
        "never_words": list(kalshi.NEVER),
        "self_test": [{"method": m, "path": p, "blocked": not kalshi.request_allowed(m, p)[0],
                       "reason": kalshi.request_allowed(m, p)[1]} for m, p in probes],
        "blocked": kalshi.SAFETY["blocked"], "last_blocked": kalshi.SAFETY["last_blocked"],
        "calls": list(kalshi.SAFETY["calls"]),
        "mode": s["mode"], "trading": s["trading"],
        "limits": {"trade_pct": config.RISK_PER_TRADE_PCT, "window_pct": config.MAX_WINDOW_PCT,
                   "daily_pct": config.DAILY_LOSS_PCT, "weekly_pct": config.WEEKLY_LOSS_PCT,
                   "drawdown_pct": config.MAX_DRAWDOWN_PCT, "bankroll": config.LIVE_BANKROLL_USD,
                   "kill_contracts": config.KILL_CONTRACTS_15S, "paper_nonstop": config.PAPER_NONSTOP},
        "account": s["account"], "limits_usd": s["limits"],
    }, dumps=lambda o: json.dumps(o, default=str))


async def state(_):
    return web.json_response(full_state())


_group_cache = {"at": 0.0, "data": None}


async def group(_):
    """Fetch the shared group results from the reporting endpoint (server-side, so no CORS),
    and hand them to the Group page. Cached a few seconds. Never raises."""
    url = (getattr(config, "REPORT_ENDPOINT", "") or "").strip()
    if not url:
        return web.json_response({"ok": False, "reason": "no_endpoint"})
    now = time.time()
    if _group_cache["data"] is not None and now - _group_cache["at"] < 8:
        return web.json_response(_group_cache["data"])
    sep = "&" if "?" in url else "?"
    try:
        import aiohttp
        sess = bot.session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12))
        close = bot.session is None
        try:
            async with sess.get(url + sep + "format=json", timeout=aiohttp.ClientTimeout(total=12)) as r:
                rows = await r.json(content_type=None)
        finally:
            if close:
                await sess.close()
        if not isinstance(rows, list):
            rows = []
        out = {"ok": True, "rows": rows, "fetched_at": int(now)}
        _group_cache.update(at=now, data=out)
        return web.json_response(out)
    except Exception as e:
        return web.json_response({"ok": False, "reason": "unreachable", "detail": type(e).__name__})


async def ws_handler(request):
    ws = web.WebSocketResponse(heartbeat=20)
    await ws.prepare(request)
    n = 0
    try:
        while not ws.closed:
            await ws.send_str(json.dumps(full_state(light=n % 8 != 0)))   # full every 2s, small ones 4x a second
            n += 1
            await asyncio.sleep(0.25)
    except (ConnectionResetError, RuntimeError):
        pass
    return ws


async def start(_):
    if not activation.is_unlocked():
        return web.json_response({"ok": False, "error": "Enter the access phrase first."})
    await bot.start()
    return web.json_response({"ok": bot.trading, "error": bot.error})


async def stop(_):
    await bot.stop()
    return web.json_response({"ok": True})


async def get_settings(_):
    return web.json_response({"values": config.current(), "schema": config.schema(),
                              "has_key": os.path.exists(config.KEY_FILE)})


async def post_settings(request):
    values = await request.json()
    if bot.trading and values.get("MODE", config.MODE) != config.MODE:
        return web.json_response({"ok": False, "error": "Stop the bot before changing mode."}, status=400)
    try:
        config.apply(values)
        config.save()
    except (ValueError, TypeError) as e:
        return web.json_response({"ok": False, "error": f"Invalid value: {e}"}, status=400)
    bot.event("info", "Settings saved")
    return web.json_response({"ok": True, "values": config.current()})


def _presets_reply(extra=None):
    from bot import presets
    return web.json_response({"ok": True, **presets.listing(), **(extra or {})})


async def get_presets(_):
    return _presets_reply()


async def presets_action(request):
    """POST /api/presets/{save,load,delete,startup} with {"name": ...}."""
    from bot import presets
    action = request.match_info["action"]
    body = await request.json() if request.can_read_body else {}
    name = body.get("name")
    try:
        if action == "save":
            presets.save(name)
            bot.event("info", f"Saved settings preset “{presets._clean(name)}”")
        elif action == "load":
            vals = presets.values(name)
            config.apply(vals)
            config.save()
            bot.event("info", f"Loaded settings preset “{name}”")
            return _presets_reply({"values": config.current()})
        elif action == "delete":
            presets.delete(name)
        elif action == "startup":
            presets.set_startup(name or None)
        else:
            return web.json_response({"ok": False, "error": "Unknown action."}, status=404)
    except (ValueError, KeyError, TypeError) as e:
        msg = e.args[0] if e.args else str(e)
        return web.json_response({"ok": False, "error": f"{msg}"}, status=400)
    return _presets_reply()


def apply_startup_preset():
    """Load the preset marked "load at start", if any. Never changes mode or account settings."""
    from bot import presets
    name, vals = presets.startup_values()
    if not vals:
        return None
    config.apply(vals)
    config.save()
    return name


def normalize_pem(text):
    """Kalshi's copy button and some editors flatten the key onto one line or add stray
    spaces. Rebuild a standard PEM from whatever was pasted."""
    import re
    m = re.search(r"-----BEGIN ([A-Z ]+)-----(.*?)-----END \1-----", text, re.S)
    if not m:
        return text.strip()
    label, body = m.group(1), re.sub(r"\s+", "", m.group(2))
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return f"-----BEGIN {label}-----\n" + "\n".join(lines) + f"\n-----END {label}-----"


async def post_keys(request):
    body = await request.json()
    key_id = (body.get("key_id") or "").strip()
    pem = (body.get("pem") or "").strip()
    if not key_id:
        return web.json_response({"ok": False, "error": "Enter your API key ID."}, status=400)
    if pem:
        pem = normalize_pem(pem)
        try:
            from cryptography.hazmat.primitives import serialization
            serialization.load_pem_private_key(pem.encode(), password=None)
        except Exception:
            return web.json_response({"ok": False, "error": "That private key couldn't be read. "
                                      "Paste the whole file, including the BEGIN and END lines."}, status=400)
        os.makedirs(os.path.dirname(config.KEY_FILE), exist_ok=True)
        with open(config.KEY_FILE, "w") as f:
            f.write(pem + "\n")
        try:
            os.chmod(config.KEY_FILE, 0o600)
        except OSError:
            pass
    config.apply({"KALSHI_KEY_ID": key_id})
    config.save()
    bot.event("info", "Kalshi API key saved")
    return web.json_response({"ok": True})


async def reset_paper(_):
    ok = bot.reset_paper()
    return web.json_response({"ok": ok, "error": "" if ok else "Stop the bot and switch to paper first."})


def _live_mode(body):
    mode = (body or {}).get("mode") or config.MODE
    if mode not in ("demo", "live"):
        raise RuntimeError("Switch to Demo or Live first.")
    return mode


async def _guard(fn):
    from bot.kalshi import friendly
    try:
        return web.json_response(await fn())
    except FileNotFoundError:
        return web.json_response({"ok": False, "error": "No private key saved yet."}, status=400)
    except Exception as e:
        return web.json_response({"ok": False, "error": friendly(e)}, status=400)


async def live_check(request):
    body = await request.json() if request.can_read_body else {}
    return await _guard(lambda: bot.check_connection(_live_mode(body)))


async def live_test_order(request):
    body = await request.json() if request.can_read_body else {}
    return await _guard(lambda: bot.test_order(_live_mode(body)))


async def live_transfer(request):
    body = await request.json()
    return await _guard(lambda: bot.move_funds(_live_mode(body), float(body.get("amount", 0))))


async def panic(_):
    await bot.panic()
    return web.json_response({"ok": True})


async def on_startup(app):
    try:
        name = apply_startup_preset()
        if name:
            bot.event("info", f"Loaded your startup preset “{name}”")
            print(f"  Loaded your startup preset: {name}")
    except Exception as e:                                     # a broken presets file never stops the bot
        print(f"  Couldn't load the startup preset: {e}")
    app["bot"] = asyncio.create_task(bot.run())
    app["upd"] = asyncio.create_task(_update_loop())
    app["watch"] = asyncio.create_task(_settings_watch())
    app["resume"] = asyncio.create_task(_resume_after_update())
    url = f"http://localhost:{config.PORT}"
    print(f"\n  kalbot dashboard: {url}\n  Close this window to shut the bot down.\n")
    if "--no-browser" not in sys.argv:
        asyncio.get_event_loop().call_later(1.0, webbrowser.open, url)


async def on_cleanup(app):
    await bot.stop()
    app["bot"].cancel()
    app["upd"].cancel()
    app["watch"].cancel()
    if bot.session:
        await bot.session.close()


def port_busy(port):
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("127.0.0.1", port))
            return False
        except OSError:
            return True


def main():
    if port_busy(config.PORT):
        print(f"\n  Another kalbot is already running (maybe an older copy).\n"
              f"  Close its black window, or end python.exe in Task Manager, then start this one again.\n"
              f"  (Only one bot runs at a time so two copies can't trade at once.)\n")
        sys.exit(1)
    app = web.Application()
    app.add_routes([web.get("/", index), web.post("/api/activate", activate), web.get("/safety", safety_page), web.get("/api/safety", safety), web.get("/api/state", state), web.get("/ws", ws_handler),
                    web.post("/api/start", start), web.post("/api/stop", stop), web.post("/api/restart", restart),
                    web.get("/api/settings", get_settings), web.post("/api/settings", post_settings),
                    web.get("/api/presets", get_presets), web.post("/api/presets/{action}", presets_action),
                    web.get("/api/group", group),
                    web.post("/api/keys", post_keys), web.post("/api/reset-paper", reset_paper),
                    web.post("/api/live/check", live_check), web.post("/api/live/test-order", live_test_order),
                    web.post("/api/live/transfer", live_transfer), web.post("/api/panic", panic), web.post("/api/update/check", update_check), web.post("/api/history/open", open_history), web.post("/api/update/apply", update_apply),
                    web.static("/static", WEB)])
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    web.run_app(app, host="127.0.0.1", port=config.PORT, print=None)


if __name__ == "__main__":
    main()
