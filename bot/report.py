"""Optional group reporting.

When the person has turned on SHARE_RESULTS (a two-step opt-in in the Data tab), this records a
small summary after each settled window so results can be compared in one place:

  * always: appends one line to a plain-text file (reports.jsonl) on this computer, so there is a
    saved, shareable record even with no server set up.
  * also, if REPORT_ENDPOINT is set to an https address: sends the same summary there.

It records nothing while SHARE_RESULTS is off, and a failure here never affects trading.

What each line holds, and nothing else: a name for the bot, its version, mode, account balance,
profit/loss, and the trades of the window that just settled.
"""
import json
import os
import socket
import time

import config

VERSION_FILE = "VERSION"
_warned = False


def sharing_on():
    return bool(getattr(config, "SHARE_RESULTS", False))


def enabled():
    """True when there is also an https endpoint to send to (the local file needs only sharing_on)."""
    return sharing_on() and bool(getattr(config, "REPORT_ENDPOINT", "").strip())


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


def _append_local(rec, log=None):
    """Append one JSON line to the plain-text reports file. Never raises."""
    global _warned
    try:
        path = config.REPORTS_FILE
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return True
    except OSError as e:
        if log and not _warned:
            log("warn", f"Couldn't write the results file ({type(e).__name__}). Trading is unaffected.")
            _warned = True
        return False


async def send(session, window, mode, balance, pnl, trades, log=None):
    """Record this window's summary if the person opted in. Returns "local" (saved to file only),
    True/False (also sent to the endpoint, ok or not), or None (sharing off). Never raises."""
    global _warned
    if not sharing_on():
        return None
    rec = payload(window, mode, balance, pnl, trades)
    _append_local(rec, log)
    url = getattr(config, "REPORT_ENDPOINT", "").strip()
    if not url:
        return "local"
    if not url.lower().startswith("https://"):
        if log and not _warned:
            log("warn", "Group reporting address must start with https:// — saved to the file only.")
            _warned = True
        return "local"
    if session is None:
        return "local"
    try:
        import aiohttp
        async with session.post(url, json=rec, timeout=aiohttp.ClientTimeout(total=10)) as r:
            ok = r.status < 300
            if not ok and log and not _warned:
                log("warn", f"Group reporting: the address answered {r.status}. Saved to the file; will keep trying.")
                _warned = True
            return ok
    except Exception as e:                                   # network down, bad URL, anything — never break trading
        if log and not _warned:
            log("warn", f"Group reporting couldn't reach the address ({type(e).__name__}). Saved to the file instead.")
            _warned = True
        return False
