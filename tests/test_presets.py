"""Saved settings presets: save, load, delete, and the one that loads every time the bot starts."""
import json, os, sys
import pytest
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config                                   # noqa: E402
from bot import presets                         # noqa: E402


@pytest.fixture(autouse=True)
def tmp_presets(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "PRESETS_FILE", str(tmp_path / "hist" / "presets.json"))
    monkeypatch.setattr(config, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    keep = config.current()
    yield
    config.apply(keep)


def test_save_and_load_round_trip():
    config.apply({"MIDFAV_TAKE_PROFIT": 0.97, "HARD_STOP_PRICE": 0.07})
    presets.save("  My   setup ")
    config.apply({"MIDFAV_TAKE_PROFIT": 0.90, "HARD_STOP_PRICE": 0.02})
    assert presets.listing()["presets"][0]["name"] == "My setup"
    config.apply(presets.values("my setup"))       # names match regardless of case
    assert config.MIDFAV_TAKE_PROFIT == 0.97 and config.HARD_STOP_PRICE == 0.07


def test_account_settings_are_never_saved_or_changed():
    config.apply({"MODE": "paper", "GITHUB_TOKEN": "secret-token", "KALSHI_KEY_ID": "abc"})
    presets.save("p")
    raw = json.load(open(config.PRESETS_FILE))
    assert not {"MODE", "GITHUB_TOKEN", "KALSHI_KEY_ID", "UPDATE_REPO"} & set(raw["presets"][0]["values"])
    raw["presets"][0]["values"]["MODE"] = "live"            # even a hand-edited file can't switch to live
    json.dump(raw, open(config.PRESETS_FILE, "w"))
    assert "MODE" not in presets.values("p")


def test_saving_same_name_replaces_and_delete_clears_startup():
    presets.save("A"); presets.save("a"); presets.save("B")
    assert [p["name"] for p in presets.listing()["presets"]] == ["a", "B"]
    presets.set_startup("B")
    assert presets.listing()["startup"] == "B"
    presets.delete("b")
    assert presets.listing() == {"presets": [{"name": "a", "saved": presets.listing()["presets"][0]["saved"], "count":
                                              presets.listing()["presets"][0]["count"]}], "startup": None}


def test_errors():
    with pytest.raises(ValueError):
        presets.save("   ")
    with pytest.raises(KeyError):
        presets.values("nope")
    with pytest.raises(KeyError):
        presets.set_startup("nope")


def test_unknown_settings_from_older_or_newer_versions_are_ignored():
    presets.save("p")
    raw = json.load(open(config.PRESETS_FILE))
    raw["presets"][0]["values"]["SOME_OLD_SETTING"] = 5
    json.dump(raw, open(config.PRESETS_FILE, "w"))
    assert "SOME_OLD_SETTING" not in presets.values("p")


def test_startup_preset_loads_when_the_bot_starts():
    import app
    config.apply({"MIDFAV_TAKE_PROFIT": 0.96})
    presets.save("start"); presets.set_startup("start")
    config.apply({"MIDFAV_TAKE_PROFIT": 0.90})
    assert app.apply_startup_preset() == "start"
    assert config.MIDFAV_TAKE_PROFIT == 0.96
    assert json.load(open(config.SETTINGS_FILE))["MIDFAV_TAKE_PROFIT"] == 0.96   # saved, so it sticks


def test_no_startup_preset_or_broken_file_changes_nothing():
    import app
    assert app.apply_startup_preset() is None
    os.makedirs(os.path.dirname(config.PRESETS_FILE), exist_ok=True)
    open(config.PRESETS_FILE, "w").write("{not json")
    assert app.apply_startup_preset() is None and presets.listing()["presets"] == []


def test_api(aiohttp_client=None):
    import asyncio, app
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    async def go():
        a = web.Application()
        a.add_routes([web.get("/api/presets", app.get_presets), web.post("/api/presets/{action}", app.presets_action)])
        async with TestClient(TestServer(a)) as c:
            config.apply({"MIDFAV_TAKE_PROFIT": 0.95})
            r = await (await c.post("/api/presets/save", json={"name": "Mine"})).json()
            assert r["ok"] and r["presets"][0]["name"] == "Mine"
            config.apply({"MIDFAV_TAKE_PROFIT": 0.80})
            r = await (await c.post("/api/presets/load", json={"name": "Mine"})).json()
            assert r["ok"] and r["values"]["MIDFAV_TAKE_PROFIT"] == 0.95
            r = await (await c.post("/api/presets/startup", json={"name": "Mine"})).json()
            assert r["startup"] == "Mine"
            r = await (await c.post("/api/presets/load", json={"name": "Nope"})).json()
            assert not r["ok"] and "Nope" in r["error"]
            r = await (await c.post("/api/presets/save", json={"name": ""})).json()
            assert not r["ok"]
            r = await (await c.get("/api/presets")).json()
            assert r["startup"] == "Mine"
    asyncio.run(go())
