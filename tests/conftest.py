import base64
import os
import sys
import tempfile
import types

# Make the packages (src/) importable and keep tests independent of local env.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
os.environ.setdefault("DEBUG", "false")
os.environ["API_KEY"] = ""
os.environ["ALLOWED_MODELS"] = ""
os.environ["ADMIN_API_KEY"] = ""
# Each test run gets its own throwaway database and settings file, so a
# developer's .env never leaks into the tests.
_TMP = tempfile.mkdtemp(prefix="ai-toolkit-tests-")
os.environ["ENV_FILE"] = os.path.join(_TMP, "settings.env")
os.environ["SETUP_WIZARD"] = "true"
os.environ.pop("SETUP_CODE", None)
os.environ.setdefault("IMAGE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "images"))
# No model servers from a developer's file, and no Hub lookups for size estimates.
os.environ["MODEL_SERVERS_FILE"] = os.path.join(_TMP, "model_servers.toml")
os.environ["MODEL_SERVERS_ALLOW_COMMANDS"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"
# The app evicts an idle model at once, as the route tests expect; tests/test_scheduling.py sets keep and turn itself.
os.environ["MODEL_KEEP_S"] = "0"
os.environ["MODEL_TURN_S"] = "0"
# The app's models are on the CPU, whatever the host has: on a Mac, auto would be its GPU, whose work takes turns.
os.environ["DEFAULT_DEVICE"] = "cpu"
# A throwaway DATA_DIR for everything the service keeps: the database, job and bucket files, model servers saved
# from /admin, evidence captures and their key, the saved keys.
os.environ["DATA_DIR"] = os.path.join(_TMP, "data")
# No job environments, no time stamping authority, every enricher's terms.
os.environ["JOB_ENVS_DIR"] = os.path.join(_TMP, "envs")
os.environ["EVIDENCE_TSA_URL"] = ""
os.environ["ENRICHER_TERMS"] = "open,attribution,non_commercial,paid"
# The saved keys are opened by this master key: nothing reaches the developer's credential store.
os.environ["SECRETS_MASTER_KEY"] = base64.urlsafe_b64encode(b"test-master-key-only-for-tests!!").decode()
os.environ.pop("SECRETS_MASTER_KEY_FILE", None)
os.environ["PYTHON_KEYRING_BACKEND"] = "keyring.backends.null.Keyring"


import pytest


# Set by pytest for each test, by torch when a model first loads, and by evals/judge.py when first imported: not a
# test's to put back.
NOT_THE_TESTS = {"PYTEST_CURRENT_TEST", "TORCHINDUCTOR_CACHE_DIR", "PYDANTIC_AI_NO_BANNER"}


@pytest.fixture(autouse=True)
def environment_left_as_found():
    """A test leaves os.environ as it found it: a variable left set (Config.apply() writes them) stays for every later
    test of the process, which then passes or fails by which files ran before it in the same process. Empty is as
    unset, as it is to the service, which removes a key by setting it empty."""
    before = dict(os.environ)
    yield
    after = dict(os.environ)
    changed = sorted(name for name in (before.keys() | after.keys()) - NOT_THE_TESTS
                     if (before.get(name) or None) != (after.get(name) or None))
    assert not changed, f"The test left these environment variables changed: {changed}"


@pytest.fixture(autouse=True)
def host_memory_is_unknown(monkeypatch):
    """The memory free on the host never limits a load: what this machine has free (models/device.py) would make a
    test pass here and fail on a smaller one. A test of free memory sets its own."""
    from models import device

    monkeypatch.setattr(device, "free_bytes", lambda device: None)


@pytest.fixture(autouse=True, scope="session")
def unloads_skip_the_full_gc():
    """An unload runs a full gc.collect() (models/device.py's release()), which walks every object in the process: once
    earlier tests have imported torch and transformers, about a third of a second an unload, which was a fifth of a run
    and long enough a pause to fail the timing tests of tests/test_scheduling.py. The fakes hold no memory for it to
    free. The rest of release() still runs. For the whole session, so a module's client unloading its models as it
    stops, after its last test, skips it too."""
    from models import device

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(device, "gc", types.SimpleNamespace(collect=lambda *args: 0))
        yield


@pytest.fixture(autouse=True)
def fresh_fake_models():
    """FakeModel keeps its instances, log and delays on the class: every test starts without any. Imported here, not
    at the top, so the settings above are in place before anything reads them."""
    from tests.fakes import FakeModel

    FakeModel.reset()


# Where a database cursor was opened on the event loop during the current test (pytest_configure watches).
ON_THE_LOOP: list = []
# Where the app's model manager answered a request nobody tagged during the current test (pytest_configure watches).
UNTAGGED: list = []


def pytest_configure(config):
    """DuckDB calls block, so none runs on the event loop (AGENTS.md): a database cursor opened on a thread that is
    running one, which is where every call starts, is refused and noted, and the test fails at its end
    (``no_database_calls_on_the_loop``), even when the refusal was caught (a 500, a task's log).

    Every request the app's model manager answers is tagged (models/events.py): a client's by the middleware, a
    task's by the task runner, a dry run's by ``on_behalf``. One with no context set is noted, and the test fails at
    its end (``model_requests_tagged``): it would run low and untraced, and show as nobody's in the request log. A
    manager a test builds itself is not watched."""
    import asyncio
    import traceback

    from db import engine
    from models import manager
    from models.events import request_context

    serve = manager.ModelManager._serve

    async def tagged(self, *args, **kwargs):
        app_module = sys.modules.get("api.app")
        if request_context.get() is None and app_module is not None and self is app_module.app.state.manager:
            UNTAGGED.append("".join(traceback.format_stack(limit=10)[:-1]))
        return await serve(self, *args, **kwargs)

    manager.ModelManager._serve = tagged

    opened = engine.Database.open

    def open_off_the_loop(self):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return opened(self)
        ON_THE_LOOP.append("".join(traceback.format_stack(limit=8)[:-1]))
        raise AssertionError("A database call on the event loop: make it @on_pool (db/engine.py)")

    engine.Database.open = open_off_the_loop


@pytest.fixture(autouse=True)
def no_database_calls_on_the_loop():
    """The test fails on one made while it ran; one made outside any test is left for pytest_sessionfinish."""
    before = len(ON_THE_LOOP)
    yield
    during = ON_THE_LOOP[before:]
    del ON_THE_LOOP[before:]
    assert not during, f"A database call on the event loop: make it @on_pool (db/engine.py)\n{during[0]}"


@pytest.fixture(autouse=True)
def model_requests_tagged():
    """The test fails on a request the app's model manager answered with no context set."""
    before = len(UNTAGGED)
    yield
    during = UNTAGGED[before:]
    del UNTAGGED[before:]
    assert not during, f"The app's model manager answered a request nobody tagged (models/events.py)\n{during[0]}"


# The seconds each test took when it last ran, by node ID, kept in pytest's cache: what `make test` orders files by.
SECONDS_KEY = "toolkit/test_seconds"
SECONDS: dict[str, float] = {}


def pytest_collection_modifyitems(config, items):
    """Under xdist (`make test`), the files that take longest go to the workers first, so no long one starts last and
    runs alone while the others wait (xdist's own order, by number of tests, the Makefile turns off). A file's time
    is the sum of its tests' last times, a test not timed yet counting one second; a file keeps its own order."""
    cache = getattr(config, "cache", None)
    if cache is None or not hasattr(config, "workerinput"):
        return
    seconds = cache.get(SECONDS_KEY, {})
    files: dict[str, float] = {}
    for item in items:
        file = item.nodeid.split("::")[0]
        files[file] = files.get(file, 0.0) + seconds.get(item.nodeid, 1.0)
    items.sort(key=lambda item: -files[item.nodeid.split("::")[0]])


def pytest_runtest_logreport(report):
    """Notes each test's time, its setup and teardown included (on the controller, every worker's tests)."""
    SECONDS[report.nodeid] = SECONDS.get(report.nodeid, 0.0) + report.duration


def pytest_sessionfinish(session):
    """A database call on the event loop outside any test (a module's client starting or stopping) fails the run.
    The tests' times are kept for the next run's order, by the controller, over the times of tests that did not run."""
    if ON_THE_LOOP:
        print(f"\nA database call on the event loop outside a test: make it @on_pool (db/engine.py)\n{ON_THE_LOOP[0]}")
        session.exitstatus = 1
    cache = getattr(session.config, "cache", None)
    if SECONDS and cache is not None and not hasattr(session.config, "workerinput"):
        cache.set(SECONDS_KEY, {**cache.get(SECONDS_KEY, {}), **SECONDS})


@pytest.fixture
def built_pages(tmp_path, monkeypatch):
    """Stand-ins for the pages frontend/ builds, so tests need no Node build."""
    from api import pages

    for name, title in [("admin", "Admin"), ("setup", "Setup")]:
        (tmp_path / f"{name}.html").write_text(f"<!doctype html><title>AI &amp; Data Toolkit · {title}</title><div id=root></div>")
    monkeypatch.setattr(pages, "STATIC_DIR", tmp_path)
    return tmp_path


@pytest.fixture(scope="module")
def client():
    """The one app, started once for a file's tests; a file that sets the app up its own way defines its own."""
    from fastapi.testclient import TestClient

    from api import app as app_module

    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def own_db(tmp_path):
    """A throwaway database of its own, for stores built outside the app."""
    from db import Database

    database = Database(str(tmp_path / "toolkit.duckdb"))
    yield database
    database.close()
