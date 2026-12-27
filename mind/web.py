"""The AI bot's page and its small API."""
import asyncio
import os

from aiohttp import web

from .core import Mind, ROOT

LOCAL = ("127.0.0.1", "localhost", "[::1]")


def setup(app, mind=None):
    mind = mind or Mind()

    def local(request):
        return request.host.rsplit(":", 1)[0] in LOCAL

    async def page(_):
        return web.FileResponse(os.path.join(ROOT, "web", "mind.html"), headers={"Cache-Control": "no-store"})

    async def state(request):
        if not local(request):
            return web.Response(status=403)
        return web.json_response(mind.view())

    async def action(request):
        # The custom header stops other websites from posting here through your browser.
        if not local(request) or request.headers.get("X-Mind") != "1":
            return web.Response(status=403)
        try:
            body = await request.json()
            name = body.get("action")
        except (ValueError, AttributeError):
            return web.json_response({"ok": False, "error": "bad request"}, status=400)
        if name == "settings":
            mind.configure(body.get("settings") or {})
        elif name == "think" and body.get("kind") in ("1h", "1d"):
            if not mind.cfg["api_key"]:
                return web.json_response({"ok": False, "error": "Add your Anthropic API key first."})
            if mind.busy:
                return web.json_response({"ok": False, "error": "It's already thinking."})
            mind.force = body["kind"]
        elif name == "reset":
            if mind.busy:
                return web.json_response({"ok": False, "error": "Wait until it finishes thinking."})
            mind.reset()
        else:
            return web.json_response({"ok": False, "error": "unknown action"}, status=400)
        return web.json_response({"ok": True})

    async def start(_):
        mind.task = asyncio.create_task(mind.run())

    async def stop(_):
        if mind.task:
            mind.task.cancel()

    app.router.add_get("/mind", page)
    app.router.add_get("/api/mind", state)
    app.router.add_post("/api/mind", action)
    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    return mind
