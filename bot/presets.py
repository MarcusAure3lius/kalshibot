"""Saved settings: named snapshots of your trading settings, kept in the history folder so they
survive updates and re-downloads. One can be marked to load every time the bot starts.

Account settings (mode, keys, tokens, update source) are never saved in or changed by a preset.
"""
import json, os, time

import config

MAX_PRESETS = 30
MAX_NAME = 40


def _skip():
    return {n for n, _, _, _, g in config.FIELDS if g == "Account"}


def _read():
    try:
        with open(config.PRESETS_FILE) as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("presets"), list):
            return d
    except (OSError, ValueError):
        pass
    return {"presets": [], "startup": None}


def _write(d):
    os.makedirs(os.path.dirname(config.PRESETS_FILE), exist_ok=True)
    tmp = config.PRESETS_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, config.PRESETS_FILE)


def _clean(name):
    name = " ".join(str(name or "").split())[:MAX_NAME]
    if not name:
        raise ValueError("Give the preset a name.")
    return name


def snapshot():
    """The current trading settings (everything but the Account tab)."""
    skip = _skip()
    return {k: v for k, v in config.current().items() if k not in skip}


def listing():
    d = _read()
    return {"presets": [{"name": p["name"], "saved": p.get("saved"), "count": len(p.get("values", {}))}
                        for p in d["presets"]], "startup": d.get("startup")}


def save(name):
    name = _clean(name)
    d = _read()
    rest = [p for p in d["presets"] if p["name"].lower() != name.lower()]
    if len(rest) >= MAX_PRESETS:
        raise ValueError(f"You can keep up to {MAX_PRESETS} presets. Delete one first.")
    d["presets"] = rest + [{"name": name, "saved": time.strftime("%Y-%m-%d %H:%M"), "values": snapshot()}]
    if d.get("startup") and d["startup"].lower() == name.lower():
        d["startup"] = name
    _write(d)
    return listing()


def _find(d, name):
    for p in d["presets"]:
        if p["name"].lower() == str(name or "").lower():
            return p
    raise KeyError(f"No preset named “{name}”.")


def values(name):
    """A preset's settings, limited to ones this version knows, never Account settings."""
    p = _find(_read(), name)
    skip = _skip()
    return {k: v for k, v in p.get("values", {}).items() if k in config.DEFAULTS and k not in skip}


def delete(name):
    d = _read()
    p = _find(d, name)
    d["presets"].remove(p)
    if d.get("startup") and d["startup"].lower() == p["name"].lower():
        d["startup"] = None
    _write(d)
    return listing()


def set_startup(name):
    d = _read()
    d["startup"] = _find(d, name)["name"] if name else None
    _write(d)
    return listing()


def startup_values():
    """(name, values) of the preset marked to load at start, or (None, None)."""
    d = _read()
    name = d.get("startup")
    if not name:
        return None, None
    try:
        return name, values(name)
    except KeyError:
        return None, None
