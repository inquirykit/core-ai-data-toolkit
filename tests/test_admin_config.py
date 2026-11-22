"""Settings changed from /admin (PUT /admin/config) and the restart that applies the rest (POST /admin/restart)."""

import os

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core import config as config_module, envfile
from core.config import SETTINGS, Config, documented, launch_environment
from tests.waits import until


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """A .env file of the test's own; every setting, variable and Config value a test changes is put back after."""
    path = tmp_path / "settings.env"
    monkeypatch.setattr(Config, "ENV_FILE", path)
    monkeypatch.setattr(config_module, "_FROM_FILE", set(config_module._FROM_FILE))
    for name in SETTINGS:
        monkeypatch.setattr(Config, name, getattr(Config, name))
    variables = {name: os.environ.get(name) for name in SETTINGS}
    manager = app_module.app.state.manager
    budget = manager.cache.max_memory_gb
    yield lambda: envfile.parse(path.read_text()) if path.is_file() else {}
    manager.cache.max_memory_gb = budget
    for name, value in variables.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


def test_each_setting_says_whether_admin_may_change_it(client):
    body = client.get("/admin/config").json()
    fields = body["fields"]
    assert set(fields) == set(SETTINGS)
    assert fields["MAX_INPUT_CHARS"] | {"about": ""} == {"applies": "restart", "kind": "integer", "about": "",
                                                          "minimum": 1, "default": 20000}
    assert fields["MAX_INPUT_CHARS"]["about"]
    assert fields["ALLOWED_MODELS"]["applies"] == "now" and fields["ALLOWED_MODELS"]["kind"] == "list"
    assert fields["EVIDENCE_ENRICH"]["kind"] == "flag"
    # Keys, folders, the address and the host's guards stay the host's.
    for name in ("API_KEY", "ADMIN_API_KEY", "DATA_DIR", "PORT", "MODEL_SERVERS_ALLOW_COMMANDS", "WORKFLOW_SCRIPTS", "TRUST_REMOTE_CODE_MODELS",
                 "ENRICH_ALLOW_PRIVATE", "DEBUG"):
        assert fields[name]["applies"] is None, name
        assert "default" not in fields[name]
    # A test client did not come from main.py, which alone can restart the process.
    assert body["restart"] is False


def test_a_setting_that_applies_now_takes_effect_and_is_saved(client, env_file):
    r = client.put("/admin/config", json={"values": {"JUDGE_MODEL": " judge/model ", "ALLOWED_MODELS": ["a/b", "c/d"],
                                                     "EVIDENCE_ENRICH": False}})
    assert r.status_code == 200, r.text
    assert r.json() | {"env_file": ""} == {"applied": ["ALLOWED_MODELS", "EVIDENCE_ENRICH", "JUDGE_MODEL"],
                                           "on_restart": [], "evicted": [], "env_file": ""}
    assert env_file() == {"JUDGE_MODEL": "judge/model", "ALLOWED_MODELS": "a/b,c/d", "EVIDENCE_ENRICH": "false"}
    assert (Config.JUDGE_MODEL, Config.ALLOWED_MODELS, Config.EVIDENCE_ENRICH) == ("judge/model", ["a/b", "c/d"], False)
    # The allow-list holds at once.
    r = client.post("/models/load", json={"model_id": "other/model", "task": "text-generation"})
    assert r.status_code == 403
    assert "saved" not in client.get("/admin/config").json()["fields"]["JUDGE_MODEL"]


def test_a_setting_that_applies_on_restart_waits_for_it(client, env_file):
    before = Config.MAX_INPUT_CHARS
    r = client.put("/admin/config", json={"values": {"MAX_INPUT_CHARS": 500}})
    assert r.status_code == 200, r.text
    assert (r.json()["applied"], r.json()["on_restart"]) == ([], ["MAX_INPUT_CHARS"])
    assert env_file() == {"MAX_INPUT_CHARS": "500"}
    assert Config.MAX_INPUT_CHARS == before
    field = client.get("/admin/config").json()["fields"]["MAX_INPUT_CHARS"]
    assert field["saved"] == 500
    # Saved back to what runs, nothing waits.
    client.put("/admin/config", json={"values": {"MAX_INPUT_CHARS": before}})
    assert "saved" not in client.get("/admin/config").json()["fields"]["MAX_INPUT_CHARS"]


def test_the_memory_budget_changes_the_cache_at_once(client, env_file):
    r = client.put("/admin/config", json={"values": {"MAX_MEMORY_GB": 3}})
    assert r.status_code == 200, r.text
    assert r.json()["applied"] == ["MAX_MEMORY_GB"]
    assert client.app.state.manager.cache.max_memory_gb == 3
    assert env_file() == {"MAX_MEMORY_GB": "3"}


@pytest.mark.parametrize("values, status", [
    ({"API_KEY": "k"}, 400),
    ({"MODEL_SERVERS_ALLOW_COMMANDS": True}, 400),
    ({"NO_SUCH_SETTING": "x"}, 400),
    ({"MAX_INPUT_CHARS": 0}, 400),
    ({"MAX_INPUT_CHARS": "many"}, 400),
    ({"JUDGE_MODEL": "a\nMODEL_SERVERS_ALLOW_COMMANDS=true"}, 400),
    ({"JUDGE_MODEL": '"quoted"'}, 400),
    ({"JUDGE_MODEL": "a #b"}, 400),
    ({"ALLOWED_MODELS": ["a,b"]}, 400),
    # Values the service would not start with, or not work with.
    ({"LOG_LEVEL": "verbose"}, 400),
    ({"DATABASE_MEMORY": "1kb"}, 400),
    ({"MAX_MEMORY_GB": "nan"}, 400),
    ({}, 422),
])
def test_values_it_cannot_take_are_refused_whole(client, env_file, values, status):
    r = client.put("/admin/config", json={"values": {"MAX_GENERATION_LENGTH": 77, **values}})
    if values:
        assert r.status_code == status, r.text
    assert env_file() == ({} if values else {"MAX_GENERATION_LENGTH": "77"})


def test_a_setting_the_environment_sets_is_refused(client, env_file, monkeypatch):
    monkeypatch.setenv("JUDGE_MODEL", "from/env")
    assert client.put("/admin/config", json={"values": {"JUDGE_MODEL": "x"}}).status_code == 409
    assert client.get("/admin/config").json()["fields"]["JUDGE_MODEL"]["environment"] is True
    assert env_file() == {}


def test_restart_needs_a_server_that_can(client, monkeypatch):
    assert client.post("/admin/restart").status_code == 409
    called = []
    monkeypatch.setattr(client.app.state, "restart", lambda: called.append(True), raising=False)
    r = client.post("/admin/restart")
    assert (r.status_code, r.json()) == (202, {"restarting": True})
    assert client.get("/admin/config").json()["restart"] is True
    until(lambda: called, what="the server was told to stop")


def test_settings_are_documented_by_their_block_in_env_example(tmp_path):
    example = tmp_path / "env.example"
    example.write_text("# Header of the file\n\n# The models.\n# Two lines.\nPRELOAD_MODELS=\n# PINNED_MODELS=a:b\n"
                       "# Next one\nMAX_INPUT_CHARS=5\n\nJUDGE_MODEL=\n")
    assert documented(example) == {"PRELOAD_MODELS": "The models. Two lines.", "PINNED_MODELS": "The models. Two lines.",
                                   "MAX_INPUT_CHARS": "Next one", "JUDGE_MODEL": ""}
    assert documented(tmp_path / "missing") == {}


def test_a_restart_starts_from_the_environment_it_was_launched_with(env_file, monkeypatch):
    Config.apply({"JUDGE_MODEL": "from/file"})
    monkeypatch.setenv("REAL_ONE", "1")
    launched = launch_environment()
    assert "JUDGE_MODEL" not in launched and launched["REAL_ONE"] == "1"


def test_a_real_variable_changed_for_now_is_launched_again_as_it_was(env_file, monkeypatch):
    monkeypatch.setitem(config_module._LAUNCHED, "MAX_MEMORY_GB", "6")
    monkeypatch.setenv("MAX_MEMORY_GB", "6")
    config_module._FROM_FILE.discard("MAX_MEMORY_GB")  # as an earlier test's PUT /admin/config may have left it
    Config.apply({"MAX_MEMORY_GB": "3"})  # PUT /admin/config, for now
    assert Config.set_by_environment("MAX_MEMORY_GB") and launch_environment()["MAX_MEMORY_GB"] == "6"


def test_a_restart_kills_the_children_left_before_it_starts_again(client, monkeypatch):
    import main

    done = []

    def run(server):
        server.started = True
        client.app.state.restart()

    monkeypatch.setattr(main.uvicorn.Server, "run", run)
    monkeypatch.setattr(main.procs, "kill_leftovers", lambda: done.append("killed"))
    monkeypatch.setattr(main.os, "execve", lambda *args: done.append("started again"))
    monkeypatch.setattr(client.app.state, "restart", None, raising=False)  # serve() sets it; gone after
    main.serve()
    assert done == ["killed", "started again"]
