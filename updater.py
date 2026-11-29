"""Self-updater. Pulls the newest kalbot from its GitHub repo and swaps in the new code while
keeping everything that's yours: your key, settings, trade history, journal, recorded data
and the installed packages.

    python updater.py            check and update if a newer version exists
    python updater.py --check    only say whether one exists

Uses only Python's standard library so it works before anything else is installed.
Where updates come from: the UPDATE_SOURCE file (owner/repo or owner/repo@branch),
or "Update source" in Settings > Account if you set one there.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
# Never touched by an update: your data, and the launchers (Windows reads start.bat while it runs).
KEEP = {"keys", "data", "logs", "backup", ".venv", "settings.json", "trades.csv", "journal.csv",
        "UPDATE_SOURCE", "start.bat", "start.command", "start.sh", ".git"}
TIMEOUT = 15


def version():
    try:
        with open(os.path.join(ROOT, "VERSION")) as f:
            return f.read().strip()
    except OSError:
        return "0"


def source():
    """(repo, branch) or (None, None)."""
    src = ""
    try:
        with open(os.path.join(ROOT, "settings.json")) as f:
            src = (json.load(f).get("UPDATE_REPO") or "").strip()
    except (OSError, ValueError):
        pass
    if not src:
        try:
            with open(os.path.join(ROOT, "UPDATE_SOURCE")) as f:
                src = f.read().strip()
        except OSError:
            pass
    src = src.replace("https://github.com/", "").strip("/ ")
    if not src or "/" not in src:
        return None, None
    repo, _, branch = src.partition("@")
    return repo, (branch or "main")


def number(v):
    """Release number shown as v5, v6, ... The VERSION file stores it as year.month.day.N
    ("2026.11.28.6" = v6) so copies running older updaters still see each release as newer."""
    parts = [int(p) if p.isdigit() else 0 for p in str(v).strip().lstrip("vV").replace("-", ".").split(".")]
    if len(parts) > 1 and parts[0] >= 2000:
        return parts[-1]
    return parts[0] if parts else 0


def label(v):
    return f"v{number(v)}"


def _key(v):
    return number(v)


def _get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "kalbot-updater", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def check():
    """{"current", "latest", "available", "source", "error"}"""
    repo, branch = source()
    cur = version()
    out = {"current": cur, "latest": None, "available": False, "source": f"{repo}@{branch}" if repo else "", "error": ""}
    if not repo:
        out["error"] = "No update source set yet."
        return out
    try:
        latest = _get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION?t={int(time.time())}").decode().strip()
        out["latest"] = latest
        out["available"] = _key(latest) > _key(cur)
    except Exception as e:                       # offline, repo private or missing
        out["error"] = f"Couldn't reach {repo}: {e}"
    return out


def apply():
    """Download and install the newest version. Returns (ok, message)."""
    info = check()
    if info["error"]:
        return False, info["error"]
    if not info["available"]:
        return True, f"Already up to date ({label(info['current'])})."
    repo, branch = source()
    try:
        data = _get(f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}")
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:
        return False, f"Download failed: {e}"
    names = z.namelist()
    top = names[0].split("/")[0] + "/" if names else ""
    if top + "app.py" not in names or top + "VERSION" not in names:
        return False, "The download doesn't look like kalbot. Nothing was changed."
    with tempfile.TemporaryDirectory() as tmp:
        z.extractall(tmp)
        src = os.path.join(tmp, top.rstrip("/"))
        backup = os.path.join(ROOT, "backup", info["current"])
        for name in os.listdir(src):
            if name in KEEP:
                continue
            new, old = os.path.join(src, name), os.path.join(ROOT, name)
            if os.path.exists(old):                     # keep the previous version for rollback
                dst = os.path.join(backup, name)
                os.makedirs(backup, exist_ok=True)
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                shutil.move(old, dst)
            if os.path.isdir(new):
                shutil.copytree(new, old)
            else:
                shutil.copy2(new, old)
    return True, f"Updated {label(info['current'])} -> {label(info['latest'])}."


if __name__ == "__main__":
    if "--check" in sys.argv:
        print(json.dumps(check()))
        sys.exit(0)
    if "--if-auto" in sys.argv:
        try:
            with open(os.path.join(ROOT, "settings.json")) as f:
                if json.load(f).get("AUTO_UPDATE") is False:
                    sys.exit(0)
        except (OSError, ValueError):
            pass
        if not source()[0]:
            sys.exit(0)
    print("  Checking for updates...")
    ok, msg = apply()
    print(f"  Updates: {msg}")
    sys.exit(0)            # never block startup because of an update problem
