"""Self-updater. Pulls the newest kalbot from its GitHub repo and swaps in the new code while
keeping everything that's yours: your key, settings, trade history, journal, recorded data
and the installed packages.

    python updater.py              check and update if a newer version exists
    python updater.py --check      only say whether one exists
    python updater.py --rollback   go back to the version before the last update

A private repo needs a GitHub token (Settings > Account), read-only, for this repo only.
Before anything is replaced, the new version's own tests run on the download; if they fail,
nothing is installed.

Uses only Python's standard library so it works before anything else is installed.
Where updates come from: the UPDATE_SOURCE file (owner/repo or owner/repo@branch),
or "Update source" in Settings > Account if you set one there.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
# Never touched by an update: your data, and the launchers (Windows reads start.bat while it runs).
KEEP = {"keys", "data", "logs", "backup", ".venv", "settings.json", "trades.csv", "journal.csv",
        "UPDATE_SOURCE", "mind_data", "trader_data", "start.bat", "start.command", "start.sh", ".git"}
TIMEOUT = 15


def _last_update_file():                 # what the last update replaced, for --rollback
    return os.path.join(ROOT, "backup", "last_update.json")


def _skip_file():                        # a version that failed its tests: don't retry it
    return os.path.join(ROOT, "backup", "skip_version.txt")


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


def token():
    """GitHub token for a private repo: Settings > Account, or the KALBOT_GITHUB_TOKEN variable."""
    try:
        with open(os.path.join(ROOT, "settings.json")) as f:
            t = (json.load(f).get("GITHUB_TOKEN") or "").strip()
    except (OSError, ValueError):
        t = ""
    return t or os.environ.get("KALBOT_GITHUB_TOKEN", "").strip()


def _get(url, raw=False):
    headers = {"User-Agent": "kalbot-updater", "Cache-Control": "no-cache"}
    if url.startswith("https://api.github.com/"):
        headers["Accept"] = "application/vnd.github.raw" if raw else "application/vnd.github+json"
        if token():
            headers["Authorization"] = f"Bearer {token()}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        return r.read()


def _latest_version(repo, branch):
    if token():                                  # private repo: the API with the token
        return _get(f"https://api.github.com/repos/{repo}/contents/VERSION?ref={branch}", raw=True).decode().strip()
    return _get(f"https://raw.githubusercontent.com/{repo}/{branch}/VERSION?t={int(time.time())}").decode().strip()


def _download(repo, branch):
    if token():
        return _get(f"https://api.github.com/repos/{repo}/zipball/{branch}")
    return _get(f"https://codeload.github.com/{repo}/zip/refs/heads/{branch}")


def _skipped():
    try:
        with open(_skip_file()) as f:
            return f.read().strip()
    except OSError:
        return ""


def _tests_pass(src):
    """Run the downloaded version's own tests before installing it. (ok, last lines of output)"""
    if not os.path.isdir(os.path.join(src, "tests")):
        return True, "no tests in the download"
    env = dict(os.environ, KALBOT_HISTORY_DIR=tempfile.mkdtemp(prefix="kalbot-update-test-"))
    env.pop("KALBOT_API_BASE", None)
    for _ in range(2):                           # some tests race the clock: only two failures in a row count
        try:
            r = subprocess.run([sys.executable, "-m", "pytest", "-q", "-x", "-p", "no:cacheprovider", "tests"],
                               cwd=src, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=600)
        except Exception as e:
            return False, f"couldn't run its tests: {e}"
        out = (r.stdout + "\n" + r.stderr).strip()
        try:                                     # the full story, for finding out what went wrong
            os.makedirs(os.path.join(ROOT, "logs"), exist_ok=True)
            with open(os.path.join(ROOT, "logs", "update-test.log"), "w", encoding="utf-8") as f:
                f.write(out)
        except OSError:
            pass
        if r.returncode == 0:
            return True, out.splitlines()[-1][-300:] if out else ""
    lines = out.splitlines()
    named = [x for x in lines if x.startswith(("FAILED", "ERROR"))]
    return False, " ".join(named[:2] or lines[-2:])[-300:]


def check():
    """{"current", "latest", "available", "source", "error"}"""
    repo, branch = source()
    cur = version()
    out = {"current": cur, "latest": None, "available": False, "source": f"{repo}@{branch}" if repo else "", "error": ""}
    if not repo:
        out["error"] = "No update source set yet."
        return out
    try:
        latest = _latest_version(repo, branch)
        out["latest"] = latest
        out["available"] = _key(latest) > _key(cur) and latest != _skipped()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403, 404):
            out["error"] = (f"Couldn't reach {repo}: it's private or the token is wrong. Add a GitHub token "
                            f"in Settings > Account." if not token() else
                            f"Couldn't reach {repo} with your GitHub token (HTTP {e.code}). Check it can read this repo.")
        else:
            out["error"] = f"Couldn't reach {repo}: {e}"
    except Exception as e:                       # offline or missing
        out["error"] = f"Couldn't reach {repo}: {e}"
    return out


def apply(verify=True):
    """Download and install the newest version. Returns (ok, message)."""
    info = check()
    if info["error"]:
        return False, info["error"]
    if not info["available"]:
        return True, f"Already up to date ({label(info['current'])})."
    repo, branch = source()
    try:
        data = _download(repo, branch)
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
        if verify:
            ok, why = _tests_pass(src)
            if not ok:
                try:
                    os.makedirs(os.path.dirname(_skip_file()), exist_ok=True)
                    with open(_skip_file(), "w") as f:
                        f.write(info["latest"])
                except OSError:
                    pass
                return False, (f"{label(info['latest'])} failed its own tests, so it wasn't installed "
                               f"(you're still on {label(info['current'])}): {why}")
        backup = os.path.join(ROOT, "backup", info["current"])
        replaced = []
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
            replaced.append(name)
    try:
        with open(_last_update_file(), "w") as f:
            json.dump({"from": info["current"], "to": info["latest"], "names": replaced, "t": time.time()}, f)
    except OSError:
        pass
    return True, f"Updated {label(info['current'])} -> {label(info['latest'])}."


def rollback():
    """Put back the version the last update replaced. (ok, message)"""
    try:
        with open(_last_update_file()) as f:
            last = json.load(f)
    except (OSError, ValueError):
        return False, "No update to roll back."
    backup = os.path.join(ROOT, "backup", last["from"])
    if not os.path.isdir(backup):
        return False, f"The backup of {label(last['from'])} is missing."
    for name in last.get("names", []):
        cur, old = os.path.join(ROOT, name), os.path.join(backup, name)
        if not os.path.exists(old):
            if os.path.isdir(cur):
                shutil.rmtree(cur)
            elif os.path.exists(cur):
                os.remove(cur)
            continue
        if os.path.isdir(cur):
            shutil.rmtree(cur)
        elif os.path.exists(cur):
            os.remove(cur)
        if os.path.isdir(old):
            shutil.copytree(old, cur)
        else:
            shutil.copy2(old, cur)
    try:
        os.makedirs(os.path.dirname(_skip_file()), exist_ok=True)
        with open(_skip_file(), "w") as f:
            f.write(last["to"])              # don't reinstall the version we just backed out of
        os.remove(_last_update_file())
    except OSError:
        pass
    return True, f"Rolled back {label(last['to'])} -> {label(last['from'])}."


if __name__ == "__main__":
    if "--check" in sys.argv:
        print(json.dumps(check()))
        sys.exit(0)
    if "--rollback" in sys.argv:
        print("  " + rollback()[1])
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
