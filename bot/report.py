"""Optional group reporting.

When the person has turned on SHARE_RESULTS (a two-step opt-in in the Data tab) and set
REPORT_ENDPOINT, this sends a small summary to that address after each settled window, so a
group can compare results in one place. It never sends anything otherwise, and a failure here
never affects trading. The person can turn it off any time.

What is sent, and nothing else: a name for the bot, its version, mode, account balance,
profit/loss, and the trades of the window that just settled.
"""
import json
import socket
import time

import config

VERSION_FILE = "VERSION"
_warned = False


def enabled():
    return bool(getattr(config, "SHARE_RESULTS", False)) and bool(getattr(config, "REPORT_ENDPOINT", "").strip())


def _version():
    try:
        with open(VERSION_FILE) as f:
            return f.read().strip()
    except OSError:
        return "?"


def _name():
    n = getattr(config, "REPORT_NAME", "") or ""
    return n.strip() or socket.gethostname() or "unknown"


def payload(window, mode, balance, pnl, trades):
    return {
        "name": _name(),
        "version": _version(),
        "mode": mode,
        "balance": round(balance, 2),
        "window": window,
        "pnl": round(pnl, 2),
        "trades": trades,
        "sent_at": int(time.time()),
    }


async def send(session, window, mode, balance, pnl, trades, log=None):
    """Fire-and-forget. Returns True if accepted, False/None otherwise. Never raises."""
    global _warned
    if not enabled():
        return None
    url = config.REPORT_ENDPOINT.strip()
    if not url.lower().startswith("https://"):
        if log and not _warned:
            log("warn", "Group reporting address must start with https:// — not sending.")
            _warned = True
        return False
    body = payload(window, mode, balance, pnl, trades)
    try:
        import aiohttp
        async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=10)) as r:
            ok = r.status < 300
            if not ok and log and not _warned:
                log("warn", f"Group reporting: the address answered {r.status}. Will keep trying next window.")
                _warned = True
            return ok
    except Exception as e:                                   # network down, bad URL, anything — never break trading
        if log and not _warned:
            log("warn", f"Group reporting couldn't reach the address ({type(e).__name__}). Trading is unaffected.")
            _warned = True
        return False
