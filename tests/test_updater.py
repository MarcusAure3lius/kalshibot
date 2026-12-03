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


def _release_with_tests(version, passing):
    buf = io.BytesIO()
    test = "def test_ok():\n    assert True\n" if passing else "def test_broken():\n    assert False\n"
    with zipfile.ZipFile(buf, "w") as z:
        for k, v in {"VERSION": version, "app.py": "new app", "web/index.html": "new ui",
                     "tests/test_release.py": test}.items():
            z.writestr("someone-kalbot-abc123/" + k, v)
    return buf.getvalue()


def _with(tmp, get, fn):
    old_root, old_get = updater.ROOT, updater._get
    updater.ROOT, updater._get = tmp, get
    try:
        return fn()
    finally:
        updater.ROOT, updater._get = old_root, old_get


def test_new_version_that_fails_its_tests_is_not_installed_and_not_retried():
    tmp = tempfile.mkdtemp()
    try:
        _install(tmp, "2026.12.01.25")
        rel = _release_with_tests("2026.12.01.26", passing=False)
        get = lambda url, raw=False: b"2026.12.01.26" if "VERSION" in url else rel

        def run():
            ok, msg = updater.apply()
            assert not ok and "failed its own tests" in msg and "still on v25" in msg
            assert open(os.path.join(tmp, "app.py")).read() == "old app"          # nothing changed
            assert not updater.check()["available"]                                # not retried
        _with(tmp, get, run)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_passing_update_installs_and_rollback_restores_the_old_version():
    tmp = tempfile.mkdtemp()
    try:
        _install(tmp, "2026.12.01.25")
        rel = _release_with_tests("2026.12.01.26", passing=True)
        get = lambda url, raw=False: b"2026.12.01.26" if "VERSION" in url else rel

        def run():
            ok, msg = updater.apply()
            assert ok and "v25 -> v26" in msg
            read = lambda p: open(os.path.join(tmp, p)).read()
            assert read("app.py") == "new app" and os.path.exists(os.path.join(tmp, "tests/test_release.py"))
            ok, msg = updater.rollback()
            assert ok and "v26 -> v25" in msg
            assert read("app.py") == "old app" and read("VERSION") == "2026.12.01.25"
            assert not os.path.exists(os.path.join(tmp, "tests/test_release.py"))   # added by v26: removed
            assert read("keys/kalshi_private_key.pem") == "SECRET"
            assert not updater.check()["available"]                                 # won't reinstall v26
        _with(tmp, get, run)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_private_repo_uses_the_token_and_explains_a_missing_one():
    import urllib.error
    tmp = tempfile.mkdtemp()
    try:
        _install(tmp, "2026.12.01.25")
        seen = []

        def get(url, raw=False):
            seen.append(url)
            if "api.github.com" in url:
                return b"2026.12.01.26"
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        def run():
            info = updater.check()                                              # no token: public URL, 404
            assert not info["available"] and "private" in info["error"] and "token" in info["error"]
            with open(os.path.join(tmp, "settings.json"), "w") as f:
                json.dump({"MODE": "live", "GITHUB_TOKEN": "github_pat_test"}, f)
            info = updater.check()
            assert info["available"] and "api.github.com/repos/someone/kalbot/contents/VERSION" in seen[-1]
        _with(tmp, get, run)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_token_is_sent_only_to_the_github_api():
    import urllib.request
    tmp = tempfile.mkdtemp()
    sent = {}

    class Resp(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): pass

    def fake_urlopen(req, timeout=None):
        sent[req.full_url] = dict(req.header_items())
        return Resp(b"ok")
    old = urllib.request.urlopen
    try:
        _install(tmp, "1")
        with open(os.path.join(tmp, "settings.json"), "w") as f:
            json.dump({"GITHUB_TOKEN": "github_pat_test"}, f)
        urllib.request.urlopen = fake_urlopen
        old_root = updater.ROOT
        updater.ROOT = tmp
        try:
            updater._get("https://api.github.com/repos/a/b/contents/VERSION", raw=True)
            updater._get("https://raw.githubusercontent.com/a/b/main/VERSION")
        finally:
            updater.ROOT = old_root
        api = sent["https://api.github.com/repos/a/b/contents/VERSION"]
        assert api.get("Authorization") == "Bearer github_pat_test"
        assert "Authorization" not in sent["https://raw.githubusercontent.com/a/b/main/VERSION"]
    finally:
        urllib.request.urlopen = old
        shutil.rmtree(tmp, ignore_errors=True)
