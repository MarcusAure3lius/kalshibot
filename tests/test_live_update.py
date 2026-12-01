"""Updates while running: settings reload from disk, install at a safe moment, resume after restart."""
import asyncio, json, os, sys, tempfile, time, types
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import config                                                    # noqa: E402
from test_discipline import MKT, cfg                             # noqa: E402


def _app():
    import app
    return app


def test_idle_only_with_nothing_open_and_early_in_a_window():
    app = _app()
    bot = app.bot
    bot.trading, bot.engine.mkt = True, MKT
    bot.ex.positions.clear(); bot.ex.orders.clear(); bot.engine.pending.clear()
    with cfg(EARLIEST_ENTRY_MIN=3):
        assert bot.idle_for_update(MKT.open + 60)[0]                       # minute 1, nothing open
        assert not bot.idle_for_update(MKT.open + 400)[0]                  # mid-window: wait
        bot.ex._record_fill(MKT, "up", 1, 0.70, "midfav", taker=False)
        assert bot.idle_for_update(MKT.open + 60) == (False, "a position is open")
    bot.ex.positions.clear(); bot.trading = False


def test_settings_file_changes_apply_without_a_restart():
    app = _app()
    path = os.path.join(tempfile.mkdtemp(), "settings.json")
    old = config.SETTINGS_FILE
    config.SETTINGS_FILE = path
    try:
        json.dump(config.current(), open(path, "w"))

        async def go():
            task = asyncio.create_task(app._settings_watch())
            await asyncio.sleep(0.2)
            d = config.current(); d["HARD_STOP_PRICE"] = 0.03
            time.sleep(0.02)
            json.dump(d, open(path, "w"))
            os.utime(path, (time.time() + 5, time.time() + 5))
            await asyncio.sleep(3.5)
            task.cancel()
        with cfg(HARD_STOP_PRICE=0.05):
            asyncio.run(go())
            assert config.HARD_STOP_PRICE == 0.03
    finally:
        config.SETTINGS_FILE = old


def test_install_waits_for_idle_stops_installs_and_restarts_with_a_resume_note():
    app = _app()
    calls, exits = [], []
    old = (app.updater.apply, app.bot.idle_for_update, app.bot.stop, app.bot.start, app.RESUME_FILE, app.os._exit)
    app.RESUME_FILE = os.path.join(tempfile.mkdtemp(), "resume.json")
    states = iter([(False, "a position is open"), (True, "")])
    app.bot.idle_for_update = lambda now=None: next(states)
    app.updater.apply = lambda verify=True: (calls.append("apply"), (True, "Updated v25 -> v26."))[1]

    async def stop(): calls.append("stop"); app.bot.trading = False
    async def start(): calls.append("start")
    app.bot.stop, app.bot.start = stop, start

    async def go():
        loop = asyncio.get_event_loop()
        loop.call_later = lambda d, fn, *a: exits.append(a)
        app.bot.trading = True
        app.UPDATE.update(latest="2026.12.01.26")
        real_sleep = asyncio.sleep
        app.asyncio.sleep = lambda s: real_sleep(0)
        try:
            with cfg(AUTO_UPDATE_LIVE=True):
                await app._install_when_safe()
        finally:
            app.asyncio.sleep = real_sleep
    try:
        asyncio.run(go())
        assert calls == ["stop", "apply"] and exits == [(3,)]              # stopped, installed, exit 3
        r = json.load(open(app.RESUME_FILE))
        assert r["trading"] is True and r["mode"] == app.bot.ex_mode
    finally:
        (app.updater.apply, app.bot.idle_for_update, app.bot.stop, app.bot.start, app.RESUME_FILE, app.os._exit) = old
        app.bot.trading = False


def test_failed_install_keeps_trading():
    app = _app()
    calls = []
    old = (app.updater.apply, app.bot.idle_for_update, app.bot.stop, app.bot.start)
    app.bot.idle_for_update = lambda now=None: (True, "")
    app.updater.apply = lambda verify=True: (False, "v26 failed its own tests, so it wasn't installed")

    async def stop(): calls.append("stop")
    async def start(): calls.append("start")
    app.bot.stop, app.bot.start = stop, start
    try:
        app.bot.trading = True
        with cfg(AUTO_UPDATE_LIVE=True):
            asyncio.run(app._install_when_safe())
        assert calls == ["stop", "start"]                                  # back to trading, same version
    finally:
        (app.updater.apply, app.bot.idle_for_update, app.bot.stop, app.bot.start) = old
        app.bot.trading = False


def test_resume_after_update_restarts_trading_in_the_same_mode():
    app = _app()
    calls = []
    old = (app.bot.start, app.RESUME_FILE)
    app.RESUME_FILE = os.path.join(tempfile.mkdtemp(), "resume.json")
    json.dump({"trading": True, "mode": config.MODE, "t": time.time()}, open(app.RESUME_FILE, "w"))

    async def start(): calls.append("start")
    app.bot.start = start

    async def go():
        real_sleep = asyncio.sleep
        app.asyncio.sleep = lambda s: real_sleep(0)
        try:
            await app._resume_after_update()
        finally:
            app.asyncio.sleep = real_sleep
    try:
        asyncio.run(go())
        assert calls == ["start"] and not os.path.exists(app.RESUME_FILE)
        json.dump({"trading": True, "mode": config.MODE, "t": time.time() - 3600}, open(app.RESUME_FILE, "w"))
        calls.clear(); asyncio.run(go())
        assert calls == []                                                 # too old: don't auto-start
    finally:
        app.bot.start, app.RESUME_FILE = old
