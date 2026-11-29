"""Self-updater: swaps code, keeps the user's key/settings/history, backs up the old version."""
import io
import json
import os
import shutil
import sys
import tempfile
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import updater  # noqa: E402


def _install(tmp, version):
    os.makedirs(os.path.join(tmp, "keys"))
    os.makedirs(os.path.join(tmp, "web"))
    files = {"VERSION": version, "app.py": "old app", "web/index.html": "old ui", "keys/kalshi_private_key.pem": "SECRET",
             "settings.json": json.dumps({"MODE": "live"}), "journal.csv": "history", "start.bat": "old launcher",
             "UPDATE_SOURCE": "someone/kalbot"}
    for k, v in files.items():
        with open(os.path.join(tmp, k), "w") as f:
            f.write(v)


def _release(version):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in {"VERSION": version, "app.py": "new app", "web/index.html": "new ui", "bot/new.py": "x",
                     "start.bat": "evil launcher", "keys/kalshi_private_key.pem": "REPLACED", "settings.json": "{}"}.items():
            z.writestr("kalbot-main/" + k, v)
    return buf.getvalue()


def test_update_replaces_code_and_keeps_user_files():
    tmp = tempfile.mkdtemp()
    old_root, old_get = updater.ROOT, updater._get
    try:
        _install(tmp, "2026.11.28.4")
        updater.ROOT = tmp
        rel = _release("2026.12.1.5")
        updater._get = lambda url: b"2026.12.1.5\n" if "raw.githubusercontent" in url else rel
        info = updater.check()
        assert info["available"] and info["source"] == "someone/kalbot@main"
        ok, msg = updater.apply()
        assert ok and "v4 -> v5" in msg
        read = lambda p: open(os.path.join(tmp, p)).read()
        assert read("VERSION") == "2026.12.1.5" and read("app.py") == "new app" and read("web/index.html") == "new ui"
        assert read("bot/new.py") == "x"
        assert read("keys/kalshi_private_key.pem") == "SECRET"           # never touched
        assert json.loads(read("settings.json")) == {"MODE": "live"}
        assert read("journal.csv") == "history" and read("start.bat") == "old launcher"
        assert read("backup/2026.11.28.4/app.py") == "old app"          # rollback copy
        assert updater.apply() == (True, "Already up to date (v5).")
    finally:
        updater.ROOT, updater._get = old_root, old_get
        shutil.rmtree(tmp, ignore_errors=True)


def test_bad_download_changes_nothing():
    tmp = tempfile.mkdtemp()
    old_root, old_get = updater.ROOT, updater._get
    try:
        _install(tmp, "1")
        updater.ROOT = tmp
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("junk-main/readme.txt", "not kalbot")
        updater._get = lambda url: b"2" if "raw.githubusercontent" in url else buf.getvalue()
        ok, msg = updater.apply()
        assert not ok and open(os.path.join(tmp, "app.py")).read() == "old app"
        updater._get = lambda url: (_ for _ in ()).throw(OSError("offline"))
        assert updater.check()["error"]                                    # offline: reports, doesn't crash
    finally:
        updater.ROOT, updater._get = old_root, old_get
        shutil.rmtree(tmp, ignore_errors=True)


def test_simple_version_numbers_beat_old_dated_ones():
    assert updater.number("2026.11.28.5") == 5 and updater.number("6") == 6 and updater.label("v7") == "v7"
    assert updater._key("6") > updater._key("2026.11.28.5") and updater._key("10") > updater._key("9")
