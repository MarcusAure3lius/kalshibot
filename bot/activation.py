"""One-time activation for this copy of the bot.

The access phrase itself is never stored — only a slow PBKDF2 hash of it. On a correct entry the
bot writes a small unlock token to its data folder (not this code folder), bound to this machine, so
copying an already-unlocked folder to another computer leaves it locked until the phrase is entered
there.

This is a deterrent against casual copy-and-run sharing, not unbreakable protection: anyone who can
read this source can see and remove the check. For real protection, don't distribute the source.
"""
import hashlib
import os
import platform
import uuid

import config

# PBKDF2-SHA256 of the access phrase. The phrase is not here; only these verifier parameters are.
_S = "fc427fc74b13f776c300acc42506bf3c"
_N = 240000
_K = "59214ec8f73a7191c1a2b79b9adcd143ae5875ea5e26c1ee611a1013fa541685"


def _token_path():
    return os.path.join(config.HISTORY_DIR, ".kalbot_activation")


def _machine():
    """A value that stays the same on this computer but differs on another one."""
    raw = f"{uuid.getnode()}|{platform.node()}|{platform.system()}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _expected():
    return hashlib.sha256((_K + _machine()).encode()).hexdigest()


def verify(phrase):
    try:
        dk = hashlib.pbkdf2_hmac("sha256", (phrase or "").encode(), bytes.fromhex(_S), _N).hex()
    except Exception:
        return False
    return _eq(dk, _K)


def is_unlocked():
    try:
        with open(_token_path()) as f:
            return _eq(f.read().strip(), _expected())
    except OSError:
        return False


def activate(phrase):
    if not verify(phrase):
        return False
    try:
        os.makedirs(config.HISTORY_DIR, exist_ok=True)
        tmp = _token_path() + ".tmp"
        with open(tmp, "w") as f:
            f.write(_expected())
        os.replace(tmp, _token_path())
    except OSError:
        return False
    return True


def _eq(a, b):
    """Length-safe constant-time compare."""
    if len(a) != len(b):
        return False
    r = 0
    for x, y in zip(a, b):
        r |= ord(x) ^ ord(y)
    return r == 0
